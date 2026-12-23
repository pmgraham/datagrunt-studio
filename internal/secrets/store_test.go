package secrets

import (
	"context"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"unicode/utf8"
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
	t.Setenv("GEMINI_API_KEY", "")
	t.Setenv("ANTHROPIC_API_KEY", "")
	t.Setenv("OPENAI_API_KEY", "")
	t.Setenv("OLLAMA_HOST", "")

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
	target := filepath.Join(symDir, "target.json")
	_ = os.WriteFile(target, []byte(`{"GEMINI_API_KEY":"leak"}`), 0o600)
	_ = os.Symlink(target, filepath.Join(symDir, "providers.json"))
	symStore := NewStore(symDir)
	err := symStore.Set("openai", "sk-123456789012")
	if err == nil {
		t.Fatal("expected symlink overwrite to be refused")
	}
	if strings.Contains(err.Error(), symDir) {
		t.Fatalf("error must not expose raw filesystem path: %v", err)
	}
	if val, src := symStore.Resolve("gemini"); val != "" || src != "none" {
		t.Fatalf("expected symlink read to be refused, got val=%q src=%q", val, src)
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
			{"name":"models/gemini-helium","displayName":"Gemini Helium","supportedGenerationMethods":["generateContent"]},
			{"name":"models/gemini-3.8-flash-tts","displayName":"TTS","supportedGenerationMethods":["generateContent"]}
		]}`))
	}))
	defer srv.Close()

	store := NewStore(t.TempDir())
	store.testEndpoints = map[string]string{"gemini": srv.URL}
	_ = store.Set("gemini", "test-key-1234567890")

	models := store.ListModels(context.Background(), "gemini")
	if len(models) != 4 {
		t.Fatalf("expected 4 filtered Gemini models, got %+v", models)
	}
	if models[0].ID != "gemini-helium" || models[1].ID != "gemini-4-hydrogen" || models[2].ID != "gemini-4-carbon" || models[3].ID != "gemini-4-neon" {
		t.Fatalf("unexpected model ordering: %+v", models)
	}
	if fb := FallbackModels("gemini"); len(fb) == 0 || fb[0].ID != "gemini-helium" {
		t.Fatalf("expected gemini-helium as first fallback model, got %+v", fb)
	}
}

func TestStoreJSONFormatMetacharactersAndDisplayPath(t *testing.T) {
	t.Setenv("GEMINI_API_KEY", "")
	dir := t.TempDir()
	store := NewStore(dir)

	if filepath.Base(store.FilePath()) != "providers.json" {
		t.Fatalf("expected providers.json, got %q", store.FilePath())
	}
	if !strings.HasSuffix(store.DisplayPath(), "providers.json") {
		t.Fatalf("unexpected DisplayPath: %q", store.DisplayPath())
	}

	// Single quotes and shell metacharacters must be preserved intact in JSON.
	secretWithQuotes := "sk-live-'abc`;$(id)|&def1234"
	if err := store.Set("gemini", secretWithQuotes); err != nil {
		t.Fatalf("Set with special chars failed: %v", err)
	}
	val, src := store.Resolve("gemini")
	if val != secretWithQuotes || src != "file" {
		t.Fatalf("expected exact round-trip, got val=%q src=%q", val, src)
	}
}

