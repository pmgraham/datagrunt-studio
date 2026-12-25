package marimo

import (
	"bufio"
	"bytes"
	"compress/gzip"
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"net/http/httputil"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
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
		{
			name: "appends explicit allowed origins after defaults",
			cfg: config.Config{
				Host: "127.0.0.1",
				Port: 3000,
				AllowedOrigins: []string{
					"https://studio.example.com",
					"  https://app.example.com:8443  ",
					"",
				},
			},
			want: []string{
				"http://127.0.0.1:3000",
				"http://localhost:3000",
				"http://[::1]:3000",
				"https://studio.example.com",
				"https://app.example.com:8443",
			},
		},
		{
			name: "deduplicates case-insensitively against defaults host and explicit entries",
			cfg: config.Config{
				Host:             "studio.internal",
				Port:             8080,
				AllowNonLoopback: true,
				AllowedOrigins: []string{
					"HTTP://LOCALHOST:8080",
					"http://STUDIO.INTERNAL:8080",
					"https://Extra.Example.com",
					"HTTPS://extra.example.com",
					"https://second.example.com",
				},
			},
			want: []string{
				"http://127.0.0.1:8080",
				"http://localhost:8080",
				"http://[::1]:8080",
				"http://studio.internal:8080",
				"https://Extra.Example.com",
				"https://second.example.com",
			},
		},
		{
			name: "port zero returns explicit allowed origins when present",
			cfg: config.Config{
				Host: "127.0.0.1",
				Port: 0,
				AllowedOrigins: []string{
					"https://studio.example.com",
					"HTTPS://STUDIO.EXAMPLE.COM",
					"   ",
					"http://app.example.com:3000",
				},
			},
			want: []string{
				"https://studio.example.com",
				"http://app.example.com:3000",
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

func setupFakeMarimo(t *testing.T, gated bool) (cfg config.Config, counterPath, startedPath string, release func()) {
	t.Helper()

	python3Path, err := exec.LookPath("python3")
	if err != nil {
		t.Fatalf("python3 required for fake marimo shim: %v", err)
	}

	root := t.TempDir()
	workerDir := filepath.Join(root, "worker")
	binDir := filepath.Join(workerDir, ".venv", "bin")
	dataDir := filepath.Join(root, "data")
	notebooksDir := filepath.Join(dataDir, "notebooks")
	for _, dir := range []string{binDir, notebooksDir} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatalf("mkdir %s: %v", dir, err)
		}
	}

	counterPath = filepath.Join(root, "invocations.log")
	startedPath = filepath.Join(root, "started.flag")
	gatePath := ""
	if gated {
		gatePath = filepath.Join(root, "release.gate")
	}

	shimPy := filepath.Join(workerDir, "fake_marimo.py")
	pyScript := fmt.Sprintf(`import http.server
import os
import signal
import sys
import time

COUNTER_PATH = %q
STARTED_PATH = %q
GATE_PATH = %q

running = True

def handle_term(signum, frame):
    global running
    running = False

signal.signal(signal.SIGTERM, handle_term)
signal.signal(signal.SIGINT, handle_term)

with open(COUNTER_PATH, "a", encoding="utf-8") as f:
    f.write("1\n")
    f.flush()

with open(STARTED_PATH, "w", encoding="utf-8") as f:
    f.write(str(os.getpid()))
    f.flush()

port_file = None
args = sys.argv[1:]
for i, arg in enumerate(args):
    if arg == "--port-file" and i + 1 < len(args):
        port_file = args[i + 1]
        break

if GATE_PATH:
    while running and not os.path.exists(GATE_PATH):
        time.sleep(0.02)

if not running:
    sys.exit(0)

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/notebooks/health":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format, *args):
        return

server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
server.timeout = 0.05
if port_file:
    tmp = port_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(str(server.server_address[1]))
        f.flush()
    os.replace(tmp, port_file)

while running:
    server.handle_request()

server.server_close()
`, counterPath, startedPath, gatePath)
	if err := os.WriteFile(shimPy, []byte(pyScript), 0o600); err != nil {
		t.Fatalf("write fake_marimo.py: %v", err)
	}

	wrapper := filepath.Join(binDir, "python")
	wrapperScript := fmt.Sprintf("#!/bin/sh\nexec %q %q \"$@\"\n", python3Path, shimPy)
	if err := os.WriteFile(wrapper, []byte(wrapperScript), 0o700); err != nil {
		t.Fatalf("write fake python wrapper: %v", err)
	}

	cfg = config.Config{
		Host:                 "127.0.0.1",
		Port:                 3000,
		DataDir:              dataDir,
		NotebooksDir:         notebooksDir,
		WorkerDir:            workerDir,
		MarimoEnabled:        true,
		MarimoStartupTimeout: 10 * time.Second,
	}
	release = func() {
		if gatePath == "" {
			return
		}
		if err := os.WriteFile(gatePath, []byte("go"), 0o600); err != nil {
			t.Errorf("write gate file: %v", err)
		}
	}
	return cfg, counterPath, startedPath, release
}

func waitForFile(t *testing.T, path string, timeout time.Duration) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if _, err := os.Stat(path); err == nil {
			return
		}
		time.Sleep(15 * time.Millisecond)
	}
	t.Fatalf("timed out after %s waiting for %s", timeout, path)
}

