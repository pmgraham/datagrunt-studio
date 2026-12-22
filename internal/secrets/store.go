package secrets

import (
	"bufio"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/pmgraham/datagrunt-studio/internal/config"
)

const (
	DefaultOllamaURL = "http://127.0.0.1:11434/v1"
	maxValueLen      = 512
)

// ProviderSpec defines metadata for one supported AI rationalization provider.
type ProviderSpec struct {
	ID       string
	Label    string
	EnvVar   string
	IsSecret bool
}

// SupportedProviders lists all supported providers in deterministic UI order.
var SupportedProviders = []ProviderSpec{
	{ID: "gemini", Label: "Google Gemini", EnvVar: "GEMINI_API_KEY", IsSecret: true},
	{ID: "anthropic", Label: "Anthropic Claude", EnvVar: "ANTHROPIC_API_KEY", IsSecret: true},
	{ID: "openai", Label: "OpenAI", EnvVar: "OPENAI_API_KEY", IsSecret: true},
	{ID: "ollama", Label: "Local Ollama", EnvVar: "OLLAMA_HOST", IsSecret: false},
}

var specByID = func() map[string]ProviderSpec {
	m := make(map[string]ProviderSpec, len(SupportedProviders))
	for _, s := range SupportedProviders {
		m[s.ID] = s
	}
	return m
}()

var specByEnv = func() map[string]ProviderSpec {
	m := make(map[string]ProviderSpec, len(SupportedProviders))
	for _, s := range SupportedProviders {
		m[s.EnvVar] = s
	}
	return m
}()

// ProviderStatus is a write-only summary safe to expose to HTML templates and JSON.
// Full secret values are never included.
type ProviderStatus struct {
	ID         string `json:"id"`
	Label      string `json:"label"`
	EnvVar     string `json:"env_var"`
	IsSecret   bool   `json:"is_secret"`
	Configured bool   `json:"configured"`
	Source     string `json:"source"` // "env", "file", "default", "none"
	Hint       string `json:"hint"`   // Masked last-4 for secrets, URL for Ollama
	HasSaved   bool   `json:"has_saved"`
}

// TestResult reports the outcome of a live provider connectivity check.
type TestResult struct {
	Provider string
	OK       bool
	Message  string
}

// ModelOption represents one selectable model returned for a provider.
type ModelOption struct {
	ID    string `json:"id"`
	Label string `json:"label"`
}

type cachedModels struct {
	models  []ModelOption
	expires time.Time
}

// Store manages provider credentials in a private 0600 providers.json file outside Git.
type Store struct {
	mu            sync.RWMutex
	secretsDir    string
	filePath      string
	httpClient    *http.Client
	testEndpoints map[string]string // Optional override for unit tests only.
	modelCache    map[string]cachedModels
}

