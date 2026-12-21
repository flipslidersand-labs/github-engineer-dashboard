package handler

import (
	"net"
	"net/http"
	"strconv"
	"sync"
	"time"
)

// ipLimiter is a fixed-window per-client-IP counter (Issue #243). The client
// IP is r.RemoteAddr; X-Forwarded-For is deliberately ignored because it is
// client-controlled. Behind a reverse proxy all clients share the proxy's bucket.
type ipLimiter struct {
	mu      sync.Mutex
	window  time.Duration
	buckets map[string]*ipBucket
}

type ipBucket struct {
	start time.Time
	count int
}

const limiterSweepSize = 10000

func newIPLimiter(window time.Duration) *ipLimiter {
	return &ipLimiter{window: window, buckets: map[string]*ipBucket{}}
}

// allow reports whether ip may proceed; when not, retryAfter is how long to wait.
func (l *ipLimiter) allow(ip string, limit int, now time.Time) (ok bool, retryAfter time.Duration) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if len(l.buckets) >= limiterSweepSize {
		for k, b := range l.buckets {
			if now.Sub(b.start) >= l.window {
				delete(l.buckets, k)
			}
		}
	}
	b := l.buckets[ip]
	if b == nil || now.Sub(b.start) >= l.window {
		l.buckets[ip] = &ipBucket{start: now, count: 1}
		return true, 0
	}
	if b.count >= limit {
		return false, l.window - now.Sub(b.start)
	}
	b.count++
	return true, 0
}

func clientIP(r *http.Request) string {
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		return r.RemoteAddr
	}
	return host
}

// rateLimited wraps next with the per-IP limit (Deps.RateLimitPerMin, 0 = off).
func (d *Deps) rateLimited(next http.HandlerFunc) http.HandlerFunc {
	d.limiterOnce.Do(func() { d.limiter = newIPLimiter(time.Minute) })
	return func(w http.ResponseWriter, r *http.Request) {
		if d.RateLimitPerMin > 0 {
			ok, retry := d.limiter.allow(clientIP(r), d.RateLimitPerMin, time.Now())
			if !ok {
				secs := int(retry/time.Second) + 1
				w.Header().Set("Retry-After", strconv.Itoa(secs))
				writeError(w, http.StatusTooManyRequests, "Too many requests. Retry later.")
				return
			}
		}
		next(w, r)
	}
}
