package config

import (
	"errors"
	"fmt"
	"net"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
	"unicode"
)

const (
	DefaultHost                 = "127.0.0.1"
	DefaultPort                 = 3000
	DefaultMaxUploadMB          = 100
	DefaultQueryTimeout         = 30 * time.Second
	DefaultIngestTimeout        = 120 * time.Second
	DefaultPDFTimeout           = 180 * time.Second
	DefaultStartupTimeout       = 20 * time.Second
	DefaultMarimoStartupTimeout = 30 * time.Second
)

// Config holds validated runtime settings for the Datagrunt Studio Go server.
type Config struct {
	Host                 string
	Port                 int
	AllowNonLoopback     bool
	TrustHTTPSProxy      bool
	DataDir              string
	SecretsDir           string
	NotebooksDir         string
	WorkerDir            string
	WorkerURL            string
	WorkerToken          string
	AllowedOrigins       []string
	SeedDir              string
	MaxUploadBytes       int64
	QueryTimeout         time.Duration
	IngestTimeout        time.Duration
	PDFTimeout           time.Duration
	StartupTimeout       time.Duration
	MarimoEnabled        bool
	MarimoPrewarm        bool
	MarimoStartupTimeout time.Duration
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

// DefaultConfigDir returns a per-user private XDG config directory for credentials.
func DefaultConfigDir() (string, error) {
	if xdg := os.Getenv("XDG_CONFIG_HOME"); xdg != "" && filepath.IsAbs(xdg) {
		return filepath.Join(xdg, "datagrunt-studio"), nil
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return "", fmt.Errorf("resolve home directory: %w", err)
	}
	return filepath.Join(home, ".config", "datagrunt-studio"), nil
}

// CollapseHome replaces a leading user home directory prefix with "~" for safe UI display.
func CollapseHome(path string) string {
	if path == "" {
		return ""
	}
	cleaned := filepath.Clean(path)
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return cleaned
	}
	home = filepath.Clean(home)
	if cleaned == home {
		return "~"
	}
	prefix := home + string(os.PathSeparator)
	if strings.HasPrefix(cleaned, prefix) {
		return "~" + cleaned[len(home):]
	}
	return cleaned
}

