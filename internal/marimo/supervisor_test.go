package marimo

import (
	"bufio"
	"context"
	"encoding/base64"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/pmgraham/datagrunt-studio/internal/config"
)

func TestBuildMarimoEnvStripsSecrets(t *testing.T) {
	hostEnv := []string{
		"PATH=/usr/bin:/bin",
		"HOME=/home/tester",
		"USER=tester",
		"LANG=en_US.UTF-8",
		"TMPDIR=/tmp/custom",
		"LC_ALL=C.UTF-8",
		"XDG_CACHE_HOME=/cache",
		"UV_CACHE_DIR=/uvcache",
		"HTTP_PROXY=http://proxy.local:8080",
		"HTTPS_PROXY=https://proxy.local:8443",
		"NO_PROXY=127.0.0.1",
		"http_proxy=http://proxy.local:8080",
		"https_proxy=https://proxy.local:8443",
		"no_proxy=localhost",
		"VIRTUAL_ENV=/opt/venv",
		"SSL_CERT_FILE=/etc/ssl/cert.pem",
		"SSL_CERT_DIR=/etc/ssl/certs",
		"PATH=/duplicate/should/be/dropped",
		// Secrets that must never leak.
		"GEMINI_API_KEY=secret-gemini",
		"ANTHROPIC_API_KEY=secret-anthropic",
		"OPENAI_API_KEY=secret-openai",
		"OLLAMA_HOST=http://secret-ollama:11434",
		"AWS_SECRET_ACCESS_KEY=secret-aws",
		"AWS_ACCESS_KEY_ID=AKIASECRET",
		"GITHUB_TOKEN=ghp_secret",
		"STUDIO_SECRETS_DIR=/secret/dir",
		"STUDIO_WORKER_TOKEN=worker-secret",
		"STUDIO_DATA_DIR=/should/be/overridden",
		"STUDIO_NOTEBOOKS_DIR=/should/be/overridden",
		"STUDIO_MARIMO_TOKEN=old-token",
		"ARBITRARY_SECRET=nope",
	}

	cfg := config.Config{
		DataDir:      "/data/studio",
		NotebooksDir: "/data/studio/notebooks",
	}
	got := BuildMarimoEnv(hostEnv, cfg, "fresh-marimo-token")
	envMap := make(map[string]string, len(got))
	for _, entry := range got {
		k, v, ok := strings.Cut(entry, "=")
		if !ok {
			t.Fatalf("malformed env entry %q", entry)
		}
		if _, dup := envMap[k]; dup {
			t.Fatalf("duplicate env key %q", k)
		}
		envMap[k] = v
	}

	wantPresent := map[string]string{
		"PATH":                            "/usr/bin:/bin",
		"HOME":                            "/home/tester",
		"USER":                            "tester",
		"LANG":                            "en_US.UTF-8",
		"TMPDIR":                          "/tmp/custom",
		"LC_ALL":                          "C.UTF-8",
		"XDG_CACHE_HOME":                  "/cache",
		"UV_CACHE_DIR":                    "/uvcache",
		"HTTP_PROXY":                      "http://proxy.local:8080",
		"HTTPS_PROXY":                     "https://proxy.local:8443",
		"NO_PROXY":                        "127.0.0.1",
		"http_proxy":                      "http://proxy.local:8080",
		"https_proxy":                     "https://proxy.local:8443",
		"no_proxy":                        "localhost",
		"VIRTUAL_ENV":                     "/opt/venv",
		"SSL_CERT_FILE":                   "/etc/ssl/cert.pem",
		"SSL_CERT_DIR":                    "/etc/ssl/certs",
		"STUDIO_DATA_DIR":                 "/data/studio",
		"STUDIO_NOTEBOOKS_DIR":            "/data/studio/notebooks",
		"STUDIO_MARIMO_TOKEN":             "fresh-marimo-token",
		"MARIMO_SERVER_SKIP_UPDATE_CHECK": "1",
	}
	for k, want := range wantPresent {
		if envMap[k] != want {
			t.Errorf("env[%q] = %q, want %q", k, envMap[k], want)
		}
	}

	forbidden := []string{
		"GEMINI_API_KEY",
		"ANTHROPIC_API_KEY",
		"OPENAI_API_KEY",
		"OLLAMA_HOST",
		"AWS_SECRET_ACCESS_KEY",
		"AWS_ACCESS_KEY_ID",
		"GITHUB_TOKEN",
		"STUDIO_SECRETS_DIR",
		"STUDIO_WORKER_TOKEN",
		"ARBITRARY_SECRET",
	}
	for _, k := range forbidden {
		if v, exists := envMap[k]; exists {
			t.Errorf("secret env key %q leaked with value %q", k, v)
		}
	}

	// Verify STUDIO_NOTEBOOKS_DIR is omitted when empty.
	emptyNB := BuildMarimoEnv([]string{"PATH=/bin"}, config.Config{DataDir: "/d"}, "tok")
	for _, entry := range emptyNB {
		if strings.HasPrefix(entry, "STUDIO_NOTEBOOKS_DIR=") {
			t.Errorf("unexpected STUDIO_NOTEBOOKS_DIR when cfg.NotebooksDir is empty: %q", entry)
		}
	}
}

