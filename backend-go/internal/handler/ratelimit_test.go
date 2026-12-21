package handler

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

// Issue #243: per-IP limit on /api/* returns 429 + Retry-After.
func TestAPIRateLimitPerIP(t *testing.T) {
	d, r := newTestDeps(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"resources":{"core":{"limit":1,"remaining":1,"used":0,"reset":1}}}`))
	})
	d.GithubToken = "server-token"
	d.RateLimitPerMin = 2

	do := func(addr string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodGet, "/api/rate-limit", nil)
		req.RemoteAddr = addr
		w := httptest.NewRecorder()
		r.ServeHTTP(w, req)
		return w
	}
	for i := 0; i < 2; i++ {
		if w := do("1.2.3.4:5000"); w.Code != http.StatusOK {
			t.Fatalf("request %d status = %d, want 200", i, w.Code)
		}
	}
	w := do("1.2.3.4:5001") // same IP, different port
	if w.Code != http.StatusTooManyRequests {
		t.Fatalf("status = %d, want 429", w.Code)
	}
	if w.Header().Get("Retry-After") == "" {
		t.Fatal("missing Retry-After")
	}
	if w := do("5.6.7.8:5000"); w.Code != http.StatusOK {
		t.Fatalf("other IP status = %d, want 200", w.Code)
	}
	// healthz is never limited.
	req := httptest.NewRequest(http.MethodGet, "/healthz", nil)
	req.RemoteAddr = "1.2.3.4:5000"
	hw := httptest.NewRecorder()
	r.ServeHTTP(hw, req)
	if hw.Code != http.StatusOK {
		t.Fatalf("healthz status = %d, want 200", hw.Code)
	}
}

func TestAPIRateLimitDisabled(t *testing.T) {
	d, r := newTestDeps(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"resources":{"core":{"limit":1,"remaining":1,"used":0,"reset":1}}}`))
	})
	d.GithubToken = "server-token"
	d.RateLimitPerMin = 0
	for i := 0; i < 5; i++ {
		req := httptest.NewRequest(http.MethodGet, "/api/rate-limit", nil)
		w := httptest.NewRecorder()
		r.ServeHTTP(w, req)
		if w.Code != http.StatusOK {
			t.Fatalf("request %d status = %d, want 200", i, w.Code)
		}
	}
}
