package security_test

import (
	"crypto/tls"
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
	if got := security.SanitizeFilename("report\"evil'\r\n\x00.csv"); got != "reportevil.csv" {
		t.Fatalf("quotes/control chars not stripped: %q", got)
	}
	for _, bad := range []string{"", "\"\"", "\r\n\t", "\"..\"", ".\x00."} {
		if got := security.SanitizeFilename(bad); got != "upload.csv" {
			t.Fatalf("expected fallback upload.csv for %q, got %q", bad, got)
		}
	}
}

func TestHostValidationMiddlewareBlocksDNSRebinding(t *testing.T) {
	okHandler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	})

	h := security.HostValidationMiddleware(3000, false)(okHandler)

	allowed := []string{
		"127.0.0.1:3000",
		"localhost:3000",
		"LOCALHOST:3000",
		"[::1]:3000",
		"127.0.0.1",
		"localhost",
		"[::1]",
	}
	for _, host := range allowed {
		req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:3000/", nil)
		req.Host = host
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("expected 200 for allowed host %q, got %d", host, rec.Code)
		}
	}

	blocked := []string{
		"evil.com:3000",
		"evil.com",
		"localhost.evil.com:3000",
		"127.0.0.1:9999",
		"[::1]:9999",
		"127.0.0.2:3000",
		"127.0.0.1:abc",
		"127.0.0.1:03000",
		"::1",
		"",
		"user@localhost:3000",
		"localhost:3000/foo",
	}
	for _, host := range blocked {
		req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:3000/", nil)
		req.Host = host
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusForbidden {
			t.Fatalf("expected 403 for blocked host %q, got %d", host, rec.Code)
		}
	}

	// Ephemeral port (port == 0) allows any valid loopback port.
	hAnyPort := security.HostValidationMiddleware(0, false)(okHandler)
	for _, host := range []string{"127.0.0.1:54321", "localhost:8080", "[::1]:9000", "localhost"} {
		req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1/", nil)
		req.Host = host
		rec := httptest.NewRecorder()
		hAnyPort.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("expected 200 for ephemeral-port host %q, got %d", host, rec.Code)
		}
	}
	for _, host := range []string{"evil.com:54321", "127.0.0.1:0", "127.0.0.1:70000"} {
		req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1/", nil)
		req.Host = host
		rec := httptest.NewRecorder()
		hAnyPort.ServeHTTP(rec, req)
		if rec.Code != http.StatusForbidden {
			t.Fatalf("expected 403 for invalid ephemeral-port host %q, got %d", host, rec.Code)
		}
	}

	// Non-loopback opt-in allows arbitrary hostnames.
	hAllowAll := security.HostValidationMiddleware(3000, true)(okHandler)
	req := httptest.NewRequest(http.MethodGet, "http://studio.internal.example:3000/", nil)
	rec := httptest.NewRecorder()
	hAllowAll.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 when allowNonLoopback=true, got %d", rec.Code)
	}
}

func TestCSRFMiddlewareWithOptionsTrustHTTPSProxy(t *testing.T) {
	okHandler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	})

	// Untrusted proxy header does not set Secure.
	hUntrusted := security.CSRFMiddlewareWithOptions(false)(okHandler)
	req1 := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:3000/", nil)
	req1.Header.Set("X-Forwarded-Proto", "https")
	rec1 := httptest.NewRecorder()
	hUntrusted.ServeHTTP(rec1, req1)
	if rec1.Result().Cookies()[0].Secure {
		t.Fatal("expected Secure=false when trustHTTPSProxy=false")
	}

	// Trusted proxy header sets Secure=true (case-insensitive).
	hTrusted := security.CSRFMiddlewareWithOptions(true)(okHandler)
	req2 := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:3000/", nil)
	req2.Header.Set("X-Forwarded-Proto", "HTTPS")
	rec2 := httptest.NewRecorder()
	hTrusted.ServeHTTP(rec2, req2)
	if !rec2.Result().Cookies()[0].Secure {
		t.Fatal("expected Secure=true when trustHTTPSProxy=true and X-Forwarded-Proto=HTTPS")
	}

	// Trusted proxy with http header keeps Secure=false.
	req3 := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:3000/", nil)
	req3.Header.Set("X-Forwarded-Proto", "http")
	rec3 := httptest.NewRecorder()
	hTrusted.ServeHTTP(rec3, req3)
	if rec3.Result().Cookies()[0].Secure {
		t.Fatal("expected Secure=false when X-Forwarded-Proto=http")
	}

	// Direct TLS sets Secure=true even when trustHTTPSProxy=false.
	req4 := httptest.NewRequest(http.MethodGet, "https://127.0.0.1:3000/", nil)
	req4.TLS = &tls.ConnectionState{}
	rec4 := httptest.NewRecorder()
	hUntrusted.ServeHTTP(rec4, req4)
	if !rec4.Result().Cookies()[0].Secure {
		t.Fatal("expected Secure=true when r.TLS != nil")
	}
}