// EnsurePrivateDir creates dir with 0700 permissions and rejects symlinks.
func EnsurePrivateDir(dir string) error {
	if info, err := os.Lstat(dir); err == nil {
		if info.Mode()&os.ModeSymlink != 0 {
			return fmt.Errorf("refusing symlinked directory %q", dir)
		}
		if !info.IsDir() {
			return fmt.Errorf("directory path %q is not a directory", dir)
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}

	if err := os.MkdirAll(dir, 0o700); err != nil {
		return fmt.Errorf("create directory: %w", err)
	}
	info, err := os.Lstat(dir)
	if err != nil {
		return err
	}
	if info.Mode()&os.ModeSymlink != 0 {
		return fmt.Errorf("refusing symlinked directory %q", dir)
	}
	_ = os.Chmod(dir, 0o700)
	return nil
}

func validateWorkerURL(raw string) (string, error) {
	val := strings.TrimSpace(raw)
	if val == "" {
		return "", nil
	}
	parsed, err := url.Parse(val)
	if err != nil || parsed.Host == "" {
		return "", errors.New("invalid STUDIO_WORKER_URL")
	}
	if parsed.User != nil {
		return "", errors.New("STUDIO_WORKER_URL must not include userinfo")
	}
	if parsed.RawQuery != "" || parsed.ForceQuery {
		return "", errors.New("STUDIO_WORKER_URL must not include a query string")
	}
	if parsed.Fragment != "" || strings.Contains(val, "#") {
		return "", errors.New("STUDIO_WORKER_URL must not include a fragment")
	}
	scheme := strings.ToLower(parsed.Scheme)
	if scheme != "http" && scheme != "https" {
		return "", errors.New("STUDIO_WORKER_URL must use http or https")
	}
	host := strings.ToLower(parsed.Hostname())
	if host == "" {
		return "", errors.New("STUDIO_WORKER_URL missing host")
	}
	if scheme == "http" && host != "127.0.0.1" && host != "localhost" && host != "::1" {
		return "", errors.New("STUDIO_WORKER_URL over plain HTTP must target 127.0.0.1, localhost, or ::1; use HTTPS for remote hosts")
	}
	return strings.TrimRight(val, "/"), nil
}

func parseAllowedOrigins(raw string) ([]string, error) {
	if strings.TrimSpace(raw) == "" {
		return nil, nil
	}
	var origins []string
	seen := make(map[string]struct{})
	for _, token := range strings.Split(raw, ",") {
		entry := strings.TrimSpace(token)
		if entry == "" {
			continue
		}
		normalized, err := parseAllowedOrigin(entry)
		if err != nil {
			return nil, err
		}
		if _, dup := seen[normalized]; dup {
			continue
		}
		seen[normalized] = struct{}{}
		origins = append(origins, normalized)
	}
	if len(origins) == 0 {
		return nil, nil
	}
	return origins, nil
}

func parseAllowedOrigin(entry string) (string, error) {
	if strings.IndexFunc(entry, unicode.IsSpace) >= 0 {
		return "", fmt.Errorf("invalid STUDIO_ALLOWED_ORIGINS entry %q: must not contain whitespace", entry)
	}
	if strings.Contains(entry, "*") {
		return "", fmt.Errorf("invalid STUDIO_ALLOWED_ORIGINS entry %q: wildcards are not allowed", entry)
	}
	parsed, err := url.Parse(entry)
	if err != nil || parsed.Host == "" {
		return "", fmt.Errorf("invalid STUDIO_ALLOWED_ORIGINS entry %q", entry)
	}
	scheme := strings.ToLower(parsed.Scheme)
	if scheme != "http" && scheme != "https" {
		return "", fmt.Errorf("invalid STUDIO_ALLOWED_ORIGINS entry %q: scheme must be http or https", entry)
	}
	if parsed.User != nil {
		return "", fmt.Errorf("invalid STUDIO_ALLOWED_ORIGINS entry %q: must not include userinfo", entry)
	}
	if parsed.Path != "" && parsed.Path != "/" {
		return "", fmt.Errorf("invalid STUDIO_ALLOWED_ORIGINS entry %q: must not include a path", entry)
	}
	if parsed.RawQuery != "" || parsed.ForceQuery {
		return "", fmt.Errorf("invalid STUDIO_ALLOWED_ORIGINS entry %q: must not include a query string", entry)
	}
	if parsed.Fragment != "" || strings.Contains(entry, "#") {
		return "", fmt.Errorf("invalid STUDIO_ALLOWED_ORIGINS entry %q: must not include a fragment", entry)
	}
	if parsed.Hostname() == "" {
		return "", fmt.Errorf("invalid STUDIO_ALLOWED_ORIGINS entry %q: missing host", entry)
	}
	if portStr := parsed.Port(); portStr != "" {
		port, err := strconv.Atoi(portStr)
		if err != nil || port < 1 || port > 65535 {
			return "", fmt.Errorf("invalid STUDIO_ALLOWED_ORIGINS entry %q: invalid port", entry)
		}
	}
	return scheme + "://" + strings.ToLower(parsed.Host), nil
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
	trustHTTPSProxy := envBool("STUDIO_TRUST_HTTPS_PROXY", false)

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

	secretsDir := os.Getenv("STUDIO_SECRETS_DIR")
	if secretsDir == "" {
		secretsDir, err = DefaultConfigDir()
		if err != nil {
			return Config{}, err
		}
	}
	secretsDir, err = filepath.Abs(secretsDir)
	if err != nil {
		return Config{}, fmt.Errorf("resolve secrets dir: %w", err)
	}
	if err := EnsurePrivateDir(secretsDir); err != nil {
		return Config{}, err
	}

	notebooksDir := os.Getenv("STUDIO_NOTEBOOKS_DIR")
	if notebooksDir == "" {
		notebooksDir = filepath.Join(dataDir, "notebooks")
	}
	notebooksDir, err = filepath.Abs(notebooksDir)
	if err != nil {
		return Config{}, fmt.Errorf("resolve notebooks dir: %w", err)
	}
	if err := EnsurePrivateDir(notebooksDir); err != nil {
		return Config{}, err
	}

	workerURL, err := validateWorkerURL(os.Getenv("STUDIO_WORKER_URL"))
	if err != nil {
		return Config{}, err
	}

	allowedOrigins, err := parseAllowedOrigins(os.Getenv("STUDIO_ALLOWED_ORIGINS"))
	if err != nil {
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
	marimoEnabled := envBool("STUDIO_MARIMO_ENABLED", true)
	marimoPrewarm := envBool("STUDIO_MARIMO_PREWARM", true)
	marimoStartupTimeoutSec, err := envInt("STUDIO_MARIMO_STARTUP_TIMEOUT", int(DefaultMarimoStartupTimeout/time.Second), 5, 300)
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
		Host:                 host,
		Port:                 port,
		AllowNonLoopback:     allowNonLoopback,
		TrustHTTPSProxy:      trustHTTPSProxy,
		DataDir:              dataDir,
		SecretsDir:           secretsDir,
		NotebooksDir:         notebooksDir,
		WorkerDir:            workerDir,
		WorkerURL:            workerURL,
		WorkerToken:          os.Getenv("STUDIO_WORKER_TOKEN"),
		AllowedOrigins:       allowedOrigins,
		SeedDir:              seedDir,
		MaxUploadBytes:       int64(maxUploadMB) * 1024 * 1024,
		QueryTimeout:         DefaultQueryTimeout,
		IngestTimeout:        DefaultIngestTimeout,
		PDFTimeout:           time.Duration(pdfTimeoutSec) * time.Second,
		StartupTimeout:       DefaultStartupTimeout,
		MarimoEnabled:        marimoEnabled,
		MarimoPrewarm:        marimoPrewarm,
		MarimoStartupTimeout: time.Duration(marimoStartupTimeoutSec) * time.Second,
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