func TestStoreLegacyEnvMigration(t *testing.T) {
	t.Setenv("GEMINI_API_KEY", "")
	t.Setenv("OPENAI_API_KEY", "")

	dir := t.TempDir()
	legacyPath := filepath.Join(dir, "providers.env")
	if err := os.WriteFile(legacyPath, []byte("# legacy\nGEMINI_API_KEY='AIzaLegacyKey123456'\nOPENAI_API_KEY=sk-legacy-9999\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	store := NewStore(dir)
	val, src := store.Resolve("gemini")
	if val != "AIzaLegacyKey123456" || src != "file" {
		t.Fatalf("expected migrated legacy value, got val=%q src=%q", val, src)
	}
	// providers.json must now exist with mode 0600.
	info, err := os.Stat(store.FilePath())
	if err != nil {
		t.Fatalf("expected providers.json after migration: %v", err)
	}
	if perm := info.Mode().Perm(); perm != 0o600 {
		t.Fatalf("expected 0600 on migrated providers.json, got %o", perm)
	}
	// Second key should also be present in migrated store.
	if oval, osrc := store.Resolve("openai"); oval != "sk-legacy-9999" || osrc != "file" {
		t.Fatalf("expected migrated openai key, got val=%q src=%q", oval, osrc)
	}

	// Legacy providers.env with loose permissions must NOT be trusted.
	badDir := t.TempDir()
	badLegacy := filepath.Join(badDir, "providers.env")
	if err := os.WriteFile(badLegacy, []byte("GEMINI_API_KEY=AIzaUnsafePerms12345\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	badStore := NewStore(badDir)
	if v, s := badStore.Resolve("gemini"); v != "" || s != "none" {
		t.Fatalf("expected loose legacy file to be rejected, got val=%q src=%q", v, s)
	}
}

func TestStoreRejectsUnsafePermissionsNonRegularAndHidesPaths(t *testing.T) {
	t.Setenv("GEMINI_API_KEY", "")

	// Unsafe permissions (group/other readable)
	dir := t.TempDir()
	p := filepath.Join(dir, "providers.json")
	if err := os.WriteFile(p, []byte(`{"GEMINI_API_KEY":"AIzaWorldReadable1234"}`), 0o644); err != nil {
		t.Fatal(err)
	}
	store := NewStore(dir)
	if v, s := store.Resolve("gemini"); v != "" || s != "none" {
		t.Fatalf("expected unsafe mode file to be ignored on Resolve, got val=%q src=%q", v, s)
	}
	if err := store.Set("gemini", "AIzaNewSecretKey12345"); err == nil {
		t.Fatal("expected Set to fail when existing file has unsafe permissions")
	} else if strings.Contains(err.Error(), dir) {
		t.Fatalf("Set error leaked raw filesystem path: %v", err)
	}
	if err := store.Delete("gemini"); err == nil {
		t.Fatal("expected Delete to fail when existing file has unsafe permissions")
	} else if strings.Contains(err.Error(), dir) {
		t.Fatalf("Delete error leaked raw filesystem path: %v", err)
	}

	// Non-regular file (directory at providers.json)
	dir2 := t.TempDir()
	if err := os.Mkdir(filepath.Join(dir2, "providers.json"), 0o700); err != nil {
		t.Fatal(err)
	}
	store2 := NewStore(dir2)
	if err := store2.Set("gemini", "AIzaNewSecretKey12345"); err == nil {
		t.Fatal("expected Set to fail when providers.json is a directory")
	} else if strings.Contains(err.Error(), dir2) {
		t.Fatalf("error leaked raw filesystem path: %v", err)
	}

	// Invalid secretsDir (regular file instead of directory)
	dir3 := t.TempDir()
	notADir := filepath.Join(dir3, "file_not_dir")
	if err := os.WriteFile(notADir, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	store3 := NewStore(notADir)
	if err := store3.Set("gemini", "AIzaNewSecretKey12345"); err == nil {
		t.Fatal("expected Set to fail when secretsDir is a regular file")
	} else if strings.Contains(err.Error(), dir3) {
		t.Fatalf("error leaked raw filesystem path: %v", err)
	}
}

func TestMaskSecretSlicesByRunes(t *testing.T) {
	if got := MaskSecret("abcdefghαβγδ"); got != "••••αβγδ" {
		t.Fatalf("MaskSecret multibyte = %q, want ••••αβγδ", got)
	}
	if got := MaskSecret("abcdefghαβγδ"); !utf8.ValidString(got) {
		t.Fatalf("MaskSecret produced invalid UTF-8: %q", got)
	}
	// 8 runes (16 UTF-8 bytes) must be treated as < 12 runes -> "saved".
	if got := MaskSecret("αβγδεζηθ"); got != "saved" {
		t.Fatalf("MaskSecret 8-rune multibyte = %q, want saved", got)
	}
}

func TestNormalizeOllamaURLHardening(t *testing.T) {
	valid := []struct {
		in   string
		want string
	}{
		{"", DefaultOllamaURL},
		{"http://127.0.0.1:11434", "http://127.0.0.1:11434/v1"},
		{"http://localhost:11434/", "http://localhost:11434/v1"},
		{"http://[::1]:11434/v1", "http://[::1]:11434/v1"},
		{"https://ollama.example.com:11434", "https://ollama.example.com:11434/v1"},
		{"https://8.8.8.8:11434", "https://8.8.8.8:11434/v1"},
	}
	for _, tc := range valid {
		got, err := NormalizeOllamaURL(tc.in)
		if err != nil {
			t.Fatalf("NormalizeOllamaURL(%q) unexpected error: %v", tc.in, err)
		}
		if got != tc.want {
			t.Fatalf("NormalizeOllamaURL(%q) = %q, want %q", tc.in, got, tc.want)
		}
	}

	invalid := []string{
		"http://user:pass@127.0.0.1:11434",
		"https://user@ollama.example.com",
		"http://127.0.0.1:8001/health?",
		"http://127.0.0.1:11434?x=1",
		"https://ollama.example.com?x=1",
		"http://127.0.0.1:11434#frag",
		"http://127.0.0.1:11434#",
		"https://ollama.example.com#frag",
		"http://127.0.0.1:11434/v1;param=1",
		"http://127.0.0.2:11434",
		"http://169.254.169.254/latest",
		"http://10.0.0.1:11434",
		"http://ollama.example.com:11434",
		"ftp://127.0.0.1:11434",
		"https://127.0.0.1:11434",
		"https://[::1]:11434",
		"https://169.254.169.254",
		"https://10.0.0.1",
		"https://172.16.0.1",
		"https://192.168.1.1",
		"https://[fc00::1]",
		"https://[fd12::1]",
		"https://[fe80::1]",
		"https://[fe80::1%25eth0]",
		"https://0.0.0.0",
		"https://[::]",
		"https://224.0.0.1",
		"https://127.0.0.2",
		"https://[::ffff:169.254.169.254]",
		"https://100.64.0.1",
	}
	for _, raw := range invalid {
		if got, err := NormalizeOllamaURL(raw); err == nil {
			t.Fatalf("NormalizeOllamaURL(%q) expected error, got %q", raw, got)
		}
	}
}

func TestSafeDialContextBlocksPrivateResolvedIPs(t *testing.T) {
	dialCalled := false
	fakeDial := func(ctx context.Context, network, addr string) (net.Conn, error) {
		dialCalled = true
		return nil, context.Canceled
	}

	for _, blockedIP := range []string{"169.254.169.254", "10.0.0.1", "127.0.0.1", "fc00::1", "fe80::1"} {
		dialCalled = false
		lookup := func(ctx context.Context, host string) ([]net.IPAddr, error) {
			return []net.IPAddr{{IP: net.ParseIP(blockedIP)}}, nil
		}
		_, err := safeDialWithDeps(context.Background(), "tcp", "rebind.attacker.example:443", lookup, fakeDial)
		if err == nil {
			t.Fatalf("expected DNS resolution to %s to be blocked", blockedIP)
		}
		if dialCalled {
			t.Fatalf("dialer should NOT have been called for blocked IP %s", blockedIP)
		}
	}

	// Explicit loopback literal (e.g. httptest or local Ollama) is allowed.
	dialCalled = false
	lookup := func(ctx context.Context, host string) ([]net.IPAddr, error) {
		t.Fatal("lookup should not be needed for loopback literal")
		return nil, nil
	}
	_, _ = safeDialWithDeps(context.Background(), "tcp", "127.0.0.1:11434", lookup, fakeDial)
	if !dialCalled {
		t.Fatal("expected loopback literal 127.0.0.1 to be permitted by dialer")
	}
}
