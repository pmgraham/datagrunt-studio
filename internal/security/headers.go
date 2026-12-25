package security

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"fmt"
	"net/http"
	"strings"
)

type ctxKey int

const (
	nonceKey ctxKey = iota + 1
	csrfKey
)

// Nonce returns the per-request CSP script nonce stored in ctx.
func Nonce(ctx context.Context) string {
	if v, ok := ctx.Value(nonceKey).(string); ok {
		return v
	}
	return ""
}

// CSRFToken returns the active CSRF token stored in ctx.
func CSRFToken(ctx context.Context) string {
	if v, ok := ctx.Value(csrfKey).(string); ok {
		return v
	}
	return ""
}

// RandomToken returns n cryptographically random bytes encoded as URL-safe base64.
func RandomToken(n int) (string, error) {
	buf := make([]byte, n)
	if _, err := rand.Read(buf); err != nil {
		return "", err
	}
	return base64.RawURLEncoding.EncodeToString(buf), nil
}

// IsNotebooksPath reports whether path targets the proxied marimo notebooks app.
func IsNotebooksPath(path string) bool {
	return path == "/notebooks" || strings.HasPrefix(path, "/notebooks/")
}

// HeadersMiddleware enforces strict CSP, clickjacking, MIME-sniffing, and cache headers.
//
// TODO(security): Datagrunt Studio is a single-user local loopback application (127.0.0.1).
// User authentication (OAuth/OIDC, MFA, password hashing) and TLS termination are
// intentionally omitted for loopback use; place behind an authenticating HTTPS reverse
// proxy if ever exposed beyond loopback.
func HeadersMiddleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		nonce, err := RandomToken(16)
		if err != nil {
			http.Error(w, "internal security error", http.StatusInternalServerError)
			return
		}

		h := w.Header()
		if IsNotebooksPath(r.URL.Path) {
			h.Set("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self' ws: wss: data: blob:; worker-src 'self' blob:; frame-src 'self' blob: data:; object-src 'none'; base-uri 'self'; frame-ancestors 'self'")
			h.Set("X-Frame-Options", "SAMEORIGIN")
			h.Set("X-Content-Type-Options", "nosniff")
			h.Set("Referrer-Policy", "same-origin")
			h.Set("Permissions-Policy", "camera=(), geolocation=()")
			if strings.HasPrefix(r.URL.Path, "/notebooks/assets/") {
				h.Set("Cache-Control", "public, max-age=31536000, immutable")
			} else {
				h.Set("Cache-Control", "no-store")
			}
		} else {
			csp := fmt.Sprintf(
				"default-src 'self'; script-src 'self' 'nonce-%s'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
				nonce,
			)
			h.Set("Content-Security-Policy", csp)
			h.Set("X-Content-Type-Options", "nosniff")
			h.Set("X-Frame-Options", "DENY")
			h.Set("Referrer-Policy", "no-referrer")
			h.Set("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
			if strings.HasPrefix(r.URL.Path, "/static/") {
				h.Set("Cache-Control", "public, max-age=3600")
			} else {
				h.Set("Cache-Control", "no-store")
			}
		}

		ctx := context.WithValue(r.Context(), nonceKey, nonce)
		next.ServeHTTP(w, r.WithContext(ctx))
	})
}
