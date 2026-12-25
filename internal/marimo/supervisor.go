package marimo

import (
	"context"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/pmgraham/datagrunt-studio/internal/config"
	"github.com/pmgraham/datagrunt-studio/internal/security"
)

// BaseURL is the mounted URL prefix for the managed marimo notebook server.
const BaseURL = "/notebooks"

const (
	statusIdle     = "idle"
	statusStarting = "starting"
	statusRunning  = "running"
	statusStopped  = "stopped"
)

// Manager defines the lifecycle and HTTP/WebSocket proxy contract for the marimo sidecar.
type Manager interface {
	EnsureStarted(ctx context.Context) error
	Restart(ctx context.Context) error
	Stop()
	Status() string
	Handler() http.Handler
}

var _ Manager = (*Supervisor)(nil)

// Supervisor owns the lifecycle of the managed marimo notebook sidecar process
// and exposes an authenticating reverse proxy handler mounted at BaseURL.
type Supervisor struct {
	cfg     config.Config
	logger  *slog.Logger
	startMu sync.Mutex

	mu          sync.RWMutex
	cmd         *exec.Cmd
	stdin       io.WriteCloser
	portFile    string
	exited      chan struct{}
	startDone   chan struct{}
	startCancel context.CancelFunc
	startErr    error
	proxy       *httputil.ReverseProxy
	targetURL   *url.URL
	token       string
	status      string
}

// NewSupervisor constructs a marimo supervisor for cfg.
func NewSupervisor(cfg config.Config, logger *slog.Logger) *Supervisor {
	if cfg.MarimoStartupTimeout <= 0 {
		cfg.MarimoStartupTimeout = 30 * time.Second
	}
	if logger == nil {
		logger = slog.Default()
	}
	return &Supervisor{
		cfg:    cfg,
		logger: logger,
		status: statusIdle,
	}
}

// Status returns the current lifecycle status ("idle", "starting", "running", or "stopped")
// without blocking on startup or shutdown transitions.
func (s *Supervisor) Status() string {
	s.mu.RLock()
	status := s.status
	exited := s.exited
	s.mu.RUnlock()

	if status == statusRunning && isClosed(exited) {
		return statusStopped
	}
	return status
}

// Warmup starts the marimo sidecar asynchronously in the background if it is
// not already running or starting.
func (s *Supervisor) Warmup(ctx context.Context) {
	if ctx != nil && ctx.Err() != nil {
		return
	}

	s.mu.Lock()
	defer s.mu.Unlock()

	if s.isRunningUnderLock() || s.startDone != nil {
		return
	}

	warmTimeout := max(s.cfg.MarimoStartupTimeout, 60*time.Second)
	s.launchStartLocked(ctx, warmTimeout, true)
}

// EnsureStarted lazily starts the marimo sidecar if it is not already running.
// Concurrent callers coalesce onto a single startup attempt.
func (s *Supervisor) EnsureStarted(ctx context.Context) error {
	s.mu.RLock()
	running := s.isRunningUnderLock()
	s.mu.RUnlock()
	if running {
		return nil
	}
	if err := ctx.Err(); err != nil {
		return err
	}

	s.mu.Lock()
	if s.isRunningUnderLock() {
		s.mu.Unlock()
		return nil
	}
	done := s.startDone
	if done == nil {
		done = s.launchStartLocked(context.Background(), s.cfg.MarimoStartupTimeout, false)
	}
	s.mu.Unlock()

	select {
	case <-done:
		s.mu.RLock()
		running = s.isRunningUnderLock()
		err := s.startErr
		s.mu.RUnlock()
		if running {
			return nil
		}
		return err
	case <-ctx.Done():
		return ctx.Err()
	}
}

// Restart stops any running marimo sidecar and starts a fresh instance.
func (s *Supervisor) Restart(ctx context.Context) error {
	s.Stop()
	return s.EnsureStarted(ctx)
}

