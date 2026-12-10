package security

import (
	"context"
	"crypto/subtle"
	"net/http"
	"net/url"
	"strings"
)

const (
	// TODO(security): Local loopback runs over HTTP, so __Host- (which requires Secure/HTTPS)
	// cannot be set on plain http://127.0.0.1. When r.TLS != nil we automatically promote
	// the cookie to Secure.
	csrfCookieName = "studio_csrf"
	csrfHeaderName = "X-CSRF-Token"
	csrfFormField  = "csrf_token"
)

var allowedMethods = map[string]bool{
	http.MethodGet:    true,
	http.MethodHead:   true,
	http.MethodPost:   true,
	http.MethodDelete: true,
}

var mutatingMethods = map[string]bool{
	http.MethodPost:   true,
	http.MethodDelete: true,
}

// IsCrossSite checks Sec-Fetch-Site and Origin headers against the request host.
func IsCrossSite(r *http.Request) bool {
	if sfs := strings.TrimSpace(strings.ToLower(r.Header.Get("Sec-Fetch-Site"))); sfs != "" {
		return sfs != "same-origin" && sfs != "none"
	}
	if origin := strings.TrimSpace(r.Header.Get("Origin")); origin != "" {
		u, err := url.Parse(origin)
		if err != nil || u.Host == "" {
			return true
		}
		return !strings.EqualFold(u.Host, r.Host)
	}
	return false
}

// CSRFMiddleware enforces an HTTP method allow-list, Origin/Sec-Fetch-Site check,
// and constant-time double-submit CSRF token validation on every mutating request.
func CSRFMiddleware(next http.Handler) http.Handler {
	return CSRFMiddlewareWithOptions(false)(next)
}

// CSRFMiddlewareWithOptions returns CSRF middleware that optionally trusts
// X-Forwarded-Proto: https from a TLS-terminating reverse proxy when setting
// the Secure flag on the CSRF cookie.
func CSRFMiddlewareWithOptions(trustHTTPSProxy bool) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if !allowedMethods[r.Method] {
				http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
				return
			}

			token := ""
			if c, err := r.Cookie(csrfCookieName); err == nil && len(c.Value) >= 32 {
				token = c.Value
			}

			if mutatingMethods[r.Method] {
				if IsCrossSite(r) {
					http.Error(w, "cross-site request blocked", http.StatusForbidden)
					return
				}
				if token == "" {
					http.Error(w, "missing CSRF session cookie", http.StatusForbidden)
					return
				}
				provided := strings.TrimSpace(r.Header.Get(csrfHeaderName))
				if provided == "" && !strings.HasPrefix(r.Header.Get("Content-Type"), "multipart/form-data") {
					_ = r.ParseForm()
					provided = strings.TrimSpace(r.PostFormValue(csrfFormField))
				}
				if len(provided) != len(token) || subtle.ConstantTimeCompare([]byte(provided), []byte(token)) != 1 {
					http.Error(w, "invalid CSRF token", http.StatusForbidden)
					return
				}
			} else if token == "" {
				generated, err := RandomToken(32)
				if err != nil {
					http.Error(w, "internal security error", http.StatusInternalServerError)
					return
				}
				token = generated
				isSecure := r.TLS != nil || (trustHTTPSProxy && strings.EqualFold(strings.TrimSpace(r.Header.Get("X-Forwarded-Proto")), "https"))
				http.SetCookie(w, &http.Cookie{
					Name:     csrfCookieName,
					Value:    token,
					Path:     "/",
					HttpOnly: true,
					Secure:   isSecure,
					SameSite: http.SameSiteLaxMode,
					MaxAge:   8 * 60 * 60, // 8h bounded session lifetime
				})
			}

			ctx := context.WithValue(r.Context(), csrfKey, token)
			next.ServeHTTP(w, r.WithContext(ctx))
		})
	}
}
