package marimo

import (
	"encoding/base64"
	"log/slog"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"strings"
	"time"
)

func basicAuthHeader(token string) string {
	// marimo 0.26.1 validate_auth requires a non-empty username for HTTP Basic auth.
	return "Basic " + base64.StdEncoding.EncodeToString([]byte("studio:"+token))
}

// NewProxyHandler returns an authenticating HTTP and WebSocket reverse proxy handler
// targeting the given marimo backend URL.
func NewProxyHandler(target *url.URL, token string, trustHTTPSProxy bool, logger *slog.Logger) http.Handler {
	return newReverseProxy(target, token, trustHTTPSProxy, logger)
}

func newReverseProxy(target *url.URL, token string, trustHTTPSProxy bool, logger *slog.Logger) *httputil.ReverseProxy {
	if logger == nil {
		logger = slog.Default()
	}
	authHeader := basicAuthHeader(token)

	return &httputil.ReverseProxy{
		Transport: &http.Transport{
			Proxy:               http.ProxyFromEnvironment,
			DialContext:         (&net.Dialer{Timeout: 5 * time.Second, KeepAlive: 30 * time.Second}).DialContext,
			MaxIdleConns:        128,
			MaxIdleConnsPerHost: 64,
			IdleConnTimeout:     90 * time.Second,
			DisableCompression:  true,
		},
		Rewrite: func(pr *httputil.ProxyRequest) {
			pr.SetURL(target)
			// Preserve public Host so marimo validates Origin against the browser-facing Host on WebSocket upgrades.
			pr.Out.Host = pr.In.Host
			pr.SetXForwarded()
			if trustHTTPSProxy && strings.EqualFold(strings.TrimSpace(pr.In.Header.Get("X-Forwarded-Proto")), "https") {
				pr.Out.Header.Set("X-Forwarded-Proto", "https")
			}
			pr.Out.Header.Del("Authorization")
			pr.Out.Header.Set("Authorization", authHeader)
		},
		FlushInterval: -1,
		ModifyResponse: func(resp *http.Response) error {
			if loc := resp.Header.Get("Location"); loc != "" {
				if rewritten, ok := rewriteLocation(loc, target); ok {
					resp.Header.Set("Location", rewritten)
				}
			}
			if rawCookies := resp.Header.Values("Set-Cookie"); len(rawCookies) > 0 {
				filtered := rewriteSetCookies(rawCookies)
				resp.Header.Del("Set-Cookie")
				for _, cookie := range filtered {
					resp.Header.Add("Set-Cookie", cookie)
				}
			}
			resp.Header.Del("X-Frame-Options")
			resp.Header.Del("Content-Security-Policy")
			resp.Header.Del("X-Content-Type-Options")
			resp.Header.Del("Referrer-Policy")
			return nil
		},
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) {
			logger.Error("marimo proxy error", "method", r.Method, "path", r.URL.Path, "err", err)
			http.Error(w, "Notebook server unavailable", http.StatusBadGateway)
		},
	}
}

func rewriteLocation(raw string, target *url.URL) (string, bool) {
	u, err := url.Parse(raw)
	if err != nil || !u.IsAbs() || u.Host == "" {
		return "", false
	}
	if !strings.EqualFold(u.Scheme, "http") && !strings.EqualFold(u.Scheme, target.Scheme) {
		return "", false
	}
	if !isTargetHost(u.Host, target) {
		return "", false
	}
	rewritten := u.RequestURI()
	if u.Fragment != "" {
		rewritten += "#" + u.Fragment
	}
	return rewritten, true
}

func isTargetHost(candidate string, target *url.URL) bool {
	if strings.EqualFold(candidate, target.Host) {
		return true
	}
	port := target.Port()
	if port == "" {
		return false
	}
	for _, host := range []string{"127.0.0.1", "localhost", "::1"} {
		if strings.EqualFold(candidate, net.JoinHostPort(host, port)) {
			return true
		}
	}
	return false
}

func rewriteSetCookies(rawCookies []string) []string {
	out := make([]string, 0, len(rawCookies))
	for _, raw := range rawCookies {
		parts := strings.Split(raw, ";")
		if len(parts) == 0 {
			continue
		}
		name, _, _ := strings.Cut(parts[0], "=")
		if strings.EqualFold(strings.TrimSpace(name), "studio_csrf") {
			continue
		}

		rebuilt := make([]string, 0, len(parts)+1)
		rebuilt = append(rebuilt, strings.TrimSpace(parts[0]))
		hasPath := false
		for _, attr := range parts[1:] {
			trimmed := strings.TrimSpace(attr)
			if trimmed == "" {
				continue
			}
			key, _, _ := strings.Cut(trimmed, "=")
			if strings.EqualFold(strings.TrimSpace(key), "path") {
				rebuilt = append(rebuilt, "Path="+BaseURL)
				hasPath = true
				continue
			}
			rebuilt = append(rebuilt, trimmed)
		}
		if !hasPath {
			rebuilt = append(rebuilt, "Path="+BaseURL)
		}
		out = append(out, strings.Join(rebuilt, "; "))
	}
	return out
}

// Handler returns an http.Handler that lazily ensures marimo is started and proxies
// HTTP and WebSocket traffic to the sidecar.
func (s *Supervisor) Handler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if err := s.EnsureStarted(r.Context()); err != nil {
			s.logger.Error("failed to start marimo sidecar", "err", err)
			http.Error(w, "Notebook server unavailable", http.StatusServiceUnavailable)
			return
		}
		s.mu.RLock()
		proxy := s.proxy
		s.mu.RUnlock()
		if proxy == nil {
			http.Error(w, "Notebook server unavailable", http.StatusServiceUnavailable)
			return
		}
		proxy.ServeHTTP(w, r)
	})
}