// Stop terminates the managed marimo sidecar process group cleanly.
func (s *Supervisor) Stop() {
	s.mu.Lock()
	cancel := s.startCancel
	done := s.startDone
	s.mu.Unlock()

	if cancel != nil {
		cancel()
	}
	if done != nil {
		<-done
	}

	s.startMu.Lock()
	defer s.startMu.Unlock()

	s.stopLocked()
}

func (s *Supervisor) isRunningUnderLock() bool {
	return s.status == statusRunning && s.exited != nil && !isClosed(s.exited)
}

// launchStartLocked starts a single-flight startup goroutine. Caller must hold s.mu.
func (s *Supervisor) launchStartLocked(parentCtx context.Context, timeout time.Duration, warnOnFail bool) chan struct{} {
	if parentCtx == nil {
		parentCtx = context.Background()
	}
	runCtx, cancel := context.WithTimeout(parentCtx, timeout)
	done := make(chan struct{})
	s.startDone = done
	s.startCancel = cancel
	s.startErr = nil
	s.status = statusStarting

	go func() {
		defer close(done)
		defer cancel()

		s.startMu.Lock()
		err := s.startLocked(runCtx)
		s.startMu.Unlock()

		if err != nil && warnOnFail && runCtx.Err() == nil {
			s.logger.Warn("background marimo pre-warm failed", "err", err)
		}

		s.mu.Lock()
		s.startErr = err
		if s.startDone == done {
			s.startDone = nil
			s.startCancel = nil
		}
		s.mu.Unlock()
	}()

	return done
}

func (s *Supervisor) startLocked(ctx context.Context) error {
	s.stopLocked()
	if err := ctx.Err(); err != nil {
		s.setStopped()
		return err
	}

	s.mu.Lock()
	s.status = statusStarting
	s.mu.Unlock()

	token, err := security.RandomToken(32)
	if err != nil {
		s.setStopped()
		return fmt.Errorf("generate marimo token: %w", err)
	}

	portFile := filepath.Join(s.cfg.DataDir, fmt.Sprintf("marimo-%d.port", os.Getpid()))
	_ = os.Remove(portFile)

	origins := AllowedOrigins(s.cfg)
	bin, args, err := s.resolveCommand(portFile, origins)
	if err != nil {
		s.setStopped()
		return err
	}

	cmd := exec.Command(bin, args...)
	cmd.Dir = s.cfg.WorkerDir
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	stdinPipe, err := cmd.StdinPipe()
	if err != nil {
		s.setStopped()
		return fmt.Errorf("create marimo stdin pipe: %w", err)
	}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.Env = BuildMarimoEnv(os.Environ(), s.cfg, token)

	if err := cmd.Start(); err != nil {
		_ = stdinPipe.Close()
		s.setStopped()
		return fmt.Errorf("start marimo sidecar (%s): %w", bin, err)
	}

	exited := make(chan struct{})
	go func() {
		defer close(exited)
		if waitErr := cmd.Wait(); waitErr != nil {
			s.logger.Debug("marimo sidecar exited", "err", waitErr)
		}
		s.mu.Lock()
		if s.exited == exited && s.status == statusRunning {
			s.status = statusStopped
		}
		s.mu.Unlock()
	}()

	s.mu.Lock()
	s.cmd = cmd
	s.stdin = stdinPipe
	s.portFile = portFile
	s.exited = exited
	s.mu.Unlock()

	startCtx := ctx
	if _, hasDeadline := ctx.Deadline(); !hasDeadline {
		var cancel context.CancelFunc
		startCtx, cancel = context.WithTimeout(ctx, s.cfg.MarimoStartupTimeout)
		defer cancel()
	}

	port, err := s.waitForPortFile(startCtx, portFile, exited)
	if err != nil {
		s.stopLocked()
		return fmt.Errorf("marimo startup failed: %w", err)
	}

	targetURL, err := url.Parse(fmt.Sprintf("http://127.0.0.1:%d", port))
	if err != nil {
		s.stopLocked()
		return fmt.Errorf("parse marimo target URL: %w", err)
	}

	if err := s.waitHealthy(startCtx, targetURL, token, exited); err != nil {
		s.stopLocked()
		return fmt.Errorf("marimo health check failed: %w", err)
	}

	proxy := newReverseProxy(targetURL, token, s.cfg.TrustHTTPSProxy, s.logger)

	s.mu.Lock()
	s.proxy = proxy
	s.targetURL = targetURL
	s.token = token
	s.status = statusRunning
	s.mu.Unlock()

	s.logger.Info("managed marimo sidecar ready", "url", targetURL.String())
	return nil
}

