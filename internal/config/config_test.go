package config_test

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/pmgraham/datagrunt-studio/internal/config"
)

func TestIsLoopbackHost(t *testing.T) {
	for _, host := range []string{"127.0.0.1", "localhost", "::1"} {
		if !config.IsLoopbackHost(host) {
			t.Fatalf("expected %q to be loopback", host)
		}
	}
	for _, host := range []string{"0.0.0.0", "192.168.1.5", "example.com"} {
		if config.IsLoopbackHost(host) {
			t.Fatalf("expected %q NOT to be loopback", host)
		}
	}
}

func TestLoadRejectsNonLoopbackByDefault(t *testing.T) {
	t.Setenv("STUDIO_HOST", "0.0.0.0")
	t.Setenv("STUDIO_ALLOW_NON_LOOPBACK", "")
	t.Setenv("STUDIO_DATA_DIR", t.TempDir())
	t.Setenv("STUDIO_SECRETS_DIR", t.TempDir())
	t.Setenv("STUDIO_WORKER_URL", "")
	if _, err := config.Load(); err == nil {
		t.Fatal("expected non-loopback host without opt-in to fail")
	}

	t.Setenv("STUDIO_ALLOW_NON_LOOPBACK", "1")
	cfg, err := config.Load()
	if err != nil {
		t.Fatalf("expected opt-in non-loopback to succeed, got %v", err)
	}
	if cfg.Host != "0.0.0.0" {
		t.Fatalf("unexpected host: %s", cfg.Host)
	}
}

func TestEnsurePrivateDirRejectsSymlink(t *testing.T) {
	root := t.TempDir()
	realDir := filepath.Join(root, "real")
	if err := os.Mkdir(realDir, 0o700); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(root, "link")
	if err := os.Symlink(realDir, link); err != nil {
		t.Fatal(err)
	}
	if err := config.EnsurePrivateDir(link); err == nil {
		t.Fatal("expected symlinked data dir to be rejected")
	}
}

func TestDefaultConfigDirAndCollapseHome(t *testing.T) {
	xdgDir := t.TempDir()
	t.Setenv("XDG_CONFIG_HOME", xdgDir)
	got, err := config.DefaultConfigDir()
	if err != nil {
		t.Fatalf("DefaultConfigDir with XDG_CONFIG_HOME failed: %v", err)
	}
	want := filepath.Join(xdgDir, "datagrunt-studio")
	if got != want {
		t.Fatalf("DefaultConfigDir() = %q, want %q", got, want)
	}

	// Relative XDG_CONFIG_HOME is ignored per XDG Base Directory spec.
	t.Setenv("XDG_CONFIG_HOME", "relative/path")
	home, err := os.UserHomeDir()
	if err != nil {
		t.Fatalf("UserHomeDir: %v", err)
	}
	got, err = config.DefaultConfigDir()
	if err != nil {
		t.Fatalf("DefaultConfigDir fallback failed: %v", err)
	}
	want = filepath.Join(home, ".config", "datagrunt-studio")
	if got != want {
		t.Fatalf("DefaultConfigDir() fallback = %q, want %q", got, want)
	}

	// CollapseHome tests.
	inHome := filepath.Join(home, ".config", "datagrunt-studio", "providers.json")
	if collapsed := config.CollapseHome(inHome); collapsed != filepath.Join("~", ".config", "datagrunt-studio", "providers.json") {
		t.Fatalf("CollapseHome(%q) = %q", inHome, collapsed)
	}
	if collapsed := config.CollapseHome(home); collapsed != "~" {
		t.Fatalf("CollapseHome(home) = %q, want ~", collapsed)
	}
	// Sibling prefix must not be falsely collapsed.
	sibling := home + "-other/providers.json"
	if collapsed := config.CollapseHome(sibling); collapsed != sibling {
		t.Fatalf("CollapseHome(%q) = %q, want unchanged", sibling, collapsed)
	}
	outside := "/var/lib/datagrunt-studio/providers.json"
	if collapsed := config.CollapseHome(outside); collapsed != outside {
		t.Fatalf("CollapseHome(%q) = %q, want unchanged", outside, collapsed)
	}
}

