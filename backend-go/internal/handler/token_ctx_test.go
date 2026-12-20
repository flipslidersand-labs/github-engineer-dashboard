package handler

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

// requireToken must pass the resolved token via context and leave the
// request headers untouched (Issue #241).
func TestRequireTokenUsesContextNotHeader(t *testing.T) {
	d := &Deps{GithubToken: "env-token"}
	var gotCtx string
	var gotHeader string
	h := d.requireToken(func(w http.ResponseWriter, r *http.Request) {
		gotCtx, _ = r.Context().Value(tokenCtxKey{}).(string)
		gotHeader = r.Header.Get("X-GitHub-Token")
	})

	req := httptest.NewRequest(http.MethodGet, "/", nil)
	h(httptest.NewRecorder(), req)

	if gotCtx != "env-token" {
		t.Errorf("context token = %q, want env-token", gotCtx)
	}
	if gotHeader != "" {
		t.Errorf("header was mutated: %q", gotHeader)
	}
}