func (s *Supervisor) setStopped() {
	s.mu.Lock()
	s.status = statusStopped
	s.mu.Unlock()
}

func (s *Supervisor) stopLocked() {
	s.mu.Lock()
	cmd := s.cmd
	stdin := s.stdin
	portFile := s.portFile
	exited := s.exited
	s.cmd = nil
	s.stdin = nil
	s.portFile = ""
	s.exited = nil
	s.proxy = nil
	s.targetURL = nil
	s.token = ""
	s.status = statusStopped
	s.mu.Unlock()

	if stdin != nil {
		_ = stdin.Close()
	}
	if portFile != "" {
		_ = os.Remove(portFile)
	}
	if cmd == nil || cmd.Process == nil || isClosed(exited) {
		return
	}

	pgid := -cmd.Process.Pid
	_ = syscall.Kill(pgid, syscall.SIGTERM)

	select {
	case <-exited:
	case <-time.After(5 * time.Second):
		_ = syscall.Kill(pgid, syscall.SIGKILL)
		<-exited
	}
}

// BuildMarimoEnv filters hostEnv through the same strict allowlist as worker.BuildWorkerEnv
// so host secrets (such as API keys, cloud tokens, or Studio worker/secret credentials)
// are never inherited by the marimo sidecar or user notebook kernels.
func BuildMarimoEnv(hostEnv []string, cfg config.Config, token string) []string {
	env := make([]string, 0, 24)
	seen := make(map[string]struct{}, 24)
	for _, entry := range hostEnv {
		key, _, ok := strings.Cut(entry, "=")
		if !ok || !isAllowedMarimoEnvKey(key) {
			continue
		}
		if _, dup := seen[key]; dup {
			continue
		}
		seen[key] = struct{}{}
		env = append(env, entry)
	}
	env = append(env, "STUDIO_DATA_DIR="+cfg.DataDir)
	if cfg.NotebooksDir != "" {
		env = append(env, "STUDIO_NOTEBOOKS_DIR="+cfg.NotebooksDir)
	}
	env = append(env,
		"STUDIO_MARIMO_TOKEN="+token,
		"MARIMO_SERVER_SKIP_UPDATE_CHECK=1",
	)
	return env
}

func isAllowedMarimoEnvKey(key string) bool {
	switch key {
	case "PATH", "HOME", "USER", "LANG", "TMPDIR",
		"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
		"http_proxy", "https_proxy", "no_proxy",
		"VIRTUAL_ENV", "SSL_CERT_FILE", "SSL_CERT_DIR":
		return true
	}
	return strings.HasPrefix(key, "LC_") ||
		strings.HasPrefix(key, "XDG_") ||
		strings.HasPrefix(key, "UV_")
}

// AllowedOrigins returns the explicit HTTP/WebSocket origins allowed to access the marimo sidecar.
func AllowedOrigins(cfg config.Config) []string {
	if cfg.Port <= 0 && len(cfg.AllowedOrigins) == 0 {
		return nil
	}
	var origins []string
	seen := make(map[string]struct{}, 4+len(cfg.AllowedOrigins))
	if cfg.Port > 0 {
		port := strconv.Itoa(cfg.Port)
		origins = appendUniqueOrigin(origins, seen, "http://"+net.JoinHostPort("127.0.0.1", port))
		origins = appendUniqueOrigin(origins, seen, "http://"+net.JoinHostPort("localhost", port))
		origins = appendUniqueOrigin(origins, seen, "http://"+net.JoinHostPort("::1", port))

		host := strings.TrimSpace(cfg.Host)
		if cfg.AllowNonLoopback && host != "" && host != "0.0.0.0" && host != "::" {
			candidate := "http://" + net.JoinHostPort(strings.Trim(host, "[]"), port)
			origins = appendUniqueOrigin(origins, seen, candidate)
		}
	}
	for _, origin := range cfg.AllowedOrigins {
		origins = appendUniqueOrigin(origins, seen, origin)
	}
	return origins
}