func TestIsNotebooksPath(t *testing.T) {
	cases := []struct {
		path string
		want bool
	}{
		{"/notebooks", true},
		{"/notebooks/", true},
		{"/notebooks/ws", true},
		{"/notebooks/assets/foo.js", true},
		{"/", false},
		{"/notebooks-control/restart", false},
		{"/notebooksfoo", false},
	}
	for _, tc := range cases {
		if got := security.IsNotebooksPath(tc.path); got != tc.want {
			t.Errorf("IsNotebooksPath(%q) = %v, want %v", tc.path, got, tc.want)
		}
	}
}

func TestHeadersMiddlewarePathScopedNotebooksAndControlRoutes(t *testing.T) {
	okHandler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if security.Nonce(r.Context()) == "" {
			t.Error("expected nonce in context")
		}
		w.WriteHeader(http.StatusOK)
	})
	h := security.HeadersMiddleware(okHandler)

	// Regular route keeps strict nonce CSP with frame-src 'self'.
	for _, path := range []string{"/", "/query/run", "/notebooks-control/restart"} {
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
		csp := rec.Header().Get("Content-Security-Policy")
		if strings.Contains(csp, "unsafe-inline") || strings.Contains(csp, "unsafe-eval") {
			t.Fatalf("%s CSP must remain strict: %s", path, csp)
		}
		if !strings.Contains(csp, "frame-src 'self'") {
			t.Fatalf("%s CSP missing frame-src 'self': %s", path, csp)
		}
		if !strings.Contains(csp, "frame-ancestors 'none'") {
			t.Fatalf("%s CSP missing frame-ancestors 'none': %s", path, csp)
		}
		if got := rec.Header().Get("X-Frame-Options"); got != "DENY" {
			t.Fatalf("%s expected X-Frame-Options DENY, got %q", path, got)
		}
		if got := rec.Header().Get("Referrer-Policy"); got != "no-referrer" {
			t.Fatalf("%s expected Referrer-Policy no-referrer, got %q", path, got)
		}
		if got := rec.Header().Get("Permissions-Policy"); got != "camera=(), microphone=(), geolocation=()" {
			t.Fatalf("%s unexpected Permissions-Policy: %q", path, got)
		}
	}

	// /notebooks/ and /notebooks/assets/app.js get scoped headers.
	wantNotebooksCSP := "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self' ws: wss: data: blob:; worker-src 'self' blob:; frame-src 'self' blob: data:; object-src 'none'; base-uri 'self'; frame-ancestors 'self'"
	nbCases := []struct {
		path      string
		wantCache string
	}{
		{"/notebooks/", "no-store"},
		{"/notebooks/assets/app.js", "public, max-age=31536000, immutable"},
	}
	for _, tc := range nbCases {
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, tc.path, nil))
		if got := rec.Header().Get("Content-Security-Policy"); got != wantNotebooksCSP {
			t.Fatalf("%s CSP mismatch:\ngot:  %s\nwant: %s", tc.path, got, wantNotebooksCSP)
		}
		if got := rec.Header().Get("X-Frame-Options"); got != "SAMEORIGIN" {
			t.Fatalf("%s expected X-Frame-Options SAMEORIGIN, got %q", tc.path, got)
		}
		if got := rec.Header().Get("X-Content-Type-Options"); got != "nosniff" {
			t.Fatalf("%s expected X-Content-Type-Options nosniff, got %q", tc.path, got)
		}
		if got := rec.Header().Get("Referrer-Policy"); got != "same-origin" {
			t.Fatalf("%s expected Referrer-Policy same-origin, got %q", tc.path, got)
		}
		if got := rec.Header().Get("Permissions-Policy"); got != "camera=(), geolocation=()" {
			t.Fatalf("%s unexpected Permissions-Policy: %q", tc.path, got)
		}
		if got := rec.Header().Get("Cache-Control"); got != tc.wantCache {
			t.Fatalf("%s expected Cache-Control %q, got %q", tc.path, tc.wantCache, got)
		}
	}
}

