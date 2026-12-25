package web

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"sync"
	"time"

	"github.com/pmgraham/datagrunt-studio/internal/config"
	"github.com/pmgraham/datagrunt-studio/internal/security"
)

const (
	// MaxUploadChunkBytes caps each sequential chunk uploaded to the server (8 MiB).
	MaxUploadChunkBytes int64 = 8 << 20

	maxPendingChunkedUploads = 16
	chunkedUploadTTL         = 30 * time.Minute
	uploadIDByteLen          = 16
	uploadIDHexLen           = 32
	uploadMagicReadBytes     = 512
)

var (
	errUploadNotFound = errors.New("upload session not found or expired")
	errChunkTooLarge  = errors.New("chunk exceeds maximum size")
)

type completedUpload struct {
	Filename string
	Path     string
}

type chunkedUploadSession struct {
	id           string
	filename     string
	path         string
	expectedSize int64
	received     int64
	updatedAt    time.Time
}

type chunkedUploadStore struct {
	mu       sync.Mutex
	dir      string
	sessions map[string]*chunkedUploadSession
	logger   *slog.Logger
	now      func() time.Time
}

func newChunkedUploadStore(dataDir string, logger *slog.Logger) *chunkedUploadStore {
	return &chunkedUploadStore{
		dir:      filepath.Join(dataDir, "chunked_uploads"),
		sessions: make(map[string]*chunkedUploadSession),
		logger:   logger,
		now:      time.Now,
	}
}

func isValidUploadID(id string) bool {
	if len(id) != uploadIDHexLen {
		return false
	}
	for i := 0; i < len(id); i++ {
		c := id[i]
		isDigit := c >= '0' && c <= '9'
		isHexLower := c >= 'a' && c <= 'f'
		if !isDigit && !isHexLower {
			return false
		}
	}
	return true
}

func newUploadID() (string, error) {
	buf := make([]byte, uploadIDByteLen)
	if _, err := rand.Read(buf); err != nil {
		return "", fmt.Errorf("generate upload id: %w", err)
	}
	return hex.EncodeToString(buf), nil
}

func (s *chunkedUploadStore) removePartFile(path string) {
	if path == "" {
		return
	}
	if err := os.Remove(path); err != nil && !errors.Is(err, os.ErrNotExist) {
		if s.logger != nil {
			s.logger.Warn("failed to remove chunked upload temp file", "path", path, "err", err)
		}
	}
}

func (s *chunkedUploadStore) evictExpiredLocked(now time.Time) {
	for id, sess := range s.sessions {
		if now.Sub(sess.updatedAt) <= chunkedUploadTTL {
			continue
		}
		delete(s.sessions, id)
		s.removePartFile(sess.path)
	}
}

func (s *chunkedUploadStore) abortLocked(id string) {
	sess, ok := s.sessions[id]
	if !ok {
		return
	}
	delete(s.sessions, id)
	s.removePartFile(sess.path)
}