// NewStore creates a credential store rooted inside secretsDir (0700).
func NewStore(secretsDir string) *Store {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.DialContext = safeDialContext
	return &Store{
		secretsDir: secretsDir,
		filePath:   filepath.Join(secretsDir, "providers.json"),
		httpClient: &http.Client{
			Timeout:   8 * time.Second,
			Transport: transport,
			CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
		modelCache: make(map[string]cachedModels),
	}
}

// FilePath returns the absolute path to the private 0600 providers.json file.
func (s *Store) FilePath() string {
	return s.filePath
}

// DisplayPath returns a home-collapsed path safe for UI display.
func (s *Store) DisplayPath() string {
	return config.CollapseHome(s.filePath)
}

// LookupSpec returns metadata for a supported provider id.
func LookupSpec(provider string) (ProviderSpec, bool) {
	spec, ok := specByID[strings.ToLower(strings.TrimSpace(provider))]
	return spec, ok
}

// MaskSecret returns a safe write-only hint (last 4 runes only when length >= 12 runes).
func MaskSecret(val string) string {
	v := strings.TrimSpace(val)
	if v == "" {
		return ""
	}
	runes := []rune(v)
	if len(runes) < 12 {
		return "saved"
	}
	return "••••" + string(runes[len(runes)-4:])
}

// ValidateValue enforces strict control-character, length, and Ollama SSRF rules.
func ValidateValue(provider, raw string) (string, error) {
	spec, ok := LookupSpec(provider)
	if !ok {
		return "", fmt.Errorf("unsupported provider %q", provider)
	}
	val := strings.TrimSpace(raw)
	if val == "" {
		return "", fmt.Errorf("%s cannot be empty", spec.EnvVar)
	}
	if len(val) > maxValueLen {
		return "", fmt.Errorf("%s exceeds maximum length (%d)", spec.EnvVar, maxValueLen)
	}
	for i := 0; i < len(val); i++ {
		if val[i] < 0x20 || val[i] == 0x7f {
			return "", fmt.Errorf("%s contains invalid control characters", spec.EnvVar)
		}
	}
	if !spec.IsSecret {
		return NormalizeOllamaURL(val)
	}
	return val, nil
}

var (
	cgnatPrefix        = netip.MustParsePrefix("100.64.0.0/10")
	ipv4ThisNetPrefix  = netip.MustParsePrefix("0.0.0.0/8")
	ipv4ReservedPrefix = netip.MustParsePrefix("240.0.0.0/4")
)

// NormalizeOllamaURL validates and normalizes an Ollama endpoint URL.
// Plain HTTP is allowed strictly for loopback literals ("127.0.0.1", "localhost", "::1");
// remote hosts must use HTTPS and may not target private, link-local, loopback, or reserved IPs.
func NormalizeOllamaURL(raw string) (string, error) {
	val := strings.TrimSpace(raw)
	if val == "" {
		return DefaultOllamaURL, nil
	}
	if strings.ContainsAny(val, " \t\r\n") {
		return "", errors.New("invalid Ollama base URL")
	}
	for i := 0; i < len(val); i++ {
		if val[i] < 0x20 || val[i] == 0x7f {
			return "", errors.New("invalid Ollama base URL")
		}
	}
	if !strings.Contains(val, "://") {
		val = "http://" + val
	}
	parsed, err := url.Parse(val)
	if err != nil || parsed.Host == "" {
		return "", errors.New("invalid Ollama base URL")
	}
	if parsed.User != nil {
		return "", errors.New("Ollama URL must not include userinfo")
	}
	if parsed.RawQuery != "" || parsed.ForceQuery || strings.Contains(val, "?") {
		return "", errors.New("Ollama URL must not include a query string")
	}
	if parsed.Fragment != "" || strings.Contains(val, "#") {
		return "", errors.New("Ollama URL must not include a fragment")
	}
	if strings.Contains(parsed.Path, ";") {
		return "", errors.New("Ollama URL must not include path parameters")
	}
	scheme := strings.ToLower(parsed.Scheme)
	if scheme != "http" && scheme != "https" {
		return "", errors.New("Ollama URL must use http or https")
	}
	host := strings.ToLower(parsed.Hostname())
	if host == "" {
		return "", errors.New("invalid Ollama base URL")
	}
	if scheme == "http" && !isStrictLoopbackLiteral(host) {
		return "", errors.New("plain HTTP Ollama URL must target localhost, 127.0.0.1, or ::1; use HTTPS for remote hosts")
	}
	if scheme == "https" {
		if strings.Contains(host, "%") {
			return "", errors.New("Ollama HTTPS URL must not target a scoped IPv6 address")
		}
		if addr, parseErr := netip.ParseAddr(host); parseErr == nil && isBlockedRemoteAddr(addr) {
			return "", errors.New("remote HTTPS Ollama URL must not target private, link-local, loopback, or reserved IP addresses")
		}
	}
	clean := strings.TrimRight(val, "/")
	if !strings.HasSuffix(clean, "/v1") {
		clean += "/v1"
	}
	return clean, nil
}

func isStrictLoopbackLiteral(host string) bool {
	switch strings.ToLower(strings.TrimSpace(host)) {
	case "127.0.0.1", "localhost", "::1":
		return true
	default:
		return false
	}
}

func isBlockedRemoteAddr(addr netip.Addr) bool {
	addr = addr.Unmap()
	if !addr.IsValid() {
		return true
	}
	if !addr.IsGlobalUnicast() || addr.IsPrivate() {
		return true
	}
	if cgnatPrefix.Contains(addr) || ipv4ThisNetPrefix.Contains(addr) || ipv4ReservedPrefix.Contains(addr) {
		return true
	}
	return false
}

func safeDialContext(ctx context.Context, network, addr string) (net.Conn, error) {
	dialer := &net.Dialer{
		Timeout:   5 * time.Second,
		KeepAlive: 30 * time.Second,
	}
	return safeDialWithDeps(ctx, network, addr, net.DefaultResolver.LookupIPAddr, dialer.DialContext)
}

func safeDialWithDeps(
	ctx context.Context,
	network, addr string,
	lookup func(context.Context, string) ([]net.IPAddr, error),
	dial func(context.Context, string, string) (net.Conn, error),
) (net.Conn, error) {
	host, port, err := net.SplitHostPort(addr)
	if err != nil {
		return nil, errors.New("invalid target address")
	}
	if isStrictLoopbackLiteral(host) {
		return dial(ctx, network, addr)
	}
	if parsed, parseErr := netip.ParseAddr(host); parseErr == nil {
		if isBlockedRemoteAddr(parsed) {
			return nil, errors.New("refusing connection to non-public IP address")
		}
		return dial(ctx, network, net.JoinHostPort(parsed.String(), port))
	}
	ips, err := lookup(ctx, host)
	if err != nil || len(ips) == 0 {
		return nil, errors.New("failed to resolve remote host")
	}
	for _, ip := range ips {
		parsed, ok := netip.AddrFromSlice(ip.IP)
		if !ok || isBlockedRemoteAddr(parsed) {
			return nil, errors.New("refusing connection to non-public IP address")
		}
	}
	var lastErr error
	for _, ip := range ips {
		conn, dialErr := dial(ctx, network, net.JoinHostPort(ip.IP.String(), port))
		if dialErr == nil {
			return conn, nil
		}
		lastErr = dialErr
	}
	return nil, lastErr
}

func openPrivateFile(path string) (*os.File, error) {
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, os.ErrNotExist
		}
		if errors.Is(err, syscall.ELOOP) {
			return nil, errors.New("refusing to read symlinked credentials file")
		}
		return nil, errors.New("failed to open credentials file")
	}
	info, err := f.Stat()
	if err != nil {
		_ = f.Close()
		return nil, errors.New("failed to inspect credentials file")
	}
	if !info.Mode().IsRegular() {
		_ = f.Close()
		return nil, errors.New("credentials file is not a regular file")
	}
	if info.Mode().Perm()&0o077 != 0 {
		_ = f.Close()
		return nil, errors.New("credentials file has unsafe permissions (must be 0600)")
	}
	if st, ok := info.Sys().(*syscall.Stat_t); ok && int(st.Uid) != os.Geteuid() {
		_ = f.Close()
		return nil, errors.New("credentials file is not owned by the current user")
	}
	return f, nil
}