func TestLoadSecretsDirAndTrustHTTPSProxy(t *testing.T) {
	dataDir := t.TempDir()
	secretsDir := filepath.Join(t.TempDir(), "secrets")
	t.Setenv("STUDIO_HOST", "127.0.0.1")
	t.Setenv("STUDIO_ALLOW_NON_LOOPBACK", "")
	t.Setenv("STUDIO_DATA_DIR", dataDir)
	t.Setenv("STUDIO_SECRETS_DIR", secretsDir)
	t.Setenv("STUDIO_TRUST_HTTPS_PROXY", "")
	t.Setenv("STUDIO_WORKER_URL", "")

	cfg, err := config.Load()
	if err != nil {
		t.Fatalf("Load failed: %v", err)
	}
	if cfg.SecretsDir != secretsDir {
		t.Fatalf("SecretsDir = %q, want %q", cfg.SecretsDir, secretsDir)
	}
	if cfg.SecretsDir == cfg.DataDir {
		t.Fatal("SecretsDir must be separate from DataDir")
	}
	info, err := os.Stat(cfg.SecretsDir)
	if err != nil {
		t.Fatalf("stat SecretsDir: %v", err)
	}
	if perm := info.Mode().Perm(); perm != 0o700 {
		t.Fatalf("SecretsDir perm = %o, want 0700", perm)
	}
	if cfg.TrustHTTPSProxy {
		t.Fatal("TrustHTTPSProxy should default to false")
	}

	t.Setenv("STUDIO_TRUST_HTTPS_PROXY", "1")
	cfg, err = config.Load()
	if err != nil {
		t.Fatalf("Load with TrustHTTPSProxy=1 failed: %v", err)
	}
	if !cfg.TrustHTTPSProxy {
		t.Fatal("expected TrustHTTPSProxy to be true")
	}

	// Default SecretsDir uses XDG_CONFIG_HOME when STUDIO_SECRETS_DIR is empty.
	xdg := t.TempDir()
	t.Setenv("STUDIO_SECRETS_DIR", "")
	t.Setenv("XDG_CONFIG_HOME", xdg)
	cfg, err = config.Load()
	if err != nil {
		t.Fatalf("Load with XDG_CONFIG_HOME failed: %v", err)
	}
	wantDefault := filepath.Join(xdg, "datagrunt-studio")
	if cfg.SecretsDir != wantDefault {
		t.Fatalf("default SecretsDir = %q, want %q", cfg.SecretsDir, wantDefault)
	}

	// Symlinked STUDIO_SECRETS_DIR must be rejected.
	realDir := filepath.Join(t.TempDir(), "real")
	if err := os.Mkdir(realDir, 0o700); err != nil {
		t.Fatal(err)
	}
	symLink := filepath.Join(t.TempDir(), "sym")
	if err := os.Symlink(realDir, symLink); err != nil {
		t.Fatal(err)
	}
	t.Setenv("STUDIO_SECRETS_DIR", symLink)
	if _, err := config.Load(); err == nil {
		t.Fatal("expected symlinked STUDIO_SECRETS_DIR to be rejected")
	}
}

func TestLoadValidatesWorkerURL(t *testing.T) {
	baseEnv := func(t *testing.T, workerURL string) {
		t.Helper()
		t.Setenv("STUDIO_HOST", "127.0.0.1")
		t.Setenv("STUDIO_ALLOW_NON_LOOPBACK", "")
		t.Setenv("STUDIO_DATA_DIR", t.TempDir())
		t.Setenv("STUDIO_SECRETS_DIR", t.TempDir())
		t.Setenv("STUDIO_WORKER_URL", workerURL)
	}

	validCases := []struct {
		raw  string
		want string
	}{
		{"", ""},
		{"http://127.0.0.1:8001/", "http://127.0.0.1:8001"},
		{"http://localhost:8001", "http://localhost:8001"},
		{"http://[::1]:8001", "http://[::1]:8001"},
		{"https://worker.example.com:8443/", "https://worker.example.com:8443"},
	}
	for _, tc := range validCases {
		t.Run("valid_"+tc.raw, func(t *testing.T) {
			baseEnv(t, tc.raw)
			cfg, err := config.Load()
			if err != nil {
				t.Fatalf("expected valid STUDIO_WORKER_URL %q to succeed, got %v", tc.raw, err)
			}
			if cfg.WorkerURL != tc.want {
				t.Fatalf("WorkerURL = %q, want %q", cfg.WorkerURL, tc.want)
			}
		})
	}

	invalidCases := []string{
		"http://worker.example.com:8001",
		"http://10.0.0.5:8001",
		"http://127.0.0.2:8001",
		"ftp://127.0.0.1:8001",
		"http://user:pass@127.0.0.1:8001",
		"https://user@worker.example.com",
		"http://127.0.0.1:8001?foo=bar",
		"http://127.0.0.1:8001?",
		"http://127.0.0.1:8001#frag",
		"http://127.0.0.1:8001#",
		"not-a-url",
	}
	for _, raw := range invalidCases {
		t.Run("invalid_"+raw, func(t *testing.T) {
			baseEnv(t, raw)
			if _, err := config.Load(); err == nil {
				t.Fatalf("expected invalid STUDIO_WORKER_URL %q to fail", raw)
			}
		})
	}
}