func TestCSRFMiddlewareNotebooksScopedAndControlStrict(t *testing.T) {
	h := security.CSRFMiddleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))

	// Disallowed method on /notebooks/* -> 405
	recTrace := httptest.NewRecorder()
	h.ServeHTTP(recTrace, httptest.NewRequest(http.MethodTrace, "/notebooks/", nil))
	if recTrace.Code != http.StatusMethodNotAllowed {
		t.Fatalf("expected 405 for TRACE /notebooks/, got %d", recTrace.Code)
	}

	// Same-origin GET issues studio_csrf cookie
	getReq := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:3000/notebooks/", nil)
	getReq.Header.Set("Sec-Fetch-Site", "same-origin")
	getRec := httptest.NewRecorder()
	h.ServeHTTP(getRec, getReq)
	if getRec.Code != http.StatusOK {
		t.Fatalf("expected 200 for same-origin GET /notebooks/, got %d", getRec.Code)
	}
	cookies := getRec.Result().Cookies()
	if len(cookies) == 0 {
		t.Fatal("expected studio_csrf cookie on GET /notebooks/")
	}
	csrfCookie := cookies[0]
	if csrfCookie.Name != "studio_csrf" || !csrfCookie.HttpOnly || csrfCookie.SameSite != http.SameSiteLaxMode {
		t.Fatalf("unexpected CSRF cookie: %+v", csrfCookie)
	}

	// Cross-site blocked on GET, POST, and WebSocket upgrade
	for _, tc := range []struct {
		name   string
		method string
		path   string
		ws     bool
		origin string
		sfs    string
	}{
		{"cross-site GET", http.MethodGet, "/notebooks/", false, "", "cross-site"},
		{"cross-site POST", http.MethodPost, "/notebooks/api/run", false, "", "cross-site"},
		{"cross-site WS", http.MethodGet, "/notebooks/ws", true, "", "cross-site"},
		{"invalid origin WS", http.MethodGet, "/notebooks/ws", true, "http://evil.example", ""},
	} {
		req := httptest.NewRequest(tc.method, "http://127.0.0.1:3000"+tc.path, nil)
		req.AddCookie(csrfCookie)
		if tc.ws {
			req.Header.Set("Upgrade", "websocket")
		}
		if tc.origin != "" {
			req.Header.Set("Origin", tc.origin)
		}
		if tc.sfs != "" {
			req.Header.Set("Sec-Fetch-Site", tc.sfs)
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusForbidden {
			t.Fatalf("%s: expected 403, got %d", tc.name, rec.Code)
		}
	}

	// Missing studio_csrf cookie blocked on POST/PUT/PATCH/DELETE and WebSocket upgrade
	for _, tc := range []struct {
		method string
		path   string
		ws     bool
	}{
		{http.MethodPost, "/notebooks/api/run", false},
		{http.MethodPut, "/notebooks/api/file", false},
		{http.MethodPatch, "/notebooks/api/file", false},
		{http.MethodDelete, "/notebooks/api/file", false},
		{http.MethodGet, "/notebooks/ws", true},
	} {
		req := httptest.NewRequest(tc.method, "http://127.0.0.1:3000"+tc.path, nil)
		req.Header.Set("Sec-Fetch-Site", "same-origin")
		if tc.ws {
			req.Header.Set("Upgrade", "WebSocket")
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusForbidden {
			t.Fatalf("missing cookie %s %s (ws=%v): expected 403, got %d", tc.method, tc.path, tc.ws, rec.Code)
		}
	}

	// Allowed same-origin methods and WebSocket upgrade with studio_csrf cookie (no X-CSRF-Token header)
	for _, tc := range []struct {
		method string
		path   string
		ws     bool
	}{
		{http.MethodPost, "/notebooks/api/run", false},
		{http.MethodPut, "/notebooks/api/file", false},
		{http.MethodPatch, "/notebooks/api/file", false},
		{http.MethodDelete, "/notebooks/api/file", false},
		{http.MethodOptions, "/notebooks/api/file", false},
		{http.MethodGet, "/notebooks/ws", true},
	} {
		req := httptest.NewRequest(tc.method, "http://127.0.0.1:3000"+tc.path, nil)
		req.AddCookie(csrfCookie)
		req.Header.Set("Sec-Fetch-Site", "same-origin")
		if tc.ws {
			req.Header.Set("Upgrade", "websocket")
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("valid cookie %s %s (ws=%v): expected 200, got %d", tc.method, tc.path, tc.ws, rec.Code)
		}
	}

	// /notebooks-control/restart remains strict: PUT -> 405, POST without X-CSRF-Token -> 403
	ctrlPut := httptest.NewRecorder()
	h.ServeHTTP(ctrlPut, httptest.NewRequest(http.MethodPut, "http://127.0.0.1:3000/notebooks-control/restart", nil))
	if ctrlPut.Code != http.StatusMethodNotAllowed {
		t.Fatalf("expected 405 for PUT /notebooks-control/restart, got %d", ctrlPut.Code)
	}
	ctrlPost := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:3000/notebooks-control/restart", nil)
	ctrlPost.AddCookie(csrfCookie)
	ctrlPost.Header.Set("Sec-Fetch-Site", "same-origin")
	ctrlPostRec := httptest.NewRecorder()
	h.ServeHTTP(ctrlPostRec, ctrlPost)
	if ctrlPostRec.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for POST /notebooks-control/restart without X-CSRF-Token, got %d", ctrlPostRec.Code)
	}
}

