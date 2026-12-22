package security

import (
	"net/http"
	"strings"
	"sync"
	"time"
)

// RateLimiter implements a bounded token-bucket limiter.
type RateLimiter struct {
	mu       sync.Mutex
	rate     float64
	burst    float64
	tokens   float64
	lastTick time.Time
}

// NewRateLimiter creates a token-bucket limiter allowing `rate` req/sec with `burst` capacity.
func NewRateLimiter(rate, burst float64) *RateLimiter {
	if rate <= 0 {
		rate = 25
	}
	if burst < 1 {
		burst = 60
	}
	return &RateLimiter{
		rate:     rate,
		burst:    burst,
		tokens:   burst,
		lastTick: time.Now(),
	}
}

// Allow consumes one token if available.
func (rl *RateLimiter) Allow(now time.Time) bool {
	rl.mu.Lock()
	defer rl.mu.Unlock()

	elapsed := now.Sub(rl.lastTick).Seconds()
	if elapsed > 0 {
		rl.tokens += elapsed * rl.rate
		if rl.tokens > rl.burst {
			rl.tokens = rl.burst
		}
		rl.lastTick = now
	}
	if rl.tokens < 1 {
		return false
	}
	rl.tokens--
	return true
}

// Middleware enforces the token bucket and returns HTTP 429 when exhausted.
func (rl *RateLimiter) Middleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet && (strings.HasPrefix(r.URL.Path, "/static/") || strings.HasPrefix(r.URL.Path, "/notebooks/assets/")) {
			next.ServeHTTP(w, r)
			return
		}
		if !rl.Allow(time.Now()) {
			w.Header().Set("Retry-After", "1")
			http.Error(w, "rate limit exceeded", http.StatusTooManyRequests)
			return
		}
		next.ServeHTTP(w, r)
	})
}