func TestLoadNotebooksDirAndMarimoConfig(t *testing.T) {
	dataDir := t.TempDir()
	secretsDir := t.TempDir()
	t.Setenv("STUDIO_HOST", "127.0.0.1")
	t.Setenv("STUDIO_ALLOW_NON_LOOPBACK", "")
	t.Setenv("STUDIO_DATA_DIR", dataDir)
	t.Setenv("STUDIO_SECRETS_DIR", secretsDir)
	t.Setenv("STUDIO_WORKER_URL", "")
	t.Setenv("STUDIO_NOTEBOOKS_DIR", "")
	t.Setenv("STUDIO_MARIMO_ENABLED", "")
	t.Setenv("STUDIO_MARIMO_STARTUP_TIMEOUT", "")

	// Defaults: <DataDir>/notebooks (0700), MarimoEnabled=true, MarimoStartupTimeout=30s.
	cfg, err := config.Load()
	if err != nil {
		t.Fatalf("Load defaults failed: %v", err)
	}
	wantNotebooks := filepath.Join(dataDir, "notebooks")
	if cfg.NotebooksDir != wantNotebooks {
		t.Fatalf("default NotebooksDir = %q, want %q", cfg.NotebooksDir, wantNotebooks)
	}
	info, err := os.Stat(cfg.NotebooksDir)
	if err != nil {
		t.Fatalf("stat default NotebooksDir: %v", err)
	}
	if perm := info.Mode().Perm(); perm != 0o700 {
		t.Fatalf("default NotebooksDir perm = %o, want 0700", perm)
	}
	if !cfg.MarimoEnabled {
		t.Fatal("expected MarimoEnabled to default to true")
	}
	if cfg.MarimoStartupTimeout != config.DefaultMarimoStartupTimeout {
		t.Fatalf("default MarimoStartupTimeout = %v, want %v", cfg.MarimoStartupTimeout, config.DefaultMarimoStartupTimeout)
	}

	// Custom STUDIO_NOTEBOOKS_DIR, STUDIO_MARIMO_ENABLED=0, STUDIO_MARIMO_STARTUP_TIMEOUT=45.
	customNotebooks := filepath.Join(t.TempDir(), "custom-notebooks")
	t.Setenv("STUDIO_NOTEBOOKS_DIR", customNotebooks)
	t.Setenv("STUDIO_MARIMO_ENABLED", "0")
	t.Setenv("STUDIO_MARIMO_STARTUP_TIMEOUT", "45")
	cfg, err = config.Load()
	if err != nil {
		t.Fatalf("Load custom marimo config failed: %v", err)
	}
	if cfg.NotebooksDir != customNotebooks {
		t.Fatalf("NotebooksDir = %q, want %q", cfg.NotebooksDir, customNotebooks)
	}
	info, err = os.Stat(cfg.NotebooksDir)
	if err != nil {
		t.Fatalf("stat custom NotebooksDir: %v", err)
	}
	if perm := info.Mode().Perm(); perm != 0o700 {
		t.Fatalf("custom NotebooksDir perm = %o, want 0700", perm)
	}
	if cfg.MarimoEnabled {
		t.Fatal("expected MarimoEnabled to be false when STUDIO_MARIMO_ENABLED=0")
	}
	if cfg.MarimoStartupTimeout != 45*time.Second {
		t.Fatalf("MarimoStartupTimeout = %v, want 45s", cfg.MarimoStartupTimeout)
	}

	// Out-of-range startup timeout must fail.
	t.Setenv("STUDIO_MARIMO_STARTUP_TIMEOUT", "4")
	if _, err := config.Load(); err == nil {
		t.Fatal("expected STUDIO_MARIMO_STARTUP_TIMEOUT=4 to fail")
	}
	t.Setenv("STUDIO_MARIMO_STARTUP_TIMEOUT", "301")
	if _, err := config.Load(); err == nil {
		t.Fatal("expected STUDIO_MARIMO_STARTUP_TIMEOUT=301 to fail")
	}
	t.Setenv("STUDIO_MARIMO_STARTUP_TIMEOUT", "")

	// Symlinked STUDIO_NOTEBOOKS_DIR must be rejected.
	realDir := filepath.Join(t.TempDir(), "real")
	if err := os.Mkdir(realDir, 0o700); err != nil {
		t.Fatal(err)
	}
	symLink := filepath.Join(t.TempDir(), "sym-notebooks")
	if err := os.Symlink(realDir, symLink); err != nil {
		t.Fatal(err)
	}
	t.Setenv("STUDIO_NOTEBOOKS_DIR", symLink)
	if _, err := config.Load(); err == nil {
		t.Fatal("expected symlinked STUDIO_NOTEBOOKS_DIR to be rejected")
	}
}