func TestAllowedOrigins(t *testing.T) {
	tests := []struct {
		name string
		cfg  config.Config
		want []string
	}{
		{
			name: "port zero returns nil",
			cfg:  config.Config{Host: "127.0.0.1", Port: 0},
			want: nil,
		},
		{
			name: "loopback default",
			cfg:  config.Config{Host: "127.0.0.1", Port: 3000},
			want: []string{
				"http://127.0.0.1:3000",
				"http://localhost:3000",
				"http://[::1]:3000",
			},
		},
		{
			name: "non-loopback disabled ignores custom host",
			cfg:  config.Config{Host: "studio.internal", Port: 8080, AllowNonLoopback: false},
			want: []string{
				"http://127.0.0.1:8080",
				"http://localhost:8080",
				"http://[::1]:8080",
			},
		},
		{
			name: "non-loopback enabled adds specific host",
			cfg:  config.Config{Host: "studio.internal", Port: 8080, AllowNonLoopback: true},
			want: []string{
				"http://127.0.0.1:8080",
				"http://localhost:8080",
				"http://[::1]:8080",
				"http://studio.internal:8080",
			},
		},
		{
			name: "non-loopback wildcard excluded",
			cfg:  config.Config{Host: "0.0.0.0", Port: 8080, AllowNonLoopback: true},
			want: []string{
				"http://127.0.0.1:8080",
				"http://localhost:8080",
				"http://[::1]:8080",
			},
		},
		{
			name: "non-loopback ipv6 wildcard excluded",
			cfg:  config.Config{Host: "::", Port: 8080, AllowNonLoopback: true},
			want: []string{
				"http://127.0.0.1:8080",
				"http://localhost:8080",
				"http://[::1]:8080",
			},
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got := AllowedOrigins(tc.cfg)
			if !slices.Equal(got, tc.want) {
				t.Errorf("AllowedOrigins(%+v) = %v, want %v", tc.cfg, got, tc.want)
			}
		})
	}
}

