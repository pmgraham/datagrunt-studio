package secrets

import (
	"context"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestStoreSetReadMaskDeleteAndPermissions(t *testing.T) {
	t.Setenv("GEMINI_API_KEY", "")
	t.Setenv("ANTHROPIC_API_KEY", "")
	t.Setenv("OPENAI_API_KEY", "")
	t.Setenv("OLLAMA_HOST", "")

	dir := t.TempDir()
	store := NewStore(dir)

	if err := store.Set("gemini", "AIzaSyTestSecretKey1234567890"); err != nil {
		t.Fatalf("Set gemini failed: %v", err)
	}
	info, err := os.Stat(store.FilePath())
	if err != nil {
		t.Fatalf("stat providers.env: %v", err)
	}
	if perm := info.Mode().Perm(); perm != 0o600 {
		t.Fatalf("expected 0600 permissions, got %o", perm)
	}

	val, src := store.Resolve("gemini")
	if val != "AIzaSyTestSecretKey1234567890" || src != "file" {
		t.Fatalf("unexpected resolve: val=%q src=%q", val, src)
	}

	// Statuses must NEVER return the full secret, only last-4 hint.
	for _, st := range store.Statuses() {
		if st.ID == "gemini" {
			if !st.Configured || st.Source != "file" || st.Hint != "••••7890" {
				t.Fatalf("unexpected gemini status: %+v", st)
			}
			if strings.Contains(st.Hint, "AIzaSy") {
				t.Fatal("secret prefix leaked into status hint")
			}
		}
	}

	// Process env takes read-only precedence over providers.env.
	t.Setenv("GEMINI_API_KEY", "AIzaSyProcessEnvKeyZZZZ9999")
	val, src = store.Resolve("gemini")
	if val != "AIzaSyProcessEnvKeyZZZZ9999" || src != "env" {
		t.Fatalf("expected env precedence, got val=%q src=%q", val, src)
	}

	if err := store.Delete("gemini"); err != nil {
		t.Fatalf("Delete failed: %v", err)
	}
	t.Setenv("GEMINI_API_KEY", "")
	if _, src := store.Resolve("gemini"); src != "none" {
		t.Fatalf("expected none after delete, got %q", src)
	}
}

func TestStoreRejectsInjectionSymlinkAndRemoteHTTPOllama(t *testing.T) {
	dir := t.TempDir()
	store := NewStore(dir)

	if err := store.Set("gemini", "goodkey\nEVIL=1"); err == nil {
		t.Fatal("expected newline injection to fail")
	}
	if err := store.Set("ollama", "http://169.254.169.254/latest"); err == nil {
		t.Fatal("expected non-loopback HTTP Ollama URL to fail")
	}
	if err := store.Set("ollama", "http://127.0.0.1:11434"); err != nil {
		t.Fatalf("expected loopback Ollama URL to succeed: %v", err)
	}
	if val, _ := store.Resolve("ollama"); val != "http://127.0.0.1:11434/v1" {
		t.Fatalf("expected normalized /v1 Ollama URL, got %q", val)
	}

	// Symlink attack check
	symDir := t.TempDir()
	target := filepath.Join(symDir, "target.env")
	_ = os.WriteFile(target, []byte("GEMINI_API_KEY=leak\n"), 0o600)
	_ = os.Symlink(target, filepath.Join(symDir, "providers.env"))
	symStore := NewStore(symDir)
	if err := symStore.Set("openai", "sk-123456789012"); err == nil {
		t.Fatal("expected symlink overwrite to be refused")
	}
}

func TestProviderConnectionUsesAuthHeadersOnly(t *testing.T) {
	t.Setenv("GEMINI_API_KEY", "")
	t.Setenv("OPENAI_API_KEY", "")

	var sawGeminiHeader string
	var sawQuery string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		sawGeminiHeader = r.Header.Get("x-goog-api-key")
		sawQuery = r.URL.RawQuery
		if sawGeminiHeader == "valid-secret-key-1234" {
			w.WriteHeader(http.StatusOK)
			return
		}
		w.WriteHeader(http.StatusUnauthorized)
	}))
	defer srv.Close()

	store := NewStore(t.TempDir())
	store.testEndpoints = map[string]string{"gemini": srv.URL}

	_ = store.Set("gemini", "valid-secret-key-1234")
	res := store.TestProvider(context.Background(), "gemini")
	if !res.OK {
		t.Fatalf("expected OK test result, got %+v", res)
	}
	if sawGeminiHeader != "valid-secret-key-1234" {
		t.Fatalf("expected x-goog-api-key header, got %q", sawGeminiHeader)
	}
	if strings.Contains(sawQuery, "valid-secret") {
		t.Fatal("API key must never appear in URL query")
	}

	_ = store.Set("gemini", "bad-secret-key-0000")
	badRes := store.TestProvider(context.Background(), "gemini")
	if badRes.OK {
		t.Fatalf("expected failed auth test, got %+v", badRes)
	}
	if strings.Contains(badRes.Message, "bad-secret-key") {
		t.Fatal("API key must never appear in error message")
	}
}

func TestListModelsPrioritizesGemini4Models(t *testing.T) {
	t.Setenv("GEMINI_API_KEY", "")
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"models":[
			{"name":"models/gemini-2.5-flash","displayName":"Gemini 2.5 Flash","supportedGenerationMethods":["generateContent"]},
			{"name":"models/gemini-4-neon","displayName":"Gemini 4 Neon","supportedGenerationMethods":["generateContent"]},
			{"name":"models/gemini-4-carbon","displayName":"Gemini 4 Carbon","supportedGenerationMethods":["generateContent"]},
			{"name":"models/gemini-4-hydrogen","displayName":"Gemini 4 Hydrogen","supportedGenerationMethods":["generateContent"]},
			{"name":"models/gemini-3.8-flash-tts","displayName":"TTS","supportedGenerationMethods":["generateContent"]}
		]}`))
	}))
	defer srv.Close()

	store := NewStore(t.TempDir())
	store.testEndpoints = map[string]string{"gemini": srv.URL}
	_ = store.Set("gemini", "test-key-1234567890")

	models := store.ListModels(context.Background(), "gemini")
	if len(models) != 3 {
		t.Fatalf("expected 3 filtered Gemini 4 models, got %+v", models)
	}
	if models[0].ID != "gemini-4-hydrogen" || models[1].ID != "gemini-4-carbon" || models[2].ID != "gemini-4-neon" {
		t.Fatalf("unexpected model ordering: %+v", models)
	}
}