func TestLoadAllowedOrigins(t *testing.T) {
	baseEnv := func(t *testing.T, allowedOrigins string) {
		t.Helper()
		t.Setenv("STUDIO_HOST", "127.0.0.1")
		t.Setenv("STUDIO_ALLOW_NON_LOOPBACK", "")
		t.Setenv("STUDIO_DATA_DIR", t.TempDir())
		t.Setenv("STUDIO_SECRETS_DIR", t.TempDir())
		t.Setenv("STUDIO_WORKER_URL", "")
		t.Setenv("STUDIO_ALLOWED_ORIGINS", allowedOrigins)
	}

	validCases := []struct {
		name string
		raw  string
		want []string
	}{
		{
			name: "unset_or_empty",
			raw:  "",
			want: nil,
		},
		{
			name: "whitespace_and_commas_only",
			raw:  " ,  , ",
			want: nil,
		},
		{
			name: "single_https_origin_normalized",
			raw:  "  HTTPS://Studio.Example.COM/ ",
			want: []string{"https://studio.example.com"},
		},
		{
			name: "multiple_normalized_and_deduplicated_in_order",
			raw:  "  HTTPS://Studio.Example.COM/ , http://LOCALHOST:3000 , https://studio.example.com  , , https://app.example.com:8443/ ",
			want: []string{
				"https://studio.example.com",
				"http://localhost:3000",
				"https://app.example.com:8443",
			},
		},
	}
	for _, tc := range validCases {
		t.Run(tc.name, func(t *testing.T) {
			baseEnv(t, tc.raw)
			cfg, err := config.Load()
			if err != nil {
				t.Fatalf("expected valid STUDIO_ALLOWED_ORIGINS %q to succeed, got %v", tc.raw, err)
			}
			if !slices.Equal(cfg.AllowedOrigins, tc.want) {
				t.Fatalf("AllowedOrigins = %v, want %v", cfg.AllowedOrigins, tc.want)
			}
		})
	}

	invalidCases := []struct {
		name string
		raw  string
	}{
		{"wildcard", "https://*.example.com"},
		{"ftp_scheme", "ftp://example.com"},
		{"javascript_scheme", "javascript:alert(1)"},
		{"missing_scheme", "example.com"},
		{"path", "https://example.com/foo"},
		{"query", "https://example.com?a=1"},
		{"empty_query", "https://example.com?"},
		{"fragment", "https://example.com#x"},
		{"empty_fragment", "https://example.com#"},
		{"userinfo_with_pass", "https://user:pass@example.com"},
		{"userinfo_only", "https://user@example.com"},
		{"missing_host_with_port", "https://:8080"},
		{"space_in_host", "http://exa mple.com"},
	}
	for _, tc := range invalidCases {
		t.Run("invalid_"+tc.name, func(t *testing.T) {
			baseEnv(t, tc.raw)
			_, err := config.Load()
			if err == nil {
				t.Fatalf("expected invalid STUDIO_ALLOWED_ORIGINS %q to fail", tc.raw)
			}
			if !strings.Contains(err.Error(), "STUDIO_ALLOWED_ORIGINS") {
				t.Fatalf("expected error for %q to mention STUDIO_ALLOWED_ORIGINS, got %q", tc.raw, err.Error())
			}
		})
	}
}

func TestLoadMarimoPrewarm(t *testing.T) {
	cases := []struct {
		name  string
		unset bool
		raw   string
		want  bool
	}{
		{name: "unset", unset: true, want: true},
		{name: "0", raw: "0", want: false},
		{name: "false", raw: "false", want: false},
		{name: "1", raw: "1", want: true},
		{name: "true", raw: "true", want: true},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("STUDIO_HOST", "127.0.0.1")
			t.Setenv("STUDIO_ALLOW_NON_LOOPBACK", "")
			t.Setenv("STUDIO_DATA_DIR", t.TempDir())
			t.Setenv("STUDIO_SECRETS_DIR", t.TempDir())
			t.Setenv("STUDIO_NOTEBOOKS_DIR", t.TempDir())
			t.Setenv("STUDIO_WORKER_URL", "")
			t.Setenv("STUDIO_MARIMO_PREWARM", tc.raw)
			if tc.unset {
				if err := os.Unsetenv("STUDIO_MARIMO_PREWARM"); err != nil {
					t.Fatalf("Unsetenv STUDIO_MARIMO_PREWARM: %v", err)
				}
			}

			cfg, err := config.Load()
			if err != nil {
				t.Fatalf("Load failed: %v", err)
			}
			if cfg.MarimoPrewarm != tc.want {
				t.Fatalf("MarimoPrewarm = %v, want %v", cfg.MarimoPrewarm, tc.want)
			}
		})
	}
}
