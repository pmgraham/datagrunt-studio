package config

import (
	"errors"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

const (
	DefaultHost           = "127.0.0.1"
	DefaultPort           = 3000
	DefaultMaxUploadMB    = 100
	DefaultQueryTimeout   = 30 * time.Second
	DefaultIngestTimeout  = 120 * time.Second
	DefaultPDFTimeout     = 180 * time.Second
	DefaultStartupTimeout = 20 * time.Second
)

// Config holds validated runtime settings for the Datagrunt Studio Go server.
type Config struct {
	Host             string
	Port             int
	AllowNonLoopback bool
	DataDir          string
	WorkerDir        string
	WorkerURL        string
	WorkerToken      string
	SeedDir          string
	MaxUploadBytes   int64
	QueryTimeout     time.Duration
	IngestTimeout    time.Duration
	PDFTimeout       time.Duration
	StartupTimeout   time.Duration
}

// Addr returns the host:port listen address.
func (c Config) Addr() string {
	return net.JoinHostPort(c.Host, strconv.Itoa(c.Port))
}

// IsLoopbackHost reports whether host resolves strictly to a loopback literal.
func IsLoopbackHost(host string) bool {
	h := strings.TrimSpace(strings.ToLower(host))
	if h == "localhost" {
		return true
	}
	ip := net.ParseIP(h)
	return ip != nil && ip.IsLoopback()
}

// DefaultDataDir returns a per-user private XDG data directory (never /tmp).
func DefaultDataDir() (string, error) {
	if xdg := os.Getenv("XDG_DATA_HOME"); xdg != "" && filepath.IsAbs(xdg) {
		return filepath.Join(xdg, "datagrunt-studio"), nil
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return "", fmt.Errorf("resolve home directory: %w", err)
	}
	return filepath.Join(home, ".local", "share", "datagrunt-studio"), nil
}

// EnsurePrivateDir creates dir with 0700 permissions and rejects symlinks.
func EnsurePrivateDir(dir string) error {
	if info, err := os.Lstat(dir); err == nil {
		if info.Mode()&os.ModeSymlink != 0 {
			return fmt.Errorf("refusing symlinked data directory %q", dir)
		}
		if !info.IsDir() {
			return fmt.Errorf("data directory path %q is not a directory", dir)
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}

	if err := os.MkdirAll(dir, 0o700); err != nil {
		return fmt.Errorf("create data directory: %w", err)
	}
	info, err := os.Lstat(dir)
	if err != nil {
		return err
	}
	if info.Mode()&os.ModeSymlink != 0 {
		return fmt.Errorf("refusing symlinked data directory %q", dir)
	}
	_ = os.Chmod(dir, 0o700)
	return nil
}

// Load reads and validates configuration from environment variables.
func Load() (Config, error) {
	host := envOr("STUDIO_HOST", DefaultHost)
	port, err := envInt("STUDIO_PORT", DefaultPort, 0, 65535)
	if err != nil {
		return Config{}, err
	}
	allowNonLoopback := envBool("STUDIO_ALLOW_NON_LOOPBACK", false)
	if !allowNonLoopback && !IsLoopbackHost(host) {
		return Config{}, fmt.Errorf(
			"refusing to bind non-loopback host %q without STUDIO_ALLOW_NON_LOOPBACK=1",
			host,
		)
	}

	dataDir := os.Getenv("STUDIO_DATA_DIR")
	if dataDir == "" {
		dataDir, err = DefaultDataDir()
		if err != nil {
			return Config{}, err
		}
	}
	dataDir, err = filepath.Abs(dataDir)
	if err != nil {
		return Config{}, fmt.Errorf("resolve data dir: %w", err)
	}
	if err := EnsurePrivateDir(dataDir); err != nil {
		return Config{}, err
	}

	maxUploadMB, err := envInt("STUDIO_MAX_UPLOAD_MB", DefaultMaxUploadMB, 1, 2048)
	if err != nil {
		return Config{}, err
	}
	pdfTimeoutSec, err := envInt("STUDIO_PDF_TIMEOUT", int(DefaultPDFTimeout/time.Second), 10, 600)
	if err != nil {
		return Config{}, err
	}

	workerDir := envOr("STUDIO_WORKER_DIR", "worker")
	if abs, err := filepath.Abs(workerDir); err == nil {
		workerDir = abs
	}
	seedDir := envOr("STUDIO_SEED_DIR", "seed")
	if abs, err := filepath.Abs(seedDir); err == nil {
		seedDir = abs
	}

	return Config{
		Host:             host,
		Port:             port,
		AllowNonLoopback: allowNonLoopback,
		DataDir:          dataDir,
		WorkerDir:        workerDir,
		WorkerURL:        strings.TrimRight(os.Getenv("STUDIO_WORKER_URL"), "/"),
		WorkerToken:      os.Getenv("STUDIO_WORKER_TOKEN"),
		SeedDir:          seedDir,
		MaxUploadBytes:   int64(maxUploadMB) * 1024 * 1024,
		QueryTimeout:     DefaultQueryTimeout,
		IngestTimeout:    DefaultIngestTimeout,
		PDFTimeout:       time.Duration(pdfTimeoutSec) * time.Second,
		StartupTimeout:   DefaultStartupTimeout,
	}, nil
}

func envOr(key, fallback string) string {
	if v := strings.TrimSpace(os.Getenv(key)); v != "" {
		return v
	}
	return fallback
}

func envInt(key string, fallback, minVal, maxVal int) (int, error) {
	raw := strings.TrimSpace(os.Getenv(key))
	if raw == "" {
		return fallback, nil
	}
	v, err := strconv.Atoi(raw)
	if err != nil {
		return 0, fmt.Errorf("invalid integer for %s: %w", key, err)
	}
	if v < minVal || v > maxVal {
		return 0, fmt.Errorf("%s=%d out of range [%d,%d]", key, v, minVal, maxVal)
	}
	return v, nil
}

func envBool(key string, fallback bool) bool {
	raw := strings.TrimSpace(strings.ToLower(os.Getenv(key)))
	switch raw {
	case "1", "true", "yes":
		return true
	case "0", "false", "no":
		return false
	default:
		return fallback
	}
}