func parseLegacyEnv(r io.Reader) (map[string]string, error) {
	values := make(map[string]string)
	scanner := bufio.NewScanner(io.LimitReader(r, 64*1024))
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		k, v, ok := strings.Cut(line, "=")
		if !ok {
			continue
		}
		k = strings.TrimSpace(k)
		if _, allowed := specByEnv[k]; !allowed {
			continue
		}
		v = strings.TrimSpace(v)
		if len(v) >= 2 && ((v[0] == '"' && v[len(v)-1] == '"') || (v[0] == '\'' && v[len(v)-1] == '\'')) {
			v = v[1 : len(v)-1]
		}
		if v != "" {
			values[k] = v
		}
	}
	if err := scanner.Err(); err != nil {
		return nil, errors.New("failed to read legacy credentials file")
	}
	return values, nil
}

func (s *Store) readFileLocked() (map[string]string, bool, error) {
	values := make(map[string]string)
	f, err := openPrivateFile(s.filePath)
	if err == nil {
		defer f.Close()
		raw, readErr := io.ReadAll(io.LimitReader(f, 64*1024))
		if readErr != nil {
			return nil, false, errors.New("failed to read credentials file")
		}
		if len(strings.TrimSpace(string(raw))) == 0 {
			return values, false, nil
		}
		var parsed map[string]string
		if jsonErr := json.Unmarshal(raw, &parsed); jsonErr != nil {
			return nil, false, errors.New("credentials file is malformed")
		}
		for k, v := range parsed {
			if _, allowed := specByEnv[k]; !allowed {
				continue
			}
			if trimmed := strings.TrimSpace(v); trimmed != "" {
				values[k] = trimmed
			}
		}
		return values, false, nil
	}
	if !errors.Is(err, os.ErrNotExist) {
		return nil, false, err
	}

	// Fallback: read legacy providers.env in secretsDir if present and secure.
	legacyPath := filepath.Join(s.secretsDir, "providers.env")
	lf, lerr := openPrivateFile(legacyPath)
	if lerr != nil {
		if errors.Is(lerr, os.ErrNotExist) {
			return values, false, nil
		}
		return nil, false, lerr
	}
	defer lf.Close()
	legacyVals, perr := parseLegacyEnv(lf)
	if perr != nil {
		return nil, false, perr
	}
	return legacyVals, true, nil
}

