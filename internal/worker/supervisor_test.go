package worker_test

import (
	"context"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/pmgraham/datagrunt-studio/internal/config"
	"github.com/pmgraham/datagrunt-studio/internal/worker"
)

func TestSupervisorStartsRealPythonWorkerAndShutsDownCleanly(t *testing.T) {
	workerDir, err := filepath.Abs("../../worker")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(workerDir, ".venv", "bin", "python")); err != nil {
		t.Skip("worker/.venv not present; skipping live supervisor integration test")
	}
	seedDir, err := filepath.Abs("../../seed")
	if err != nil {
		t.Fatal(err)
	}

	dataDir := t.TempDir()
	_ = os.Chmod(dataDir, 0o700)

	cfg := config.Config{
		Host:           "127.0.0.1",
		Port:           0,
		DataDir:        dataDir,
		WorkerDir:      workerDir,
		SeedDir:        seedDir,
		MaxUploadBytes: 10 * 1024 * 1024,
		QueryTimeout:   15 * time.Second,
		IngestTimeout:  30 * time.Second,
		StartupTimeout: 15 * time.Second,
	}

	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	sup := worker.NewSupervisor(cfg, logger)
	ctx := context.Background()

	client, err := sup.Start(ctx)
	if err != nil {
		t.Fatalf("supervisor start failed: %v", err)
	}
	defer sup.Stop()

	health, err := client.Health(ctx)
	if err != nil || health.Status != "ok" {
		t.Fatalf("expected healthy worker, got %+v err=%v", health, err)
	}

	datasets, err := client.ListDatasets(ctx)
	if err != nil {
		t.Fatalf("ListDatasets failed: %v", err)
	}
	if len(datasets) < 3 {
		t.Fatalf("expected seeded datasets, got %d", len(datasets))
	}

	q, err := client.RunQuery(ctx, worker.QueryRequest{
		SQL:   "SELECT COUNT(*) AS n FROM imported.raw_sales_data",
		Limit: 50,
	})
	if err != nil {
		t.Fatalf("RunQuery failed: %v", err)
	}
	if len(q.Statements) != 1 || q.Statements[0].Error != nil {
		t.Fatalf("unexpected query result: %+v", q)
	}
}

func TestBuildWorkerEnvAllowlistStripsSecrets(t *testing.T) {
	hostEnv := []string{
		"PATH=/usr/local/bin:/usr/bin",
		"HOME=/home/alice",
		"USER=alice",
		"LANG=en_US.UTF-8",
		"LC_ALL=C.UTF-8",
		"LC_CTYPE=en_US.UTF-8",
		"TMPDIR=/tmp/alice",
		"XDG_CACHE_HOME=/home/alice/.cache",
		"XDG_CONFIG_HOME=/home/alice/.config",
		"HTTP_PROXY=http://127.0.0.1:8080",
		"HTTPS_PROXY=http://127.0.0.1:8443",
		"NO_PROXY=localhost,127.0.0.1",
		"http_proxy=http://127.0.0.1:8080",
		"https_proxy=http://127.0.0.1:8443",
		"no_proxy=localhost",
		"VIRTUAL_ENV=/opt/venv",
		"UV_CACHE_DIR=/tmp/uv-cache",
		"SSL_CERT_FILE=/etc/ssl/certs/ca.pem",
		"SSL_CERT_DIR=/etc/ssl/certs",
		// Forbidden secrets and ambient vars
		"GEMINI_API_KEY=AIzaSecretGemini",
		"ANTHROPIC_API_KEY=sk-ant-secret",
		"OPENAI_API_KEY=sk-openai-secret",
		"OLLAMA_HOST=http://127.0.0.1:11434",
		"AWS_SECRET_ACCESS_KEY=aws-secret",
		"GITHUB_TOKEN=ghp_secret",
		"STUDIO_SECRETS_DIR=/home/alice/.config/datagrunt-studio",
		"STUDIO_WORKER_TOKEN=stale-host-token",
		"RANDOM_HOST_SECRET=top-secret",
	}

	cfg := config.Config{
		DataDir:        "/var/lib/studio/data",
		NotebooksDir:   "/var/lib/studio/data/notebooks",
		SeedDir:        "/var/lib/studio/seed",
		MaxUploadBytes: 50 * 1024 * 1024,
	}

	env := worker.BuildWorkerEnv(hostEnv, cfg, "fresh-worker-token")
	got := make(map[string]string, len(env))
	for _, kv := range env {
		k, v, ok := strings.Cut(kv, "=")
		if !ok {
			t.Fatalf("malformed env entry: %q", kv)
		}
		if _, dup := got[k]; dup {
			t.Fatalf("duplicate env key %q", k)
		}
		got[k] = v
	}

	// Required allow-listed entries must be present.
	wantPresent := map[string]string{
		"PATH":                 "/usr/local/bin:/usr/bin",
		"HOME":                 "/home/alice",
		"USER":                 "alice",
		"LANG":                 "en_US.UTF-8",
		"LC_ALL":               "C.UTF-8",
		"LC_CTYPE":             "en_US.UTF-8",
		"TMPDIR":               "/tmp/alice",
		"XDG_CACHE_HOME":       "/home/alice/.cache",
		"XDG_CONFIG_HOME":      "/home/alice/.config",
		"HTTP_PROXY":           "http://127.0.0.1:8080",
		"HTTPS_PROXY":          "http://127.0.0.1:8443",
		"NO_PROXY":             "localhost,127.0.0.1",
		"http_proxy":           "http://127.0.0.1:8080",
		"https_proxy":          "http://127.0.0.1:8443",
		"no_proxy":             "localhost",
		"VIRTUAL_ENV":          "/opt/venv",
		"UV_CACHE_DIR":         "/tmp/uv-cache",
		"SSL_CERT_FILE":        "/etc/ssl/certs/ca.pem",
		"SSL_CERT_DIR":         "/etc/ssl/certs",
		"STUDIO_DATA_DIR":      "/var/lib/studio/data",
		"STUDIO_NOTEBOOKS_DIR": "/var/lib/studio/data/notebooks",
		"STUDIO_SEED_DIR":      "/var/lib/studio/seed",
		"STUDIO_WORKER_TOKEN":  "fresh-worker-token",
		"STUDIO_MAX_UPLOAD_MB": "50",
	}
	for k, want := range wantPresent {
		if got[k] != want {
			t.Fatalf("env[%q] = %q, want %q", k, got[k], want)
		}
	}

	// Forbidden secrets must never be passed.
	forbidden := []string{
		"GEMINI_API_KEY",
		"ANTHROPIC_API_KEY",
		"OPENAI_API_KEY",
		"OLLAMA_HOST",
		"AWS_SECRET_ACCESS_KEY",
		"GITHUB_TOKEN",
		"STUDIO_SECRETS_DIR",
		"RANDOM_HOST_SECRET",
	}
	for _, k := range forbidden {
		if _, exists := got[k]; exists {
			t.Fatalf("forbidden env key %q must not be passed to worker", k)
		}
	}
}