func (s *chunkedUploadStore) createPartFile(partPath string) error {
	f, err := os.OpenFile(partPath, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
	if err != nil {
		return fmt.Errorf("create upload temp file: %w", err)
	}
	if err := f.Close(); err != nil {
		s.removePartFile(partPath)
		return fmt.Errorf("close upload temp file: %w", err)
	}
	return nil
}

func (s *chunkedUploadStore) appendFileBytes(partPath string, data []byte) error {
	f, err := os.OpenFile(partPath, os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		return fmt.Errorf("open upload temp file: %w", err)
	}
	n, writeErr := f.Write(data)
	closeErr := f.Close()
	if writeErr != nil {
		return fmt.Errorf("write upload chunk: %w", writeErr)
	}
	if n != len(data) {
		return fmt.Errorf("short write on upload chunk: wrote %d of %d bytes", n, len(data))
	}
	if closeErr != nil {
		return fmt.Errorf("close upload temp file: %w", closeErr)
	}
	return nil
}

func (s *chunkedUploadStore) Init(filename string, expectedSize, maxUploadBytes int64) (string, error) {
	if expectedSize <= 0 {
		return "", errors.New("file size must be greater than zero")
	}
	if maxUploadBytes <= 0 || expectedSize > maxUploadBytes {
		return "", fmt.Errorf("file size exceeds server limit of %d bytes", maxUploadBytes)
	}
	clean := security.SanitizeFilename(filename)
	if err := security.ValidateUploadExtension(clean); err != nil {
		return "", err
	}
	if err := config.EnsurePrivateDir(s.dir); err != nil {
		return "", fmt.Errorf("prepare chunked upload directory: %w", err)
	}

	s.mu.Lock()
	defer s.mu.Unlock()

	now := s.now()
	s.evictExpiredLocked(now)
	if len(s.sessions) >= maxPendingChunkedUploads {
		return "", errors.New("too many pending uploads; please wait and try again")
	}

	id, err := newUploadID()
	if err != nil {
		return "", err
	}
	partPath := filepath.Join(s.dir, id+".part")
	if err := s.createPartFile(partPath); err != nil {
		return "", err
	}

	s.sessions[id] = &chunkedUploadSession{
		id:           id,
		filename:     clean,
		path:         partPath,
		expectedSize: expectedSize,
		received:     0,
		updatedAt:    now,
	}
	return id, nil
}

func (s *chunkedUploadStore) checkOffsetLocked(id string, offset int64, now time.Time) (*chunkedUploadSession, error) {
	s.evictExpiredLocked(now)
	sess, ok := s.sessions[id]
	if !ok {
		return nil, errUploadNotFound
	}
	if offset != sess.received {
		return nil, fmt.Errorf("unexpected chunk offset %d (expected %d)", offset, sess.received)
	}
	return sess, nil
}

func (s *chunkedUploadStore) AppendChunk(id string, offset int64, r io.Reader) (int64, error) {
	if !isValidUploadID(id) {
		return 0, errors.New("invalid upload ID")
	}
	if offset < 0 {
		return 0, errors.New("chunk offset must be non-negative")
	}
	if r == nil {
		return 0, errors.New("chunk body is required")
	}

	s.mu.Lock()
	_, err := s.checkOffsetLocked(id, offset, s.now())
	s.mu.Unlock()
	if err != nil {
		return 0, err
	}

	chunk, err := io.ReadAll(io.LimitReader(r, MaxUploadChunkBytes+1))
	if err != nil {
		return 0, fmt.Errorf("read upload chunk: %w", err)
	}
	if len(chunk) == 0 {
		return 0, errors.New("chunk must not be empty")
	}
	chunkLen := int64(len(chunk))
	if chunkLen > MaxUploadChunkBytes {
		return 0, errChunkTooLarge
	}

	s.mu.Lock()
	defer s.mu.Unlock()

	now := s.now()
	sess, err := s.checkOffsetLocked(id, offset, now)
	if err != nil {
		return 0, err
	}
	if chunkLen > sess.expectedSize-sess.received {
		return 0, fmt.Errorf("chunk exceeds declared file size of %d bytes", sess.expectedSize)
	}
	if offset == 0 {
		head := chunk[:min(uploadMagicReadBytes, len(chunk))]
		if err := security.ValidateUpload(sess.filename, head); err != nil {
			s.abortLocked(id)
			return 0, err
		}
	}
	if err := s.appendFileBytes(sess.path, chunk); err != nil {
		s.abortLocked(id)
		return 0, err
	}
	sess.received += chunkLen
	sess.updatedAt = now
	return sess.received, nil
}

func (s *chunkedUploadStore) validateIDs(ids []string) error {
	if len(ids) == 0 {
		return errors.New("at least one upload ID is required")
	}
	if len(ids) > maxPendingChunkedUploads {
		return fmt.Errorf("too many upload IDs (max %d)", maxPendingChunkedUploads)
	}
	seen := make(map[string]struct{}, len(ids))
	for _, id := range ids {
		if !isValidUploadID(id) {
			return errors.New("invalid upload ID")
		}
		if _, dup := seen[id]; dup {
			return errors.New("duplicate upload ID")
		}
		seen[id] = struct{}{}
	}
	return nil
}

func (s *chunkedUploadStore) TakeCompleted(ids []string) ([]completedUpload, error) {
	if err := s.validateIDs(ids); err != nil {
		return nil, err
	}

	s.mu.Lock()
	defer s.mu.Unlock()

	s.evictExpiredLocked(s.now())

	sessions := make([]*chunkedUploadSession, 0, len(ids))
	for _, id := range ids {
		sess, ok := s.sessions[id]
		if !ok {
			return nil, errUploadNotFound
		}
		if sess.received != sess.expectedSize {
			return nil, fmt.Errorf("upload for %q is incomplete (%d of %d bytes received)", sess.filename, sess.received, sess.expectedSize)
		}
		sessions = append(sessions, sess)
	}

	completed := make([]completedUpload, 0, len(sessions))
	for _, sess := range sessions {
		delete(s.sessions, sess.id)
		completed = append(completed, completedUpload{
			Filename: sess.filename,
			Path:     sess.path,
		})
	}
	return completed, nil
}

func (s *chunkedUploadStore) Abort(id string) {
	if !isValidUploadID(id) {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.abortLocked(id)
}
