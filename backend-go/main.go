package main

import (
	"context"
	"errors"
	"log"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/go-chi/chi/v5"
	"github.com/go-chi/chi/v5/middleware"
	"github.com/go-chi/cors"

	"github.com/flipslidersand/github-engineer-dashboard/backend-go/internal/cache"
	"github.com/flipslidersand/github-engineer-dashboard/backend-go/internal/handler"
)

func main() {
	port := getenv("PORT", "8080")
	cacheDB := getenv("CACHE_DB", "cache-go.db")
	ttl := getenvi("CACHE_TTL_SECONDS", 300)

	c, err := cache.New(cacheDB, ttl)
	if err != nil {
		log.Fatalf("cache init: %v", err)
	}
	defer c.Close()

	deps := &handler.Deps{
		Cache:       c,
		GithubToken: os.Getenv("GITHUB_TOKEN"),
		// Issue #158: when set, X-GitHub-Token is mandatory (no GITHUB_TOKEN fallback).
		RequireClientToken: envBool("REQUIRE_CLIENT_TOKEN"),
		GithubAPIURL:       getenv("GITHUB_API_URL", "https://api.github.com"),
		// Issue #243: per-IP cap on /api/* (0 = off).
		RateLimitPerMin: getenvNonNeg("API_RATE_LIMIT_PER_MIN", 30),
		// Shared across requests so GitHub API calls reuse pooled connections
		// instead of a fresh TCP/TLS handshake per request (Issue #128).
		HTTPClient: &http.Client{Timeout: 10 * time.Second},
	}

	r := chi.NewRouter()
	r.Use(middleware.RequestID)
	r.Use(middleware.Logger)
	r.Use(middleware.Recoverer)
	r.Use(corsMiddleware(os.Getenv("CORS_ORIGINS"), deps.GithubToken != ""))
	handler.Register(r, deps)

	srv := &http.Server{
		Addr:    ":" + port,
		Handler: r,
		// ReadHeaderTimeout guards against Slowloris-style connections that
		// trickle in headers to hold a socket open; Read/WriteTimeout bound
		// how long any single request may take end to end.
		ReadHeaderTimeout: 10 * time.Second,
		ReadTimeout:       30 * time.Second,
		WriteTimeout:      30 * time.Second,
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	go func() {
		log.Printf("github-engineer-dashboard go backend listening on :%s", port)
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Fatalf("server error: %v", err)
		}
	}()

	<-ctx.Done()
	stop()
	log.Println("shutting down: waiting for in-flight requests to finish")

	shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := srv.Shutdown(shutdownCtx); err != nil {
		log.Printf("graceful shutdown failed: %v", err)
	}
}

func getenv(key, fallback string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return fallback
}

// envBool mirrors the Python backend: 1/true/yes/on (case-insensitive) are true.
func envBool(key string) bool {
	switch strings.ToLower(strings.TrimSpace(os.Getenv(key))) {
	case "1", "true", "yes", "on":
		return true
	}
	return false
}

// getenvNonNeg is like getenvi but accepts 0 (used to switch a limit off).
func getenvNonNeg(key string, fallback int) int {
	if v := os.Getenv(key); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n >= 0 {
			return n
		}
	}
	return fallback
}

func getenvi(key string, fallback int) int {
	if v := os.Getenv(key); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n > 0 {
			return n
		}
	}
	return fallback
}

// corsMiddleware allows origins listed in the comma-separated `origins` string.
// Pass "*" to allow any origin. When hasServerToken is true, a GITHUB_TOKEN
// fallback is active for unauthenticated callers, so "*" is refused (Issue
// #123: that combination lets any third-party site ride on the operator's
// token) and no origins are reflected instead.
func corsMiddleware(origins string, hasServerToken bool) func(http.Handler) http.Handler {
	var allowed []string
	wildcard := false
	for _, o := range strings.Split(origins, ",") {
		o = strings.TrimSpace(o)
		switch o {
		case "":
		case "*":
			wildcard = true
		default:
			allowed = append(allowed, o)
		}
	}
	if wildcard && hasServerToken {
		log.Println("CORS_ORIGINS=\"*\" ignored: GITHUB_TOKEN fallback is set, refusing to reflect arbitrary origins")
		wildcard = false
	}

	// go-chi/cors treats an empty AllowedOrigins as "allow all", so with
	// nothing to allow we must not install it at all.
	if !wildcard && len(allowed) == 0 {
		return func(next http.Handler) http.Handler { return next }
	}

	opts := cors.Options{
		AllowedOrigins: allowed,
		AllowedMethods: []string{http.MethodGet, http.MethodOptions},
		AllowedHeaders: []string{"X-GitHub-Token", "Content-Type"},
	}
	if wildcard {
		// Reflect the request origin (as before) rather than emitting a literal "*".
		opts.AllowOriginFunc = func(_ *http.Request, _ string) bool { return true }
	}
	return cors.Handler(opts)
}