func TestProxyRewritesAuthLocationCookiesAndHeaders(t *testing.T) {
	const token = "secret-tok"
	wantAuth := "Basic " + base64.StdEncoding.EncodeToString([]byte("studio:"+token))

	var gotAuth, gotHost, gotXFP, gotXFH, gotPath string
	var backendPort string

	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("Authorization")
		gotHost = r.Host
		gotXFP = r.Header.Get("X-Forwarded-Proto")
		gotXFH = r.Header.Get("X-Forwarded-Host")
		gotPath = r.URL.RequestURI()

		w.Header().Set("Location", "http://127.0.0.1:"+backendPort+"/notebooks/login?x=1")
		w.Header().Add("Set-Cookie", "studio_csrf=evil; Path=/; HttpOnly")
		w.Header().Add("Set-Cookie", "marimo_sid=abc; Path=/; HttpOnly")
		w.Header().Add("Set-Cookie", "marimo_pref=1; SameSite=Lax")
		w.Header().Set("X-Frame-Options", "DENY")
		w.Header().Set("Content-Security-Policy", "default-src 'none'")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("Referrer-Policy", "no-referrer")
		w.WriteHeader(http.StatusFound)
		_, _ = w.Write([]byte("redirect"))
	}))
	defer backend.Close()

	target, err := url.Parse(backend.URL)
	if err != nil {
		t.Fatalf("parse backend URL: %v", err)
	}
	backendPort = target.Port()

	discardLogger := slog.New(slog.NewTextHandler(io.Discard, nil))
	handler := NewProxyHandler(target, token, true, discardLogger)

	req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:3000/notebooks/app?tab=1", nil)
	req.Host = "127.0.0.1:3000"
	req.Header.Set("Authorization", "Bearer attacker")
	req.Header.Set("X-Forwarded-Proto", "https")

	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	resp := rec.Result()
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusFound {
		t.Fatalf("status = %d, want %d", resp.StatusCode, http.StatusFound)
	}
	if gotAuth != wantAuth {
		t.Errorf("upstream Authorization = %q, want %q", gotAuth, wantAuth)
	}
	if gotHost != "127.0.0.1:3000" {
		t.Errorf("upstream Host = %q, want %q", gotHost, "127.0.0.1:3000")
	}
	if gotXFP != "https" {
		t.Errorf("upstream X-Forwarded-Proto = %q, want %q", gotXFP, "https")
	}
	if gotXFH != "127.0.0.1:3000" {
		t.Errorf("upstream X-Forwarded-Host = %q, want %q", gotXFH, "127.0.0.1:3000")
	}
	if gotPath != "/notebooks/app?tab=1" {
		t.Errorf("upstream path = %q, want %q", gotPath, "/notebooks/app?tab=1")
	}

	if loc := resp.Header.Get("Location"); loc != "/notebooks/login?x=1" {
		t.Errorf("Location = %q, want %q", loc, "/notebooks/login?x=1")
	}

	setCookies := resp.Header.Values("Set-Cookie")
	wantCookies := []string{
		"marimo_sid=abc; Path=/notebooks; HttpOnly",
		"marimo_pref=1; SameSite=Lax; Path=/notebooks",
	}
	if !slices.Equal(setCookies, wantCookies) {
		t.Errorf("Set-Cookie = %v, want %v", setCookies, wantCookies)
	}

	for _, hdr := range []string{"X-Frame-Options", "Content-Security-Policy", "X-Content-Type-Options", "Referrer-Policy"} {
		if v := resp.Header.Get(hdr); v != "" {
			t.Errorf("expected upstream header %s to be stripped, got %q", hdr, v)
		}
	}

	// Verify ErrorHandler returns 502 without leaking backend port or URL.
	backend.Close()
	errReq := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:3000/notebooks/", nil)
	errReq.Host = "127.0.0.1:3000"
	errRec := httptest.NewRecorder()
	handler.ServeHTTP(errRec, errReq)
	errBody := errRec.Body.String()
	if errRec.Code != http.StatusBadGateway {
		t.Errorf("closed backend status = %d, want %d", errRec.Code, http.StatusBadGateway)
	}
	if strings.Contains(errBody, backendPort) || strings.Contains(errBody, "127.0.0.1") {
		t.Errorf("502 body leaked backend details: %q", errBody)
	}
	if !strings.Contains(errBody, "Notebook server unavailable") {
		t.Errorf("502 body = %q, want generic unavailable message", errBody)
	}
}

