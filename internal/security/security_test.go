package security_test

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/pmgraham/datagrunt-studio/internal/security"
)

func TestHeadersMiddlewareSetsStrictCSPAndSecurityHeaders(t *testing.T) {
	var seenNonce string
	h := security.HeadersMiddleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seenNonce = security.Nonce(r.Context())
		w.WriteHeader(http.StatusOK)
	}))

	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodGet, "/", nil)
	h.ServeHTTP(rec, req)

	if seenNonce == "" {
		t.Fatal("expected per-request CSP nonce in context")
	}
	csp := rec.Header().Get("Content-Security-Policy")
	if !strings.Contains(csp, "'nonce-"+seenNonce+"'") {
		t.Fatalf("CSP missing nonce: %s", csp)
	}
	if strings.Contains(csp, "unsafe-inline") || strings.Contains(csp, "unsafe-eval") {
		t.Fatalf("CSP must not contain unsafe-inline/unsafe-eval: %s", csp)
	}
	if rec.Header().Get("X-Frame-Options") != "DENY" {
		t.Fatalf("expected X-Frame-Options: DENY")
	}
	if rec.Header().Get("X-Content-Type-Options") != "nosniff" {
		t.Fatalf("expected X-Content-Type-Options: nosniff")
	}
	if rec.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("expected Cache-Control: no-store")
	}
}

func TestCSRFMiddlewareBlocksCrossSiteMissingOrMismatchedTokens(t *testing.T) {
	h := security.CSRFMiddleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))

	// Disallowed HTTP method
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodPut, "/query", nil))
	if rec.Code != http.StatusMethodNotAllowed {
		t.Fatalf("expected 405 for PUT, got %d", rec.Code)
	}

	// GET issues CSRF cookie
	getRec := httptest.NewRecorder()
	h.ServeHTTP(getRec, httptest.NewRequest(http.MethodGet, "/", nil))
	if getRec.Code != http.StatusOK {
		t.Fatalf("expected 200 on GET, got %d", getRec.Code)
	}
	cookies := getRec.Result().Cookies()
	if len(cookies) == 0 {
		t.Fatal("expected CSRF cookie on initial GET")
	}
	csrfCookie := cookies[0]
	if !csrfCookie.HttpOnly || csrfCookie.SameSite != http.SameSiteLaxMode {
		t.Fatalf("CSRF cookie not hardened: %+v", csrfCookie)
	}

	// POST without token header -> 403
	postNoHdr := httptest.NewRequest(http.MethodPost, "/query", nil)
	postNoHdr.AddCookie(csrfCookie)
	recNoHdr := httptest.NewRecorder()
	h.ServeHTTP(recNoHdr, postNoHdr)
	if recNoHdr.Code != http.StatusForbidden {
		t.Fatalf("expected 403 without CSRF header, got %d", recNoHdr.Code)
	}

	// POST cross-site -> 403 even with valid token
	postCross := httptest.NewRequest(http.MethodPost, "/query", nil)
	postCross.AddCookie(csrfCookie)
	postCross.Header.Set("X-CSRF-Token", csrfCookie.Value)
	postCross.Header.Set("Sec-Fetch-Site", "cross-site")
	recCross := httptest.NewRecorder()
	h.ServeHTTP(recCross, postCross)
	if recCross.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for cross-site POST, got %d", recCross.Code)
	}

	// POST same-origin with matching token -> 200
	postOK := httptest.NewRequest(http.MethodPost, "/query", nil)
	postOK.AddCookie(csrfCookie)
	postOK.Header.Set("X-CSRF-Token", csrfCookie.Value)
	postOK.Header.Set("Sec-Fetch-Site", "same-origin")
	recOK := httptest.NewRecorder()
	h.ServeHTTP(recOK, postOK)
	if recOK.Code != http.StatusOK {
		t.Fatalf("expected 200 for valid POST, got %d", recOK.Code)
	}
}

func TestRateLimiterEnforcesBurstLimit(t *testing.T) {
	rl := security.NewRateLimiter(1, 2)
	now := time.Now()
	if !rl.Allow(now) || !rl.Allow(now) {
		t.Fatal("first 2 requests should be allowed")
	}
	if rl.Allow(now) {
		t.Fatal("3rd immediate request should be rate limited")
	}
	if !rl.Allow(now.Add(1100 * time.Millisecond)) {
		t.Fatal("request after refill should be allowed")
	}
}

func TestValidateUploadRejectsBadExtensionsAndMagicBytes(t *testing.T) {
	if err := security.ValidateUpload("sales.csv", []byte("a,b\n1,2\n")); err != nil {
		t.Fatalf("valid csv rejected: %v", err)
	}
	if err := security.ValidateUpload("data.parquet", []byte("PAR1xxxx")); err != nil {
		t.Fatalf("valid parquet rejected: %v", err)
	}
	if err := security.ValidateUpload("book.xlsx", []byte{0x50, 0x4B, 0x03, 0x04, 0x14}); err != nil {
		t.Fatalf("valid xlsx rejected: %v", err)
	}
	if err := security.ValidateUpload("evil.exe", []byte("MZ...")); err == nil {
		t.Fatal("expected .exe to be rejected")
	}
	if err := security.ValidateUpload("fake.parquet", []byte("not-parquet")); err == nil {
		t.Fatal("expected fake parquet to be rejected")
	}
	if err := security.ValidateUpload("binary.csv", []byte{0x7F, 'E', 'L', 'F', 0x00}); err == nil {
		t.Fatal("expected ELF disguised as csv to be rejected")
	}
	if got := security.SanitizeFilename(`..\..\etc\passwd`); got != "passwd" {
		t.Fatalf("traversal not stripped: %q", got)
	}
}
