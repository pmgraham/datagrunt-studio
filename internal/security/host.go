package security

import (
	"net"
	"net/http"
	"strconv"
	"strings"
)

// HostValidationMiddleware blocks DNS-rebinding attacks by enforcing a strict
// loopback Host header allowlist ("127.0.0.1", "localhost", "[::1]") whenever
// allowNonLoopback is false.
func HostValidationMiddleware(port int, allowNonLoopback bool) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		if allowNonLoopback {
			return next
		}
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if !isAllowedLoopbackHost(r.Host, port) {
				http.Error(w, "invalid Host header", http.StatusForbidden)
				return
			}
			next.ServeHTTP(w, r)
		})
	}
}

func isAllowedLoopbackHost(rawHost string, expectedPort int) bool {
	if rawHost == "" {
		return false
	}
	for i := 0; i < len(rawHost); i++ {
		c := rawHost[i]
		if c <= 0x20 || c == 0x7f || c == '@' || c == '/' || c == '\\' {
			return false
		}
	}

	var host, portStr string
	switch {
	case strings.HasPrefix(rawHost, "["):
		if strings.HasSuffix(rawHost, "]") {
			host = rawHost[1 : len(rawHost)-1]
		} else {
			h, p, err := net.SplitHostPort(rawHost)
			if err != nil {
				return false
			}
			host, portStr = h, p
		}
		if host != "::1" {
			return false
		}
	case strings.Contains(rawHost, ":"):
		h, p, err := net.SplitHostPort(rawHost)
		if err != nil {
			return false
		}
		host, portStr = h, p
		lower := strings.ToLower(host)
		if lower != "127.0.0.1" && lower != "localhost" {
			return false
		}
	default:
		lower := strings.ToLower(rawHost)
		if lower != "127.0.0.1" && lower != "localhost" {
			return false
		}
	}

	if portStr == "" {
		return true
	}
	parsedPort, err := strconv.Atoi(portStr)
	if err != nil || parsedPort < 1 || parsedPort > 65535 || strconv.Itoa(parsedPort) != portStr {
		return false
	}
	if expectedPort > 0 && parsedPort != expectedPort {
		return false
	}
	return true
}
