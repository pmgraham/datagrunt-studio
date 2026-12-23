package worker

import (
	"context"
	"fmt"
	"io"
	"log/slog"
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

// Supervisor owns the lifecycle of the managed Python worker child process
// (or connects to an externally provided STUDIO_WORKER_URL).
type Supervisor struct {
	cfg      config.Config
	logger   *slog.Logger
	mu       sync.Mutex
	cmd      *exec.Cmd
	stdin    io.WriteCloser
	portFile string
	client   *HTTPClient
	exited   chan struct{}
}

// NewSupervisor constructs a worker supervisor for cfg.
func NewSupervisor(cfg config.Config, logger *slog.Logger) *Supervisor {
	return &Supervisor{
		cfg:    cfg,
		logger: logger,
	}
}

// Start either attaches to STUDIO_WORKER_URL or launches a managed Python worker
// on an ephemeral loopback port with a fresh random auth token.
func (s *Supervisor) Start(ctx context.Context) (*HTTPClient, error) {
	if s.cfg.WorkerURL != "" {
		client := NewHTTPClient(s.cfg.WorkerURL, s.cfg.WorkerToken)
		if err := s.waitHealthy(ctx, client); err != nil {
			return nil, fmt.Errorf("external worker at %s failed health check: %w", s.cfg.WorkerURL, err)
		}
		s.mu.Lock()
		s.client = client
		s.mu.Unlock()
		return client, nil
	}

	token := s.cfg.WorkerToken
	if token == "" {
		var err error
		token, err = security.RandomToken(32)
		if err != nil {
			return nil, fmt.Errorf("generate worker token: %w", err)
		}
	}

	portFile := filepath.Join(s.cfg.DataDir, fmt.Sprintf("worker-%d.port", os.Getpid()))
	_ = os.Remove(portFile)

	bin, args, err := s.resolveCommand(portFile)
	if err != nil {
		return nil, err
	}

	cmd := exec.Command(bin, args...)
	cmd.Dir = s.cfg.WorkerDir
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	stdinPipe, err := cmd.StdinPipe()
	if err != nil {
		return nil, fmt.Errorf("create worker stdin pipe: %w", err)
	}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.Env = BuildWorkerEnv(os.Environ(), s.cfg, token)

	if err := cmd.Start(); err != nil {
		return nil, fmt.Errorf("start python worker (%s): %w", bin, err)
	}

	exited := make(chan struct{})
	go func() {
		defer close(exited)
		if waitErr := cmd.Wait(); waitErr != nil {
			s.logger.Debug("python worker exited", "err", waitErr)
		}
	}()

	s.mu.Lock()
	s.cmd = cmd
	s.stdin = stdinPipe
	s.portFile = portFile
	s.exited = exited
	s.mu.Unlock()

	startCtx, cancel := context.WithTimeout(ctx, s.cfg.StartupTimeout)
	defer cancel()

	port, err := s.waitForPortFile(startCtx, portFile, exited)
	if err != nil {
		s.Stop()
		return nil, fmt.Errorf("worker startup failed: %w", err)
	}

	baseURL := fmt.Sprintf("http://127.0.0.1:%d", port)
	client := NewHTTPClient(baseURL, token)
	if err := s.waitHealthy(startCtx, client); err != nil {
		s.Stop()
		return nil, fmt.Errorf("worker health check failed: %w", err)
	}

	s.mu.Lock()
	s.client = client
	s.mu.Unlock()
	s.logger.Info("managed python worker ready", "url", baseURL)
	return client, nil
}

// BuildWorkerEnv filters hostEnv through a strict allowlist so host secrets
// (such as GEMINI_API_KEY, ANTHROPIC_API_KEY, OPENAI_API_KEY, or cloud tokens)
// are never inherited by the Python worker or its native PDF/OCR subprocesses.
func BuildWorkerEnv(hostEnv []string, cfg config.Config, token string) []string {
	env := make([]string, 0, 24)
	seen := make(map[string]struct{}, 24)
	for _, entry := range hostEnv {
		key, _, ok := strings.Cut(entry, "=")
		if !ok || !isAllowedWorkerEnvKey(key) {
			continue
		}
		if _, dup := seen[key]; dup {
			continue
		}
		seen[key] = struct{}{}
		env = append(env, entry)
	}
	env = append(env,
		"STUDIO_DATA_DIR="+cfg.DataDir,
		"STUDIO_SEED_DIR="+cfg.SeedDir,
		"STUDIO_WORKER_TOKEN="+token,
		fmt.Sprintf("STUDIO_MAX_UPLOAD_MB=%d", max(1, cfg.MaxUploadBytes/(1024*1024))),
	)
	if cfg.NotebooksDir != "" {
		env = append(env, "STUDIO_NOTEBOOKS_DIR="+cfg.NotebooksDir)
	}
	return env
}

func isAllowedWorkerEnvKey(key string) bool {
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

// resolveCommand chooses the local venv Python directly when present (fastest startup)
// or falls back to `uv run`. Both binaries are strictly allow-listed.
func (s *Supervisor) resolveCommand(portFile string) (string, []string, error) {
	venvPython := filepath.Join(s.cfg.WorkerDir, ".venv", "bin", "python")
	if info, err := os.Stat(venvPython); err == nil && !info.IsDir() {
		return venvPython, []string{
			"-m", "studio_worker",
			"--host", "127.0.0.1",
			"--port", "0",
			"--port-file", portFile,
			"--watch-stdin",
		}, nil
	}
	uvBin, err := exec.LookPath("uv")
	if err != nil {
		return "", nil, fmt.Errorf("neither worker/.venv/bin/python nor uv found in PATH: %w", err)
	}
	return uvBin, []string{
		"run", "python", "-m", "studio_worker",
		"--host", "127.0.0.1",
		"--port", "0",
		"--port-file", portFile,
		"--watch-stdin",
	}, nil
}

func (s *Supervisor) waitForPortFile(ctx context.Context, path string, exited <-chan struct{}) (int, error) {
	ticker := time.NewTicker(50 * time.Millisecond)
	defer ticker.Stop()

	for {
		if raw, err := os.ReadFile(path); err == nil {
			if port, convErr := strconv.Atoi(strings.TrimSpace(string(raw))); convErr == nil && port > 0 && port <= 65535 {
				return port, nil
			}
		}
		select {
		case <-exited:
			return 0, fmt.Errorf("python worker process exited prematurely")
		case <-ctx.Done():
			return 0, ctx.Err()
		case <-ticker.C:
		}
	}
}

func (s *Supervisor) waitHealthy(ctx context.Context, client *HTTPClient) error {
	ticker := time.NewTicker(75 * time.Millisecond)
	defer ticker.Stop()

	for {
		probeCtx, cancel := context.WithTimeout(ctx, 2*time.Second)
		info, err := client.Health(probeCtx)
		cancel()
		if err == nil && info.Status == "ok" {
			return nil
		}
		select {
		case <-ctx.Done():
			if err != nil {
				return err
			}
			return ctx.Err()
		case <-ticker.C:
		}
	}
}

// Stop terminates the managed worker process group cleanly.
func (s *Supervisor) Stop() {
	s.mu.Lock()
	cmd := s.cmd
	stdin := s.stdin
	portFile := s.portFile
	exited := s.exited
	s.cmd = nil
	s.stdin = nil
	s.portFile = ""
	s.mu.Unlock()

	if stdin != nil {
		_ = stdin.Close()
	}
	if portFile != "" {
		_ = os.Remove(portFile)
	}
	if cmd == nil || cmd.Process == nil {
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