func TestSupervisorStartsRealMarimoAndProxiesHTTPAndWebSocket(t *testing.T) {
	workerDir, err := filepath.Abs(filepath.Join("..", "..", "worker"))
	if err != nil {
		t.Fatalf("resolve worker dir: %v", err)
	}
	venvPython := filepath.Join(workerDir, ".venv", "bin", "python")
	launcherPy := filepath.Join(workerDir, "studio_worker", "marimo_launcher.py")
	if _, err := os.Stat(venvPython); err != nil {
		t.Skipf("worker venv python not found (%s): %v", venvPython, err)
	}
	if _, err := os.Stat(launcherPy); err != nil {
		t.Skipf("marimo launcher not found (%s): %v", launcherPy, err)
	}

	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen ephemeral port: %v", err)
	}
	proxyPort := ln.Addr().(*net.TCPAddr).Port

	dataDir := t.TempDir()
	notebooksDir := filepath.Join(dataDir, "notebooks")
	if err := os.MkdirAll(notebooksDir, 0o700); err != nil {
		t.Fatalf("create notebooks dir: %v", err)
	}
	nbContent := "import marimo\napp = marimo.App()\n"
	if err := os.WriteFile(filepath.Join(notebooksDir, "hello.py"), []byte(nbContent), 0o600); err != nil {
		t.Fatalf("write sample notebook: %v", err)
	}

	cfg := config.Config{
		Host:                 "127.0.0.1",
		Port:                 proxyPort,
		DataDir:              dataDir,
		NotebooksDir:         notebooksDir,
		WorkerDir:            workerDir,
		MarimoEnabled:        true,
		MarimoStartupTimeout: 30 * time.Second,
	}

	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	sup := NewSupervisor(cfg, logger)
	if got := sup.Status(); got != "idle" {
		t.Fatalf("initial status = %q, want %q", got, "idle")
	}
	t.Cleanup(func() { sup.Stop() })

	srv := httptest.NewUnstartedServer(sup.Handler())
	srv.Listener = ln
	srv.Start()
	defer srv.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 40*time.Second)
	defer cancel()
	if err := sup.EnsureStarted(ctx); err != nil {
		t.Fatalf("EnsureStarted: %v", err)
	}
	if got := sup.Status(); got != "running" {
		t.Fatalf("status after start = %q, want %q", got, "running")
	}

	sup.mu.RLock()
	target := sup.targetURL
	sup.mu.RUnlock()
	if target == nil {
		t.Fatalf("targetURL is nil after EnsureStarted")
	}

	// Direct unauthenticated loopback request must NOT return 200.
	noRedirectClient := &http.Client{
		Timeout: 5 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	directResp, err := noRedirectClient.Get(target.String() + "/notebooks/")
	if err != nil {
		t.Fatalf("direct loopback GET failed: %v", err)
	}
	_, _ = io.Copy(io.Discard, directResp.Body)
	_ = directResp.Body.Close()
	if directResp.StatusCode == http.StatusOK {
		t.Fatalf("direct unauthenticated loopback GET returned 200 OK; token auth not enforced")
	}

	// Proxied GET /notebooks/ should succeed with HTML containing "marimo" and no backend port leak.
	proxiedResp, err := noRedirectClient.Get(srv.URL + "/notebooks/")
	if err != nil {
		t.Fatalf("proxied GET /notebooks/ failed: %v", err)
	}
	bodyBytes, err := io.ReadAll(proxiedResp.Body)
	_ = proxiedResp.Body.Close()
	if err != nil {
		t.Fatalf("read proxied GET body: %v", err)
	}
	body := string(bodyBytes)
	if proxiedResp.StatusCode != http.StatusOK {
		t.Fatalf("proxied GET /notebooks/ status = %d, want 200; headers=%v body=%q", proxiedResp.StatusCode, proxiedResp.Header, body)
	}
	if !strings.Contains(strings.ToLower(body), "marimo") {
		t.Fatalf("proxied GET /notebooks/ HTML did not contain 'marimo'")
	}
	sup.mu.RLock()
	tok := sup.token
	sup.mu.RUnlock()
	if strings.Contains(body, target.Host) {
		t.Fatalf("proxied GET /notebooks/ HTML leaked backend host:port %s", target.Host)
	}
	if tok != "" && strings.Contains(body, tok) {
		t.Fatalf("proxied GET /notebooks/ HTML leaked marimo auth token")
	}

	// Build raw TCP WebSocket upgrade request against the httptest proxy.
	conn, err := net.DialTimeout("tcp", ln.Addr().String(), 5*time.Second)
	if err != nil {
		t.Fatalf("dial proxy tcp: %v", err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(5 * time.Second))

	var cookieHeader string
	if cookies := proxiedResp.Cookies(); len(cookies) > 0 {
		parts := make([]string, 0, len(cookies))
		for _, c := range cookies {
			parts = append(parts, c.Name+"="+c.Value)
		}
		cookieHeader = "Cookie: " + strings.Join(parts, "; ") + "\r\n"
	}

	hostHeader := fmt.Sprintf("127.0.0.1:%d", proxyPort)
	rawReq := "GET /notebooks/ws?session_id=test-session-123&file=hello.py HTTP/1.1\r\n" +
		"Host: " + hostHeader + "\r\n" +
		"Origin: http://" + hostHeader + "\r\n" +
		"Upgrade: websocket\r\n" +
		"Connection: Upgrade\r\n" +
		"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n" +
		"Sec-WebSocket-Version: 13\r\n" +
		cookieHeader +
		"\r\n"
	if _, err := conn.Write([]byte(rawReq)); err != nil {
		t.Fatalf("write WebSocket upgrade request: %v", err)
	}

	br := bufio.NewReader(conn)
	parsedReq, err := http.ReadRequest(bufio.NewReader(strings.NewReader(rawReq)))
	if err != nil {
		t.Fatalf("parse raw ws request: %v", err)
	}
	wsResp, err := http.ReadResponse(br, parsedReq)
	if err != nil {
		t.Fatalf("read WebSocket upgrade response: %v", err)
	}
	defer wsResp.Body.Close()

	if wsResp.StatusCode != http.StatusSwitchingProtocols {
		wsBody, _ := io.ReadAll(io.LimitReader(wsResp.Body, 4096))
		t.Fatalf("WebSocket upgrade status = %d %s, want 101 Switching Protocols; headers=%v body=%q",
			wsResp.StatusCode, wsResp.Status, wsResp.Header, string(wsBody))
	}

	sup.Stop()
	if got := sup.Status(); got != "stopped" {
		t.Fatalf("status after Stop = %q, want %q", got, "stopped")
	}
}