func TestRateLimiterMiddlewareExemptsStaticAndNotebookAssets(t *testing.T) {
	rl := security.NewRateLimiter(0.01, 1)
	h := rl.Middleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))

	// Exhaust the single token on a normal route.
	rec1 := httptest.NewRecorder()
	h.ServeHTTP(rec1, httptest.NewRequest(http.MethodGet, "/", nil))
	if rec1.Code != http.StatusOK {
		t.Fatalf("expected 200 on first normal request, got %d", rec1.Code)
	}

	// Normal route is now rate limited.
	rec2 := httptest.NewRecorder()
	h.ServeHTTP(rec2, httptest.NewRequest(http.MethodGet, "/query", nil))
	if rec2.Code != http.StatusTooManyRequests {
		t.Fatalf("expected 429 on second normal request, got %d", rec2.Code)
	}

	// POST /notebooks/api/* is also rate limited.
	recAPI := httptest.NewRecorder()
	h.ServeHTTP(recAPI, httptest.NewRequest(http.MethodPost, "/notebooks/api/run", nil))
	if recAPI.Code != http.StatusTooManyRequests {
		t.Fatalf("expected 429 on POST /notebooks/api/run, got %d", recAPI.Code)
	}

	// GET /static/* and GET /notebooks/assets/* remain exempt.
	for _, path := range []string{"/static/app.js", "/notebooks/assets/bundle.js"} {
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
		if rec.Code != http.StatusOK {
			t.Fatalf("expected 200 for exempt asset %s, got %d", path, rec.Code)
		}
	}
}

func TestValidateUploadExtension(t *testing.T) {
	accepted := []string{
		"sales.csv",
		"data.tsv",
		"report.xlsx",
		"legacy.xls",
		"warehouse.parquet",
		"SALES.CSV",
		"WORKBOOK.XLSX",
		"../../data/sales.csv",
	}
	for _, name := range accepted {
		if err := security.ValidateUploadExtension(name); err != nil {
			t.Errorf("ValidateUploadExtension(%q) returned unexpected error: %v", name, err)
		}
	}

	rejected := []string{
		"malware.exe",
		"document.pdf",
		"notes.txt",
		"README",
		"../../etc/passwd",
	}
	for _, name := range rejected {
		err := security.ValidateUploadExtension(name)
		if err == nil {
			t.Errorf("ValidateUploadExtension(%q) expected error, got nil", name)
			continue
		}
		if !strings.Contains(err.Error(), "unsupported file extension") {
			t.Errorf("ValidateUploadExtension(%q) error = %q, want substring %q", name, err.Error(), "unsupported file extension")
		}
	}
}
