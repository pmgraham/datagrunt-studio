package config_test

import (
	"os"
	"path/filepath"
	"testing"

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