func TestHTTPClientBlocksRedirects(t *testing.T) {
	redirectHit := false
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		redirectHit = true
		w.WriteHeader(http.StatusOK)
	}))
	defer target.Close()

	redirector := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL+"/steal", http.StatusTemporaryRedirect)
	}))
	defer redirector.Close()

	client := worker.NewHTTPClient(redirector.URL, "secret-worker-token")
	_, err := client.RationalizePDF(context.Background(), "doc-1", worker.RationalizeRequest{
		Provider: "gemini",
		APIKey:   "AIzaSyDoNotReplayMe",
	})
	if err == nil {
		t.Fatal("expected redirect response to fail")
	}
	if redirectHit {
		t.Fatal("worker HTTPClient must NEVER follow redirects and replay secrets/tokens")
	}
}

func TestHTTPClientSanitizes422AndNonStringDetailErrors(t *testing.T) {
	t.Run("422_pydantic_array_with_secret_input", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnprocessableEntity)
			_, _ = w.Write([]byte(`{"detail":[{"type":"string_type","loc":["body","api_key"],"msg":"Input should be a valid string","input":"AIzaSySuperSecretKey12345"}]}`))
		}))
		defer srv.Close()

		client := worker.NewHTTPClient(srv.URL, "tok")
		_, err := client.RationalizePDF(context.Background(), "doc-1", worker.RationalizeRequest{Provider: "gemini"})
		if err == nil {
			t.Fatal("expected error for HTTP 422")
		}
		if strings.Contains(err.Error(), "AIzaSySuperSecretKey12345") || strings.Contains(err.Error(), `"input"`) {
			t.Fatalf("422 error leaked raw Pydantic input: %v", err)
		}
	})

	t.Run("400_non_string_detail", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"detail":{"input":"sk-secret-value-leak"}}`))
		}))
		defer srv.Close()

		client := worker.NewHTTPClient(srv.URL, "tok")
		_, err := client.ListDatasets(context.Background())
		if err == nil {
			t.Fatal("expected error for HTTP 400")
		}
		if strings.Contains(err.Error(), "sk-secret-value-leak") {
			t.Fatalf("non-string detail leaked raw JSON: %v", err)
		}
	})

	t.Run("400_plain_string_detail_preserved", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"detail":"Dataset not found."}`))
		}))
		defer srv.Close()

		client := worker.NewHTTPClient(srv.URL, "tok")
		_, err := client.ListDatasets(context.Background())
		if err == nil {
			t.Fatal("expected error for HTTP 400")
		}
		if !strings.Contains(err.Error(), "Dataset not found.") {
			t.Fatalf("expected plain string detail to be preserved, got: %v", err)
		}
	})
}
