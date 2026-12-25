package web

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"syscall"
	"time"

	"github.com/pmgraham/datagrunt-studio/internal/config"
	"github.com/pmgraham/datagrunt-studio/internal/marimo"
	"github.com/pmgraham/datagrunt-studio/internal/sqlgen"
	"github.com/pmgraham/datagrunt-studio/internal/ui"
	"github.com/pmgraham/datagrunt-studio/internal/worker"
)

const welcomeNotebookName = "welcome_studio.py"

var (
	validNotebookNameRe   = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}\.py$`)
	unsafeNotebookCharsRe = regexp.MustCompile(`[^a-zA-Z0-9._-]+`)
)

func (s *Server) marimoAvailable() bool {
	return s.cfg.MarimoEnabled && s.marimo != nil
}

func (s *Server) marimoStartupTimeout() time.Duration {
	if s.cfg.MarimoStartupTimeout > 0 {
		return s.cfg.MarimoStartupTimeout + 5*time.Second
	}
	return config.DefaultMarimoStartupTimeout + 5*time.Second
}

func (s *Server) setHXTrigger(w http.ResponseWriter, payload map[string]any) {
	if raw, err := json.Marshal(payload); err == nil {
		w.Header().Set("HX-Trigger", string(raw))
	}
}

func (s *Server) toSyncedDatasetRefs(items []worker.SyncedDataset) []sqlgen.SyncedDatasetRef {
	refs := make([]sqlgen.SyncedDatasetRef, 0, len(items))
	for _, it := range items {
		refs = append(refs, sqlgen.SyncedDatasetRef{
			ShortTable:   it.ShortTable,
			SchemaName:   it.SchemaName,
			TableName:    it.TableName,
			RelativePath: it.RelativePath,
			RowCount:     it.RowCount,
		})
	}
	return refs
}

func (s *Server) syncNotebooksBestEffort(ctx context.Context) []worker.SyncedDataset {
	syncCtx, cancel := context.WithTimeout(ctx, s.cfg.IngestTimeout)
	defer cancel()
	resp, err := s.worker.SyncDatasetsParquet(syncCtx)
	if err != nil {
		s.logger.Warn("best-effort notebook dataset sync failed", "err", err)
		return nil
	}
	return resp.Datasets
}

func (s *Server) startMarimoAsync(ctx context.Context) (<-chan error, context.CancelFunc) {
	startCtx, cancel := context.WithTimeout(ctx, s.marimoStartupTimeout())
	errCh := make(chan error, 1)
	go func() {
		errCh <- s.marimo.EnsureStarted(startCtx)
	}()
	return errCh, cancel
}

// PrewarmNotebooks best-effort syncs datasets to parquet and seeds the welcome
// notebook in a single bounded background goroutine when marimo is available.
func (s *Server) PrewarmNotebooks(ctx context.Context) {
	if !s.marimoAvailable() {
		return
	}
	parentCtx := ctx
	if parentCtx == nil {
		parentCtx = context.Background()
	}
	if parentCtx.Err() != nil {
		return
	}
	timeout := s.cfg.IngestTimeout
	if timeout <= 0 {
		timeout = config.DefaultIngestTimeout
	}
	go func() {
		warmCtx, cancel := context.WithTimeout(parentCtx, timeout)
		defer cancel()
		synced := s.syncNotebooksBestEffort(warmCtx)
		if err := s.seedWelcomeNotebookIfEmpty(synced); err != nil {
			s.logger.Warn("could not pre-seed welcome notebook", "err", err)
		}
	}()
}

func (s *Server) syncNotebooksIfEnabled(ctx context.Context) {
	if !s.marimoAvailable() {
		return
	}
	s.syncNotebooksBestEffort(ctx)
}

func (s *Server) ensureNotebooksDir() (string, error) {
	dir := s.cfg.NotebooksDir
	if dir == "" {
		return "", fmt.Errorf("notebooks directory is not configured")
	}
	if err := config.EnsurePrivateDir(dir); err != nil {
		return "", err
	}
	return dir, nil
}

func notebookURL(filename string) string {
	if filename == "" {
		return marimo.BaseURL + "/"
	}
	return marimo.BaseURL + "/?file=" + url.QueryEscape(filename)
}

func randomHex2() string {
	buf := make([]byte, 2)
	_, _ = rand.Read(buf)
	return hex.EncodeToString(buf)
}

func sanitizeNewNotebookName(raw string) string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" || strings.ContainsAny(trimmed, `/\`) {
		return fmt.Sprintf("notebook_%s_%s.py", time.Now().UTC().Format("20060102_150405"), randomHex2())
	}
	cleaned := unsafeNotebookCharsRe.ReplaceAllString(trimmed, "_")
	cleaned = strings.Trim(cleaned, "_.-")
	if cleaned == "" {
		return fmt.Sprintf("notebook_%s_%s.py", time.Now().UTC().Format("20060102_150405"), randomHex2())
	}
	if !strings.HasSuffix(strings.ToLower(cleaned), ".py") {
		cleaned += ".py"
	} else {
		cleaned = cleaned[:len(cleaned)-3] + ".py"
	}
	if !validNotebookNameRe.MatchString(cleaned) {
		return fmt.Sprintf("notebook_%s_%s.py", time.Now().UTC().Format("20060102_150405"), randomHex2())
	}
	return cleaned
}

func listNotebooks(dir string) ([]ui.NotebookItem, error) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil, err
	}
	type itemWithTime struct {
		item ui.NotebookItem
		mod  time.Time
	}
	items := make([]itemWithTime, 0, len(entries))
	for _, entry := range entries {
		if entry.IsDir() || entry.Type()&os.ModeSymlink != 0 {
			continue
		}
		name := entry.Name()
		if strings.HasPrefix(name, ".") || strings.HasPrefix(name, "_") {
			continue
		}
		if !validNotebookNameRe.MatchString(name) {
			continue
		}
		info, err := entry.Info()
		if err != nil || !info.Mode().IsRegular() {
			continue
		}
		items = append(items, itemWithTime{
			item: ui.NotebookItem{
				Name:    name,
				ModTime: info.ModTime().Local().Format("Jan 2 15:04"),
			},
			mod: info.ModTime(),
		})
	}
	sort.Slice(items, func(i, j int) bool {
		if !items[i].mod.Equal(items[j].mod) {
			return items[i].mod.After(items[j].mod)
		}
		return items[i].item.Name < items[j].item.Name
	})
	out := make([]ui.NotebookItem, len(items))
	for i, it := range items {
		out[i] = it.item
	}
	return out, nil
}

func readSyncedManifest(notebooksDir string) []worker.SyncedDataset {
	if notebooksDir == "" {
		return nil
	}
	manifestPath := filepath.Join(notebooksDir, "_studio_data", "manifest.json")
	info, err := os.Lstat(manifestPath)
	if err != nil || info.Mode()&os.ModeSymlink != 0 || !info.Mode().IsRegular() {
		return nil
	}
	raw, err := os.ReadFile(manifestPath)
	if err != nil {
		return nil
	}
	var payload struct {
		Datasets []worker.SyncedDataset `json:"datasets"`
	}
	if err := json.Unmarshal(raw, &payload); err != nil {
		return nil
	}
	return payload.Datasets
}

func (s *Server) buildNotebooksVM(activeFile string, synced []worker.SyncedDataset) ui.NotebooksVM {
	var notebooks []ui.NotebookItem
	if s.cfg.NotebooksDir != "" {
		if listed, err := listNotebooks(s.cfg.NotebooksDir); err == nil {
			notebooks = listed
		}
	}
	if synced == nil {
		synced = readSyncedManifest(s.cfg.NotebooksDir)
	}
	active := strings.TrimSpace(activeFile)
	if active == "" && len(notebooks) > 0 {
		for _, nb := range notebooks {
			if nb.Name == welcomeNotebookName {
				active = nb.Name
				break
			}
		}
		if active == "" {
			active = notebooks[0].Name
		}
	}
	return ui.NotebooksVM{
		Notebooks:      notebooks,
		ActiveFile:     active,
		SyncedDatasets: synced,
	}
}

func writePrivateNotebookFile(dir, filename, content string) error {
	if filename == "" || strings.ContainsAny(filename, `/\`) || filename == "." || filename == ".." || !validNotebookNameRe.MatchString(filename) {
		return fmt.Errorf("invalid notebook filename")
	}
	dest := filepath.Join(dir, filename)
	if info, err := os.Lstat(dest); err == nil && info.Mode()&os.ModeSymlink != 0 {
		return fmt.Errorf("refusing symlinked notebook path")
	}
	fd, err := syscall.Open(dest, syscall.O_WRONLY|syscall.O_CREAT|syscall.O_EXCL|syscall.O_NOFOLLOW, 0o600)
	if err != nil {
		return err
	}
	f := os.NewFile(uintptr(fd), dest)
	_, writeErr := f.WriteString(content)
	closeErr := f.Close()
	if writeErr != nil {
		_ = os.Remove(dest)
		return writeErr
	}
	if closeErr != nil {
		_ = os.Remove(dest)
		return closeErr
	}
	_ = os.Chmod(dest, 0o600)
	return nil
}

func (s *Server) seedWelcomeNotebookIfEmpty(datasets []worker.SyncedDataset) error {
	dir, err := s.ensureNotebooksDir()
	if err != nil {
		return err
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return err
	}
	for _, entry := range entries {
		if !entry.IsDir() && strings.HasSuffix(strings.ToLower(entry.Name()), ".py") {
			return nil
		}
	}
	content := sqlgen.BuildMarimoNotebook(s.toSyncedDatasetRefs(datasets), "")
	return writePrivateNotebookFile(dir, welcomeNotebookName, content)
}

func (s *Server) handleWorkspaceNotebooks(w http.ResponseWriter, r *http.Request) {
	if !s.marimoAvailable() {
		s.setToastTrigger(w, "Notebooks are disabled (STUDIO_MARIMO_ENABLED=0)", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	startErrCh, cancelStart := s.startMarimoAsync(r.Context())
	defer cancelStart()

	synced := s.syncNotebooksBestEffort(r.Context())
	if err := s.seedWelcomeNotebookIfEmpty(synced); err != nil {
		s.logger.Warn("could not seed welcome notebook", "err", err)
	}
	nbVM := s.buildNotebooksVM("", synced)

	if err := <-startErrCh; err != nil {
		s.logger.Error("failed starting marimo sidecar", "err", err)
		s.setToastTrigger(w, "Notebook server failed to start", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	s.setHXTrigger(w, map[string]any{
		"studio:show-notebooks": map[string]any{
			"url":      notebookURL(nbVM.ActiveFile),
			"filename": nbVM.ActiveFile,
			"navigate": false,
		},
	})
	s.render(w, r, http.StatusOK, ui.WorkspaceModeNav("notebooks", true), ui.NotebooksRail(nbVM, true))
}

func (s *Server) handleNotebooksRail(w http.ResponseWriter, r *http.Request) {
	if !s.marimoAvailable() {
		http.Error(w, "Notebooks disabled", http.StatusServiceUnavailable)
		return
	}
	file := strings.TrimSpace(r.URL.Query().Get("file"))
	if file != "" && !validNotebookNameRe.MatchString(file) {
		file = ""
	}
	nbVM := s.buildNotebooksVM(file, nil)
	s.render(w, r, http.StatusOK, ui.NotebooksRail(nbVM, false))
}

func (s *Server) handleSelectNotebook(w http.ResponseWriter, r *http.Request) {
	if !s.marimoAvailable() {
		s.setToastTrigger(w, "Notebooks are disabled (STUDIO_MARIMO_ENABLED=0)", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	filename := strings.TrimSpace(r.URL.Query().Get("file"))
	if !validNotebookNameRe.MatchString(filename) {
		s.setToastTrigger(w, "Invalid notebook name", "error", nil)
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	dir, err := s.ensureNotebooksDir()
	if err != nil {
		s.logger.Error("notebooks dir unavailable", "err", err)
		s.setToastTrigger(w, "Notebooks directory unavailable", "error", nil)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	dest := filepath.Join(dir, filename)
	info, err := os.Lstat(dest)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			s.setToastTrigger(w, "Notebook not found", "error", nil)
			w.WriteHeader(http.StatusNotFound)
			return
		}
		s.setToastTrigger(w, "Could not access notebook", "error", nil)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	if info.Mode()&os.ModeSymlink != 0 || !info.Mode().IsRegular() {
		s.setToastTrigger(w, "Invalid notebook file", "error", nil)
		w.WriteHeader(http.StatusBadRequest)
		return
	}

	startCtx, cancel := context.WithTimeout(r.Context(), s.marimoStartupTimeout())
	defer cancel()
	if err := s.marimo.EnsureStarted(startCtx); err != nil {
		s.logger.Error("failed starting marimo sidecar", "err", err)
		s.setToastTrigger(w, "Notebook server failed to start", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	nbVM := s.buildNotebooksVM(filename, nil)
	s.setHXTrigger(w, map[string]any{
		"studio:show-notebooks": map[string]any{
			"url":      notebookURL(filename),
			"filename": filename,
			"navigate": true,
		},
	})
	s.render(w, r, http.StatusOK, ui.NotebooksRail(nbVM, true))
}

func (s *Server) handleCreateNotebook(w http.ResponseWriter, r *http.Request) {
	if !s.marimoAvailable() {
		s.setToastTrigger(w, "Notebooks are disabled (STUDIO_MARIMO_ENABLED=0)", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	_ = r.ParseForm()
	filename := sanitizeNewNotebookName(r.FormValue("name"))

	startErrCh, cancelStart := s.startMarimoAsync(r.Context())
	defer func() {
		cancelStart()
		if startErrCh != nil {
			<-startErrCh
		}
	}()

	synced := s.syncNotebooksBestEffort(r.Context())

	dir, err := s.ensureNotebooksDir()
	if err != nil {
		s.logger.Error("notebooks dir unavailable", "err", err)
		s.setToastTrigger(w, "Notebooks directory unavailable", "error", nil)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	content := sqlgen.BuildMarimoNotebook(s.toSyncedDatasetRefs(synced), "")
	if err := writePrivateNotebookFile(dir, filename, content); err != nil {
		if errors.Is(err, os.ErrExist) {
			s.setToastTrigger(w, "Notebook already exists", "error", nil)
			w.WriteHeader(http.StatusConflict)
			return
		}
		s.logger.Error("failed creating marimo notebook", "err", err)
		s.setToastTrigger(w, "Could not create notebook file", "error", nil)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}

	marimoErr := <-startErrCh
	startErrCh = nil
	if marimoErr != nil {
		s.logger.Error("failed starting marimo sidecar", "err", marimoErr)
		s.setToastTrigger(w, "Notebook created, but notebook server failed to start", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	nbVM := s.buildNotebooksVM(filename, synced)
	s.setToastTrigger(w, "Created notebook "+filename, "info", map[string]any{
		"studio:show-notebooks": map[string]any{
			"url":      notebookURL(filename),
			"filename": filename,
			"navigate": true,
		},
	})
	s.render(w, r, http.StatusOK, ui.NotebooksRail(nbVM, true))
}

func (s *Server) handleDeleteNotebook(w http.ResponseWriter, r *http.Request) {
	if !s.marimoAvailable() {
		s.setToastTrigger(w, "Notebooks are disabled (STUDIO_MARIMO_ENABLED=0)", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	name := strings.TrimSpace(r.PathValue("name"))
	if !validNotebookNameRe.MatchString(name) {
		s.setToastTrigger(w, "Invalid notebook name", "error", nil)
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	dir, err := s.ensureNotebooksDir()
	if err != nil {
		s.logger.Error("notebooks dir unavailable", "err", err)
		s.setToastTrigger(w, "Notebooks directory unavailable", "error", nil)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	dest := filepath.Join(dir, name)
	info, err := os.Lstat(dest)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			s.setToastTrigger(w, "Notebook not found", "error", nil)
			w.WriteHeader(http.StatusNotFound)
			return
		}
		s.setToastTrigger(w, "Could not delete notebook", "error", nil)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	if info.Mode()&os.ModeSymlink != 0 || !info.Mode().IsRegular() {
		s.setToastTrigger(w, "Refusing to delete non-regular file", "error", nil)
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	if err := os.Remove(dest); err != nil {
		s.logger.Error("failed deleting notebook", "err", err)
		s.setToastTrigger(w, "Could not delete notebook", "error", nil)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}

	nbVM := s.buildNotebooksVM("", nil)
	s.setToastTrigger(w, "Deleted notebook "+name, "info", map[string]any{
		"studio:show-notebooks": map[string]any{
			"url":      notebookURL(nbVM.ActiveFile),
			"filename": nbVM.ActiveFile,
			"navigate": true,
		},
	})
	s.render(w, r, http.StatusOK, ui.NotebooksRail(nbVM, true))
}

func (s *Server) handleSyncNotebookDatasets(w http.ResponseWriter, r *http.Request) {
	if !s.marimoAvailable() {
		s.setToastTrigger(w, "Notebooks are disabled (STUDIO_MARIMO_ENABLED=0)", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.IngestTimeout)
	defer cancel()
	resp, err := s.worker.SyncDatasetsParquet(ctx)
	if err != nil {
		s.logger.Error("sync notebook datasets failed", "err", err)
		s.setToastTrigger(w, safeErrorMessage(err, "Could not sync tables to notebooks"), "error", nil)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}

	nbVM := s.buildNotebooksVM("", resp.Datasets)
	label := "table"
	if resp.Count != 1 {
		label = "tables"
	}
	s.setToastTrigger(w, fmt.Sprintf("Synced %d %s to notebooks/_studio_data", resp.Count, label), "info", nil)
	s.render(w, r, http.StatusOK, ui.NotebooksRail(nbVM, true))
}

func (s *Server) handleOpenSQLInMarimo(w http.ResponseWriter, r *http.Request) {
	if !s.marimoAvailable() {
		s.setToastTrigger(w, "Notebooks are disabled (STUDIO_MARIMO_ENABLED=0)", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	_ = r.ParseForm()
	sqlText := r.FormValue("sql")

	startErrCh, cancelStart := s.startMarimoAsync(r.Context())
	defer func() {
		cancelStart()
		if startErrCh != nil {
			<-startErrCh
		}
	}()

	synced := s.syncNotebooksBestEffort(r.Context())

	dir, err := s.ensureNotebooksDir()
	if err != nil {
		s.logger.Error("notebooks dir unavailable", "err", err)
		s.setToastTrigger(w, "Notebooks directory unavailable", "error", nil)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}

	filename := fmt.Sprintf("studio_query_%s_%s.py", time.Now().UTC().Format("20060102_150405"), randomHex2())
	content := sqlgen.BuildMarimoNotebook(s.toSyncedDatasetRefs(synced), sqlText)
	if err := writePrivateNotebookFile(dir, filename, content); err != nil {
		s.logger.Error("failed writing marimo notebook", "err", err)
		s.setToastTrigger(w, "Could not create notebook file", "error", nil)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}

	marimoErr := <-startErrCh
	startErrCh = nil
	if marimoErr != nil {
		s.logger.Error("failed starting marimo sidecar", "err", marimoErr)
		s.setToastTrigger(w, "Notebook created, but notebook server failed to start", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	nbVM := s.buildNotebooksVM(filename, synced)
	s.setToastTrigger(w, "Opened notebook "+filename, "info", map[string]any{
		"studio:show-notebooks": map[string]any{
			"url":      notebookURL(filename),
			"filename": filename,
			"navigate": true,
		},
	})
	s.render(w, r, http.StatusOK, ui.WorkspaceModeNav("notebooks", true), ui.NotebooksRail(nbVM, true))
}

func (s *Server) handleRestartMarimo(w http.ResponseWriter, r *http.Request) {
	if !s.marimoAvailable() {
		s.setToastTrigger(w, "Notebooks are disabled (STUDIO_MARIMO_ENABLED=0)", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	startCtx, cancel := context.WithTimeout(r.Context(), s.marimoStartupTimeout())
	defer cancel()
	if err := s.marimo.Restart(startCtx); err != nil {
		s.logger.Error("failed restarting marimo sidecar", "err", err)
		s.setToastTrigger(w, "Could not restart notebook server", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	s.setToastTrigger(w, "Marimo notebook server restarted", "info", map[string]any{
		"studio:reload-notebooks": map[string]any{
			"keepCurrent": true,
		},
	})
	w.WriteHeader(http.StatusOK)
}

func (s *Server) handleNotebooksProxy(w http.ResponseWriter, r *http.Request) {
	if !s.marimoAvailable() {
		http.Error(w, "Notebooks disabled", http.StatusNotFound)
		return
	}
	s.marimo.Handler().ServeHTTP(w, r)
}