func waitForStatus(t *testing.T, sup *Supervisor, want string, timeout time.Duration) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if sup.Status() == want {
			return
		}
		time.Sleep(15 * time.Millisecond)
	}
	t.Fatalf("timed out after %s waiting for status %q (got %q)", timeout, want, sup.Status())
}

func readInvocationCount(t *testing.T, counterPath string) int {
	t.Helper()
	raw, err := os.ReadFile(counterPath)
	if err != nil {
		t.Fatalf("read counter file %s: %v", counterPath, err)
	}
	lines := strings.Fields(string(raw))
	return len(lines)
}

func TestSupervisorWarmupCoalescesWithEnsureStarted(t *testing.T) {
	cfg, counterPath, startedPath, release := setupFakeMarimo(t, true)
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	sup := NewSupervisor(cfg, logger)
	t.Cleanup(func() { sup.Stop() })

	if got := sup.Status(); got != "idle" {
		t.Fatalf("initial status = %q, want %q", got, "idle")
	}

	warmupStart := time.Now()
	sup.Warmup(context.Background())
	if elapsed := time.Since(warmupStart); elapsed > 500*time.Millisecond {
		t.Fatalf("Warmup blocked for %s, expected async return", elapsed)
	}

	waitForFile(t, startedPath, 5*time.Second)
	waitForStatus(t, sup, "starting", 5*time.Second)

	ensureErrCh := make(chan error, 1)
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		ensureErrCh <- sup.EnsureStarted(ctx)
	}()

	select {
	case err := <-ensureErrCh:
		t.Fatalf("EnsureStarted returned before startup gate opened: %v", err)
	case <-time.After(75 * time.Millisecond):
	}

	release()

	select {
	case err := <-ensureErrCh:
		if err != nil {
			t.Fatalf("EnsureStarted failed: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatalf("timed out waiting for coalesced EnsureStarted to complete")
	}

	if got := sup.Status(); got != "running" {
		t.Fatalf("status after warmup = %q, want %q", got, "running")
	}
	if count := readInvocationCount(t, counterPath); count != 1 {
		t.Fatalf("fake marimo invocations = %d, want 1", count)
	}

	fastCtx, fastCancel := context.WithTimeout(context.Background(), 250*time.Millisecond)
	defer fastCancel()
	fastStart := time.Now()
	if err := sup.EnsureStarted(fastCtx); err != nil {
		t.Fatalf("EnsureStarted when warm failed: %v", err)
	}
	if elapsed := time.Since(fastStart); elapsed > 200*time.Millisecond {
		t.Fatalf("EnsureStarted when warm took %s, expected immediate return", elapsed)
	}
	if count := readInvocationCount(t, counterPath); count != 1 {
		t.Fatalf("fake marimo invocations after warm EnsureStarted = %d, want 1", count)
	}
}

func TestSupervisorEnsureStartedRespectsCallerContextWhileStartupContinues(t *testing.T) {
	cfg, counterPath, startedPath, release := setupFakeMarimo(t, true)
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	sup := NewSupervisor(cfg, logger)
	t.Cleanup(func() { sup.Stop() })

	sup.Warmup(context.Background())
	waitForFile(t, startedPath, 5*time.Second)
	waitForStatus(t, sup, "starting", 5*time.Second)

	canceledCtx, cancelNow := context.WithCancel(context.Background())
	cancelNow()
	start := time.Now()
	err := sup.EnsureStarted(canceledCtx)
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("EnsureStarted(canceledCtx) err = %v, want %v", err, context.Canceled)
	}
	if elapsed := time.Since(start); elapsed > 500*time.Millisecond {
		t.Fatalf("EnsureStarted(canceledCtx) took %s, expected prompt return", elapsed)
	}

	deadlineCtx, cancelDeadline := context.WithTimeout(context.Background(), 80*time.Millisecond)
	defer cancelDeadline()
	start = time.Now()
	err = sup.EnsureStarted(deadlineCtx)
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("EnsureStarted(deadlineCtx) err = %v, want %v", err, context.DeadlineExceeded)
	}
	if elapsed := time.Since(start); elapsed > 500*time.Millisecond {
		t.Fatalf("EnsureStarted(deadlineCtx) took %s, expected prompt return", elapsed)
	}

	if got := sup.Status(); got != "starting" {
		t.Fatalf("status after caller cancellation = %q, want %q", got, "starting")
	}

	release()

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := sup.EnsureStarted(ctx); err != nil {
		t.Fatalf("EnsureStarted after release failed: %v", err)
	}
	if got := sup.Status(); got != "running" {
		t.Fatalf("status after release = %q, want %q", got, "running")
	}
	if count := readInvocationCount(t, counterPath); count != 1 {
		t.Fatalf("fake marimo invocations = %d, want 1", count)
	}
}