func appendUniqueOrigin(origins []string, seen map[string]struct{}, origin string) []string {
	trimmed := strings.TrimSpace(origin)
	if trimmed == "" {
		return origins
	}
	key := strings.ToLower(trimmed)
	if _, exists := seen[key]; exists {
		return origins
	}
	seen[key] = struct{}{}
	return append(origins, trimmed)
}

func (s *Supervisor) resolveCommand(portFile string, origins []string) (string, []string, error) {
	baseArgs := []string{
		"-m", "studio_worker.marimo_launcher",
		"--host", "127.0.0.1",
		"--port", "0",
		"--port-file", portFile,
		"--notebooks-dir", s.cfg.NotebooksDir,
		"--base-url", BaseURL,
		"--watch-stdin",
	}
	for _, origin := range origins {
		baseArgs = append(baseArgs, "--allow-origin", origin)
	}

	venvPython := filepath.Join(s.cfg.WorkerDir, ".venv", "bin", "python")
	if info, err := os.Stat(venvPython); err == nil && !info.IsDir() {
		return venvPython, baseArgs, nil
	}
	uvBin, err := exec.LookPath("uv")
	if err != nil {
		return "", nil, fmt.Errorf("neither worker/.venv/bin/python nor uv found in PATH: %w", err)
	}
	return uvBin, append([]string{"run", "python"}, baseArgs...), nil
}

func (s *Supervisor) waitForPortFile(ctx context.Context, path string, exited <-chan struct{}) (int, error) {
	ticker := time.NewTicker(20 * time.Millisecond)
	defer ticker.Stop()

	for {
		if raw, err := os.ReadFile(path); err == nil {
			if port, convErr := strconv.Atoi(strings.TrimSpace(string(raw))); convErr == nil && port > 0 && port <= 65535 {
				return port, nil
			}
		}
		select {
		case <-exited:
			return 0, fmt.Errorf("marimo sidecar process exited prematurely")
		case <-ctx.Done():
			return 0, ctx.Err()
		case <-ticker.C:
		}
	}
}

func (s *Supervisor) waitHealthy(ctx context.Context, target *url.URL, token string, exited <-chan struct{}) error {
	ticker := time.NewTicker(25 * time.Millisecond)
	defer ticker.Stop()

	client := &http.Client{
		Timeout: 2 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	healthURL := target.String() + BaseURL + "/health"
	authHeader := basicAuthHeader(token)

	var lastErr error
	for {
		probeCtx, cancel := context.WithTimeout(ctx, 2*time.Second)
		req, reqErr := http.NewRequestWithContext(probeCtx, http.MethodGet, healthURL, nil)
		if reqErr == nil {
			req.Header.Set("Authorization", authHeader)
			resp, err := client.Do(req)
			if err == nil {
				_, _ = io.Copy(io.Discard, resp.Body)
				_ = resp.Body.Close()
				if resp.StatusCode == http.StatusOK {
					cancel()
					return nil
				}
				lastErr = fmt.Errorf("unexpected health status %d", resp.StatusCode)
			} else {
				lastErr = err
			}
		} else {
			lastErr = reqErr
		}
		cancel()

		select {
		case <-exited:
			return fmt.Errorf("marimo sidecar process exited before becoming healthy")
		case <-ctx.Done():
			if lastErr != nil {
				return fmt.Errorf("%w (last probe: %v)", ctx.Err(), lastErr)
			}
			return ctx.Err()
		case <-ticker.C:
		}
	}
}

func isClosed(ch <-chan struct{}) bool {
	if ch == nil {
		return true
	}
	select {
	case <-ch:
		return true
	default:
		return false
	}
}