func (s *Store) removeLegacyEnvLocked() {
	legacyPath := filepath.Join(s.secretsDir, "providers.env")
	if info, err := os.Lstat(legacyPath); err == nil && info.Mode().IsRegular() {
		_ = os.Remove(legacyPath)
	}
}

func (s *Store) readWithMigration() (map[string]string, error) {
	s.mu.RLock()
	vals, fromLegacy, err := s.readFileLocked()
	s.mu.RUnlock()
	if err != nil || !fromLegacy {
		return vals, err
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	vals, fromLegacy, err = s.readFileLocked()
	if err != nil {
		return nil, err
	}
	if fromLegacy {
		if writeErr := s.writeFileLocked(vals); writeErr == nil {
			s.removeLegacyEnvLocked()
		}
	}
	return vals, nil
}

func (s *Store) writeFileLocked(values map[string]string) error {
	if err := config.EnsurePrivateDir(s.secretsDir); err != nil {
		return errors.New("failed to prepare credentials directory")
	}
	if info, err := os.Lstat(s.filePath); err == nil {
		if info.Mode()&os.ModeSymlink != 0 {
			return errors.New("refusing to overwrite symlinked credentials file")
		}
		if !info.Mode().IsRegular() {
			return errors.New("credentials file is not a regular file")
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return errors.New("failed to inspect credentials file")
	}

	clean := make(map[string]string, len(SupportedProviders))
	for _, spec := range SupportedProviders {
		if v := strings.TrimSpace(values[spec.EnvVar]); v != "" {
			clean[spec.EnvVar] = v
		}
	}
	payload, err := json.MarshalIndent(clean, "", "  ")
	if err != nil {
		return errors.New("failed to encode credentials")
	}
	payload = append(payload, '\n')

	randBytes := make([]byte, 8)
	if _, err := rand.Read(randBytes); err != nil {
		return errors.New("failed to allocate temporary credentials file")
	}
	tmpPath := filepath.Join(s.secretsDir, ".providers.json.tmp."+hex.EncodeToString(randBytes))
	f, err := os.OpenFile(tmpPath, os.O_WRONLY|os.O_CREATE|os.O_EXCL|syscall.O_NOFOLLOW, 0o600)
	if err != nil {
		return errors.New("failed to create temporary credentials file")
	}
	if _, err := f.Write(payload); err != nil {
		_ = f.Close()
		_ = os.Remove(tmpPath)
		return errors.New("failed to write credentials file")
	}
	if err := f.Sync(); err != nil {
		_ = f.Close()
		_ = os.Remove(tmpPath)
		return errors.New("failed to sync credentials file")
	}
	if err := f.Close(); err != nil {
		_ = os.Remove(tmpPath)
		return errors.New("failed to finalize credentials file")
	}
	if err := os.Chmod(tmpPath, 0o600); err != nil {
		_ = os.Remove(tmpPath)
		return errors.New("failed to set credentials file permissions")
	}
	if err := os.Rename(tmpPath, s.filePath); err != nil {
		_ = os.Remove(tmpPath)
		return errors.New("failed to replace credentials file")
	}
	_ = os.Chmod(s.filePath, 0o600)
	return nil
}

// Set validates and persists one provider key or Ollama URL in providers.json (0600).
func (s *Store) Set(provider, rawValue string) error {
	spec, ok := LookupSpec(provider)
	if !ok {
		return fmt.Errorf("unsupported provider %q", provider)
	}
	cleanVal, err := ValidateValue(spec.ID, rawValue)
	if err != nil {
		return err
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	vals, fromLegacy, err := s.readFileLocked()
	if err != nil {
		return err
	}
	vals[spec.EnvVar] = cleanVal
	delete(s.modelCache, spec.ID)
	if err := s.writeFileLocked(vals); err != nil {
		return err
	}
	if fromLegacy {
		s.removeLegacyEnvLocked()
	}
	return nil
}

// Delete removes one provider entry from providers.json (does not mutate process env).
func (s *Store) Delete(provider string) error {
	spec, ok := LookupSpec(provider)
	if !ok {
		return fmt.Errorf("unsupported provider %q", provider)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	vals, fromLegacy, err := s.readFileLocked()
	if err != nil {
		return err
	}
	delete(vals, spec.EnvVar)
	delete(s.modelCache, spec.ID)
	if err := s.writeFileLocked(vals); err != nil {
		return err
	}
	if fromLegacy {
		s.removeLegacyEnvLocked()
	}
	return nil
}

// Resolve returns the active value for a provider (process env > providers.json).
// Callers must never log or expose the returned value.
func (s *Store) Resolve(provider string) (string, string) {
	spec, ok := LookupSpec(provider)
	if !ok {
		return "", "none"
	}
	if envVal := strings.TrimSpace(os.Getenv(spec.EnvVar)); envVal != "" {
		return envVal, "env"
	}
	vals, err := s.readWithMigration()
	if err == nil {
		if fileVal := strings.TrimSpace(vals[spec.EnvVar]); fileVal != "" {
			return fileVal, "file"
		}
	}
	if spec.ID == "ollama" {
		return DefaultOllamaURL, "default"
	}
	return "", "none"
}

// Statuses returns write-only status rows safe for UI display.
func (s *Store) Statuses() []ProviderStatus {
	fileVals, _ := s.readWithMigration()

	out := make([]ProviderStatus, 0, len(SupportedProviders))
	for _, spec := range SupportedProviders {
		envVal := strings.TrimSpace(os.Getenv(spec.EnvVar))
		fileVal := strings.TrimSpace(fileVals[spec.EnvVar])
		hasSaved := fileVal != ""

		st := ProviderStatus{
			ID:       spec.ID,
			Label:    spec.Label,
			EnvVar:   spec.EnvVar,
			IsSecret: spec.IsSecret,
			HasSaved: hasSaved,
			Source:   "none",
		}
		switch {
		case envVal != "":
			st.Configured = true
			st.Source = "env"
			if spec.IsSecret {
				st.Hint = MaskSecret(envVal)
			} else {
				st.Hint = envVal
			}
		case fileVal != "":
			st.Configured = true
			st.Source = "file"
			if spec.IsSecret {
				st.Hint = MaskSecret(fileVal)
			} else {
				st.Hint = fileVal
			}
		case spec.ID == "ollama":
			st.Configured = true
			st.Source = "default"
			st.Hint = DefaultOllamaURL
		}
		out = append(out, st)
	}
	return out
}

// ProviderMap returns a map[provider]configured matching the worker status shape.
func (s *Store) ProviderMap() map[string]bool {
	m := make(map[string]bool, len(SupportedProviders))
	for _, st := range s.Statuses() {
		m[st.ID] = st.Configured
	}
	return m
}

// ConfiguredSecretCount returns how many API-key providers (excluding default Ollama) have a key set.
func (s *Store) ConfiguredSecretCount() int {
	n := 0
	for _, st := range s.Statuses() {
		if st.IsSecret && st.Configured {
			n++
		}
	}
	return n
}

// TestProvider verifies active credentials against each provider's official lightweight endpoint.
// Credentials are sent strictly in HTTP headers, never in URLs or returned errors.
func (s *Store) TestProvider(ctx context.Context, provider string) TestResult {
	spec, ok := LookupSpec(provider)
	if !ok {
		return TestResult{Provider: provider, OK: false, Message: "Unsupported provider."}
	}
	val, source := s.Resolve(spec.ID)
	if source == "none" || val == "" {
		return TestResult{Provider: spec.ID, OK: false, Message: fmt.Sprintf("No %s configured yet.", spec.EnvVar)}
	}

	var targetURL string
	headers := make(map[string]string)

	switch spec.ID {
	case "gemini":
		targetURL = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1"
		headers["x-goog-api-key"] = val
	case "anthropic":
		targetURL = "https://api.anthropic.com/v1/models?limit=1"
		headers["x-api-key"] = val
		headers["anthropic-version"] = "2023-06-01"
	case "openai":
		targetURL = "https://api.openai.com/v1/models"
		headers["Authorization"] = "Bearer " + val
	case "ollama":
		cleanURL, err := NormalizeOllamaURL(val)
		if err != nil {
			return TestResult{Provider: spec.ID, OK: false, Message: err.Error()}
		}
		targetURL = cleanURL + "/models"
	}

	if s.testEndpoints != nil {
		if override, exists := s.testEndpoints[spec.ID]; exists {
			targetURL = override
		}
	}

	req, err := http.NewRequestWithContext(ctx, http.MethodGet, targetURL, nil)
	if err != nil {
		return TestResult{Provider: spec.ID, OK: false, Message: "Could not build verification request."}
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}

	resp, err := s.httpClient.Do(req)
	if err != nil {
		if spec.ID == "ollama" {
			return TestResult{Provider: spec.ID, OK: false, Message: "Could not reach local Ollama server."}
		}
		return TestResult{Provider: spec.ID, OK: false, Message: "Network error reaching provider API."}
	}
	defer resp.Body.Close()
	_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4096))

	switch {
	case resp.StatusCode >= 200 && resp.StatusCode < 300:
		return TestResult{Provider: spec.ID, OK: true, Message: fmt.Sprintf("Connected to %s (%s).", spec.Label, source)}
	case resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden:
		return TestResult{Provider: spec.ID, OK: false, Message: fmt.Sprintf("Authentication rejected (HTTP %d). Check your key.", resp.StatusCode)}
	case resp.StatusCode == http.StatusTooManyRequests:
		return TestResult{Provider: spec.ID, OK: true, Message: "Key accepted (rate limited: HTTP 429)."}
	default:
		return TestResult{Provider: spec.ID, OK: false, Message: fmt.Sprintf("Provider returned HTTP %d.", resp.StatusCode)}
	}
}

// FallbackModels returns current curated models for a provider when live discovery is unavailable.
func FallbackModels(provider string) []ModelOption {
	switch strings.ToLower(strings.TrimSpace(provider)) {
	case "gemini":
		return []ModelOption{
			{ID: "gemini-helium", Label: "Gemini Helium (gemini-helium)"},
			{ID: "gemini-4-hydrogen", Label: "Gemini 4 Hydrogen (gemini-4-hydrogen)"},
			{ID: "gemini-4-carbon", Label: "Gemini 4 Carbon (gemini-4-carbon)"},
			{ID: "gemini-4-neon", Label: "Gemini 4 Neon (gemini-4-neon)"},
			{ID: "gemini-4-argon", Label: "Gemini 4 Argon (gemini-4-argon)"},
			{ID: "gemini-3.8-flash", Label: "Gemini 3.8 Flash (gemini-3.8-flash)"},
		}
	case "anthropic":
		return []ModelOption{
			{ID: "claude-sonnet-5-5", Label: "Claude Sonnet 5.5 (claude-sonnet-5-5)"},
			{ID: "claude-opus-5-5", Label: "Claude Opus 5.5 (claude-opus-5-5)"},
			{ID: "claude-haiku-5-5", Label: "Claude Haiku 5.5 (claude-haiku-5-5)"},
			{ID: "claude-fable-5-2", Label: "Claude Fable 5.2 (claude-fable-5-2)"},
		}
	case "openai":
		return []ModelOption{
			{ID: "gpt-6.2-sol", Label: "GPT-6.2 Sol (gpt-6.2-sol)"},
			{ID: "gpt-6.2-astra", Label: "GPT-6.2 Astra (gpt-6.2-astra)"},
			{ID: "gpt-6.1-terra", Label: "GPT-6.1 Terra (gpt-6.1-terra)"},
			{ID: "gpt-6-luna", Label: "GPT-6 Luna (gpt-6-luna)"},
			{ID: "gpt-5.4", Label: "GPT-5.4 (gpt-5.4)"},
		}
	case "ollama":
		return []ModelOption{
			{ID: "gemma4", Label: "gemma4"},
			{ID: "llama3.2", Label: "llama3.2"},
			{ID: "qwen2.5", Label: "qwen2.5"},
		}
	default:
		return nil
	}
}

// ListModels queries the provider's official /models endpoint using resolved credentials,
// caching results for 2 minutes and falling back to curated current models if offline/unconfigured.
func (s *Store) ListModels(ctx context.Context, provider string) []ModelOption {
	spec, ok := LookupSpec(provider)
	if !ok {
		return nil
	}

	s.mu.RLock()
	if entry, found := s.modelCache[spec.ID]; found && time.Now().Before(entry.expires) && len(entry.models) > 0 {
		out := append([]ModelOption(nil), entry.models...)
		s.mu.RUnlock()
		return out
	}
	s.mu.RUnlock()

	val, source := s.Resolve(spec.ID)
	if source == "none" || val == "" {
		return FallbackModels(spec.ID)
	}

	var targetURL string
	headers := make(map[string]string)
	switch spec.ID {
	case "gemini":
		targetURL = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=100"
		headers["x-goog-api-key"] = val
	case "anthropic":
		targetURL = "https://api.anthropic.com/v1/models?limit=50"
		headers["x-api-key"] = val
		headers["anthropic-version"] = "2023-06-01"
	case "openai":
		targetURL = "https://api.openai.com/v1/models"
		headers["Authorization"] = "Bearer " + val
	case "ollama":
		cleanURL, err := NormalizeOllamaURL(val)
		if err != nil {
			return FallbackModels(spec.ID)
		}
		targetURL = cleanURL + "/models"
	}

	if s.testEndpoints != nil {
		if override, exists := s.testEndpoints[spec.ID]; exists {
			targetURL = override
		}
	}

	req, err := http.NewRequestWithContext(ctx, http.MethodGet, targetURL, nil)
	if err != nil {
		return FallbackModels(spec.ID)
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}

	resp, err := s.httpClient.Do(req)
	if err != nil {
		return FallbackModels(spec.ID)
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return FallbackModels(spec.ID)
	}

	body, err := io.ReadAll(io.LimitReader(resp.Body, 512*1024))
	if err != nil {
		return FallbackModels(spec.ID)
	}

	parsed := parseProviderModels(spec.ID, body)
	if len(parsed) == 0 {
		return FallbackModels(spec.ID)
	}

	s.mu.Lock()
	s.modelCache[spec.ID] = cachedModels{models: parsed, expires: time.Now().Add(2 * time.Minute)}
	s.mu.Unlock()
	return append([]ModelOption(nil), parsed...)
}

func parseProviderModels(provider string, body []byte) []ModelOption {
	switch provider {
	case "gemini":
		var payload struct {
			Models []struct {
				Name                       string   `json:"name"`
				DisplayName                string   `json:"displayName"`
				SupportedGenerationMethods []string `json:"supportedGenerationMethods"`
			} `json:"models"`
		}
		if err := json.Unmarshal(body, &payload); err != nil {
			return nil
		}
		skipTokens := []string{"-tts", "-image", "nano-banana", "lyria", "robotics", "computer-use", "antigravity", "deep-research", "transcribe", "omni", "gemini-2.5", "gemini-3.1", "gemini-3-"}
		out := make([]ModelOption, 0, 16)
		for _, m := range payload.Models {
			hasGen := false
			for _, meth := range m.SupportedGenerationMethods {
				if meth == "generateContent" {
					hasGen = true
					break
				}
			}
			if !hasGen {
				continue
			}
			id := strings.TrimPrefix(m.Name, "models/")
			low := strings.ToLower(id)
			if !strings.HasPrefix(low, "gemini-") && !strings.HasPrefix(low, "gemma-") {
				continue
			}
			skip := false
			for _, tok := range skipTokens {
				if strings.Contains(low, tok) {
					skip = true
					break
				}
			}
			if skip {
				continue
			}
			label := id
			if m.DisplayName != "" {
				label = fmt.Sprintf("%s (%s)", m.DisplayName, id)
			}
			out = append(out, ModelOption{ID: id, Label: label})
		}
		rank := map[string]int{
			"gemini-helium":     0,
			"gemini-4-hydrogen": 1,
			"gemini-4-carbon":   2,
			"gemini-4-neon":     3,
			"gemini-4-argon":    4,
			"gemini-3.8-flash":  5,
			"gemini-3.7-flash":  6,
			"gemini-3.6-flash":  7,
			"gemini-3.5-flash":  8,
		}
		sort.Slice(out, func(i, j int) bool {
			ri, oki := rank[out[i].ID]
			rj, okj := rank[out[j].ID]
			if oki && okj {
				return ri < rj
			}
			if oki != okj {
				return oki
			}
			return out[i].ID > out[j].ID
		})
		return out

	case "anthropic", "openai", "ollama":
		var payload struct {
			Data []struct {
				ID          string `json:"id"`
				DisplayName string `json:"display_name"`
			} `json:"data"`
		}
		if err := json.Unmarshal(body, &payload); err != nil {
			return nil
		}
		out := make([]ModelOption, 0, len(payload.Data))
		for _, m := range payload.Data {
			id := strings.TrimSpace(m.ID)
			if id == "" {
				continue
			}
			if provider == "openai" {
				low := strings.ToLower(id)
				if !strings.HasPrefix(low, "gpt-") && !strings.HasPrefix(low, "o1") && !strings.HasPrefix(low, "o3") && !strings.HasPrefix(low, "o4") {
					continue
				}
				if strings.Contains(low, "audio") || strings.Contains(low, "realtime") || strings.Contains(low, "tts") || strings.Contains(low, "transcribe") || strings.Contains(low, "image") || strings.Contains(low, "search") {
					continue
				}
			}
			label := id
			if m.DisplayName != "" {
				label = fmt.Sprintf("%s (%s)", m.DisplayName, id)
			}
			out = append(out, ModelOption{ID: id, Label: label})
		}
		if provider == "openai" {
			sort.Slice(out, func(i, j int) bool { return out[i].ID > out[j].ID })
		}
		return out
	}
	return nil
}