func TestSupervisorStopCancelsInFlightWarmup(t *testing.T) {
	cfg, _, startedPath, _ := setupFakeMarimo(t, true)
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	sup := NewSupervisor(cfg, logger)

	sup.Warmup(context.Background())
	waitForFile(t, startedPath, 5*time.Second)
	waitForStatus(t, sup, "starting", 5*time.Second)

	stopped := make(chan struct{})
	go func() {
		sup.Stop()
		close(stopped)
	}()

	select {
	case <-stopped:
	case <-time.After(3 * time.Second):
		t.Fatalf("Stop hung while cancelling in-flight Warmup")
	}

	if got := sup.Status(); got != "stopped" {
		t.Fatalf("status after Stop = %q, want %q", got, "stopped")
	}
}

func TestProxyHandlerTransportConfigAndGzipPassthrough(t *testing.T) {
	var gzBuf bytes.Buffer
	gzw := gzip.NewWriter(&gzBuf)
	if _, err := gzw.Write([]byte("compressed marimo payload")); err != nil {
		t.Fatalf("gzip write: %v", err)
	}
	if err := gzw.Close(); err != nil {
		t.Fatalf("gzip close: %v", err)
	}
	wantBody := gzBuf.Bytes()

	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/plain")
		w.Header().Set("Content-Encoding", "gzip")
		w.Header().Set("Content-Length", strconv.Itoa(len(wantBody)))
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write(wantBody)
	}))
	defer backend.Close()

	target, err := url.Parse(backend.URL)
	if err != nil {
		t.Fatalf("parse backend URL: %v", err)
	}

	discardLogger := slog.New(slog.NewTextHandler(io.Discard, nil))
	handler := NewProxyHandler(target, "secret-tok", false, discardLogger)

	rp, ok := handler.(*httputil.ReverseProxy)
	if !ok {
		t.Fatalf("NewProxyHandler returned %T, want *httputil.ReverseProxy", handler)
	}
	tr, ok := rp.Transport.(*http.Transport)
	if !ok || tr == nil {
		t.Fatalf("ReverseProxy.Transport is %T, want non-nil *http.Transport", rp.Transport)
	}
	if tr.MaxIdleConnsPerHost < 64 {
		t.Errorf("Transport.MaxIdleConnsPerHost = %d, want >= 64", tr.MaxIdleConnsPerHost)
	}
	if !tr.DisableCompression {
		t.Errorf("Transport.DisableCompression = %v, want true", tr.DisableCompression)
	}

	req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:3000/notebooks/asset.js", nil)
	req.Host = "127.0.0.1:3000"
	req.Header.Set("Accept-Encoding", "gzip")
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)

	resp := rec.Result()
	defer resp.Body.Close()

	gotBody, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("read response body: %v", err)
	}
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d, want %d", resp.StatusCode, http.StatusOK)
	}
	if got := resp.Header.Get("Content-Encoding"); got != "gzip" {
		t.Errorf("Content-Encoding = %q, want %q", got, "gzip")
	}
	if !bytes.Equal(gotBody, wantBody) {
		t.Errorf("response body bytes = %x, want verbatim gzip %x", gotBody, wantBody)
	}
}
