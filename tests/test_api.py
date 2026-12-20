import dataclasses
import uuid
from unittest.mock import patch

import httpx
import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

from app.config import Settings
from app.github_client import GitHubClient
from app.main import create_app, get_client, require_token


def _settings(
    tmp_path,
    *,
    anthropic_key: str | None = None,
    ollama_url: str | None = None,
    ollama_model: str = "qwen2.5-coder:7b",
    github_token: str | None = None,
    **extra,
) -> Settings:
    return Settings(
        github_api_url="https://api.github.com",
        github_token=github_token,
        anthropic_api_key=anthropic_key,
        ollama_base_url=ollama_url,
        ollama_model=ollama_model,
        go_backend_url=None,
        cache_db=str(tmp_path / "cache.db"),
        cache_ttl_seconds=300,
        cors_origins=("*",),
        **extra,
    )


def _mock_github(counter: dict, token: str = "test-token") -> GitHubClient:
    def handler(request: httpx.Request) -> httpx.Response:
        counter["calls"] = counter.get("calls", 0) + 1
        path = request.url.path
        if path == "/rate_limit":
            return httpx.Response(
                200,
                json={
                    "resources": {
                        "core": {
                            "limit": 5000,
                            "remaining": 4998,
                            "used": 2,
                            "reset": 999,
                        }
                    }
                },
            )
        if path == "/users/octocat":
            return httpx.Response(
                200,
                json={
                    "login": "octocat",
                    "name": "Octo",
                    "bio": "GitHub mascot",
                    "location": "San Francisco",
                    "company": "GitHub",
                    "blog": "https://github.com/octocat",
                    "created_at": "2011-01-25T18:44:36Z",
                    "public_repos": 3,
                    "followers": 1,
                    "following": 2,
                },
            )
        if path == "/users/octocat/events/public":
            return httpx.Response(200, json=[{"type": "PushEvent"}])
        if path == "/repos/torvalds/linux/pulls" and request.url.params.get("state") == "open":
            return httpx.Response(200, json=[{"number": 1}, {"number": 2}])
        if path == "/repos/torvalds/linux/pulls/1/files":
            return httpx.Response(
                200,
                json=[
                    {"filename": "kernel/sched.c", "additions": 8, "deletions": 2},
                    {
                        "filename": "include/linux/sched.h",
                        "additions": 2,
                        "deletions": 1,
                    },
                ],
            )
        if path == "/repos/torvalds/linux/issues/5/timeline":
            return httpx.Response(
                200,
                json=[
                    {
                        "event": "cross-referenced",
                        "source": {
                            "issue": {
                                "number": 99,
                                "pull_request": {"url": "..."},
                                "repository": {"full_name": "torvalds/linux"},
                            }
                        },
                    },
                ],
            )
        if path == "/repos/torvalds/linux":
            return httpx.Response(
                200,
                json={
                    "owner": {"login": "torvalds"},
                    "name": "linux",
                    "full_name": "torvalds/linux",
                    "description": "Linux kernel source tree",
                    "stargazers_count": 185000,
                    "forks_count": 57000,
                    "open_issues_count": 400,
                    "language": "C",
                    "topics": ["kernel", "linux"],
                    "updated_at": "2026-08-01T00:00:00Z",
                },
            )
        if path == "/repos/torvalds/linux/contributors":
            return httpx.Response(
                200,
                json=[
                    {
                        "login": "torvalds",
                        "contributions": 100,
                        "avatar_url": "https://example.com/a.png",
                    }
                ],
            )
        if path == "/repos/torvalds/linux/languages":
            return httpx.Response(200, json={"C": 900000, "Makefile": 50000})
        if path == "/repos/torvalds/linux/releases/latest":
            return httpx.Response(
                200, json={"tag_name": "v6.9", "published_at": "2026-07-01T00:00:00Z"}
            )
        if path == "/repos/torvalds/linux/stats/participation":
            return httpx.Response(200, json={"all": [10] * 52})
        if path == "/repos/torvalds/linux/pulls/1":
            return httpx.Response(
                200,
                json={
                    "number": 1,
                    "title": "Fix bug",
                    "state": "open",
                    "user": {"login": "octocat"},
                    "base": {"ref": "main"},
                    "head": {"ref": "fix/bug"},
                    "additions": 10,
                    "deletions": 3,
                    "changed_files": 2,
                    "comments": 1,
                    "review_comments": 0,
                    "created_at": "2026-08-01T00:00:00Z",
                    "merged_at": None,
                },
            )
        if path == "/repos/torvalds/linux/pulls/1/reviews":
            return httpx.Response(200, json=[])
        if path == "/repos/torvalds/linux/pulls/2/reviews":
            # Reviews exist but none have submitted_at (e.g. PENDING state)
            return httpx.Response(200, json=[{"user": {"login": "reviewer"}, "state": "PENDING"}])
        if path == "/repos/torvalds/linux/pulls/1" and request.headers.get("accept", "").endswith(
            ".diff"
        ):
            return httpx.Response(200, text="diff --git a/foo.py b/foo.py\n+print('hello')\n")
        if path == "/repos/torvalds/linux/issues/5":
            return httpx.Response(
                200,
                json={
                    "number": 5,
                    "title": "Memory leak",
                    "state": "open",
                    "user": {"login": "octocat"},
                    "labels": [{"name": "bug"}],
                    "assignees": [],
                    "comments": 3,
                    "created_at": "2026-08-01T00:00:00Z",
                    "closed_at": None,
                },
            )
        if path == "/users/octocat/repos":
            if request.url.params.get("page") != "1":
                return httpx.Response(200, json=[])
            return httpx.Response(
                200,
                json=[
                    {
                        "name": "a",
                        "full_name": "octocat/a",
                        "stargazers_count": 10,
                        "forks_count": 2,
                        "language": "Python",
                        "fork": False,
                        "updated_at": "2026-08-01T00:00:00Z",
                    },
                    {
                        "name": "b",
                        "full_name": "octocat/b",
                        "stargazers_count": 5,
                        "forks_count": 0,
                        "language": "Python",
                        "fork": False,
                        "updated_at": "2026-07-01T00:00:00Z",
                    },
                    {
                        "name": "fork-of-x",
                        "full_name": "octocat/fork-of-x",
                        "stargazers_count": 3,
                        "forks_count": 1,
                        "language": "Go",
                        "fork": True,
                        "updated_at": "2026-06-01T00:00:00Z",
                    },
                    {
                        "name": "d",
                        "full_name": "octocat/d",
                        "stargazers_count": 0,
                        "forks_count": 0,
                        "language": None,
                        "fork": False,
                        "updated_at": "2026-05-01T00:00:00Z",
                    },
                ],
            )
        if path == "/orgs/acme/repos":
            if request.url.params.get("page") != "1":
                return httpx.Response(200, json=[])
            return httpx.Response(
                200,
                json=[
                    {
                        "name": "x",
                        "stargazers_count": 100,
                        "forks_count": 20,
                        "language": "Rust",
                        "fork": False,
                    },
                    {
                        "name": "y",
                        "stargazers_count": 50,
                        "forks_count": 5,
                        "language": "Rust",
                        "fork": False,
                    },
                ],
            )
        return httpx.Response(404, json={"message": "not found"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    return GitHubClient(token, client=http)


@pytest.fixture()
def client(tmp_path):
    counter: dict = {}
    app = create_app(_settings(tmp_path))

    # Override the GitHub client but keep require_token so auth is still enforced.
    def override_client(_token: str = Depends(require_token)):
        gh = _mock_github(counter, token=_token)
        try:
            yield gh
        finally:
            gh.close()

    app.dependency_overrides[get_client] = override_client
    with TestClient(app) as c:
        c.counter = counter  # type: ignore[attr-defined]
        yield c


def test_healthz_public(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


@pytest.mark.parametrize("path", ["/", "/healthz"])
def test_security_headers_present(client, path):
    r = client.get(path)
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Referrer-Policy"] == "no-referrer"
    assert r.headers["X-Frame-Options"] == "DENY"
    csp = r.headers["Content-Security-Policy-Report-Only"]
    assert "default-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "base-uri 'none'" in csp
    assert "https://avatars.githubusercontent.com" in csp


def test_response_includes_request_id_header(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.headers.get("X-Request-ID")


def test_incoming_request_id_is_echoed_back(client):
    # An incoming X-Request-ID is reused rather than replaced, so a caller
    # that already has a correlation ID keeps it end to end (Issue #164).
    r = client.get("/healthz", headers={"X-Request-ID": "test-fixed-id-123"})
    assert r.status_code == 200
    assert r.headers["X-Request-ID"] == "test-fixed-id-123"


@pytest.mark.parametrize(
    "bad",
    ["has space", "request_id=forged x", "a" * 65, "a" * 129, "bad/char"],
)
def test_invalid_incoming_request_id_is_replaced(client, bad):
    r = client.get("/healthz", headers={"X-Request-ID": bad})
    assert r.status_code == 200
    rid = r.headers["X-Request-ID"]
    assert rid != bad
    assert uuid.UUID(rid)


def test_max_length_incoming_request_id_is_kept(client):
    rid = "a" * 64
    r = client.get("/healthz", headers={"X-Request-ID": rid})
    assert r.headers["X-Request-ID"] == rid


def test_request_id_differs_across_requests_without_incoming_header(client):
    r1 = client.get("/healthz")
    r2 = client.get("/healthz")
    assert r1.headers["X-Request-ID"] != r2.headers["X-Request-ID"]


def test_requires_token(client):
    r = client.get("/api/rate-limit")
    assert r.status_code == 401


def test_rate_limit_with_token(client):
    r = client.get("/api/rate-limit", headers={"X-GitHub-Token": "abc"})
    assert r.status_code == 200
    assert r.json()["remaining"] == 4998


def test_user_activity_and_caching(client):
    h = {"X-GitHub-Token": "abc"}
    r1 = client.get("/api/users/octocat/activity", headers=h)
    assert r1.status_code == 200
    body = r1.json()
    assert body["username"] == "octocat"
    assert body["event_counts"]["PushEvent"] == 1
    assert body["cached"] is False
    calls_after_first = client.counter["calls"]

    # Second call: served from cache, no new upstream calls.
    r2 = client.get("/api/users/octocat/activity", headers=h)
    assert r2.status_code == 200
    assert r2.json()["cached"] is True
    assert client.counter["calls"] == calls_after_first


def test_unknown_user_returns_404(client):
    r = client.get("/api/users/ghost/activity", headers={"X-GitHub-Token": "abc"})
    assert r.status_code == 404


def test_user_activity_rejects_invalid_username(client):
    """Issue #151: this route bypassed the owner validation added in #129."""
    r = client.get("/api/users/-invalid/activity", headers={"X-GitHub-Token": "abc"})
    assert r.status_code == 422


# ── /api/analyze ──────────────────────────────────────────────────────────────


def test_analyze_user_url(client):
    h = {"X-GitHub-Token": "abc"}
    r = client.get("/api/analyze?url=https://github.com/octocat", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["type"] == "user"
    d = body["data"]
    assert d["username"] == "octocat"
    assert d["bio"] == "GitHub mascot"
    assert d["location"] == "San Francisco"
    assert d["created_at"] == "2011-01-25T18:44:36Z"
    assert d["repo_languages"]["Python"] == 2
    assert "Go" not in d["repo_languages"]  # fork excluded from language count
    assert d["total_stars"] == 15  # 10 + 5 + 0 (fork excluded)
    assert len(d["recent_forks"]) == 1
    assert d["recent_forks"][0]["full_name"] == "octocat/fork-of-x"
    assert d["cached"] is False


def test_analyze_repo_url(client):
    h = {"X-GitHub-Token": "abc"}
    r = client.get("/api/analyze?url=https://github.com/torvalds/linux", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["type"] == "repo"
    d = body["data"]
    assert d["full_name"] == "torvalds/linux"
    assert d["stars"] == 185000
    assert d["language"] == "C"
    assert d["contributors"][0]["username"] == "torvalds"
    assert "C" in d["languages"]
    assert d["latest_release"] == "v6.9"
    assert d["latest_release_at"] == "2026-07-01T00:00:00Z"
    assert d["commits_last_30d"] == 40
    assert d["open_pr_count"] == 2
    assert d["cached"] is False


def test_analyze_repo_caching(client):
    h = {"X-GitHub-Token": "abc"}
    client.get("/api/analyze?url=https://github.com/torvalds/linux", headers=h)
    calls_after_first = client.counter["calls"]
    r2 = client.get("/api/analyze?url=https://github.com/torvalds/linux", headers=h)
    assert r2.json()["data"]["cached"] is True
    assert client.counter["calls"] == calls_after_first


def test_analyze_cache_is_scoped_per_token(client):
    """A different token must never hit another token's cache entry for the
    same URL — otherwise a token without real access to a private repo could
    read data cached by a token that does (Issue #130)."""
    url = "https://github.com/torvalds/linux"
    r1 = client.get(f"/api/analyze?url={url}", headers={"X-GitHub-Token": "token-a"})
    calls_after_first = client.counter["calls"]
    assert r1.json()["data"]["cached"] is False

    r2 = client.get(f"/api/analyze?url={url}", headers={"X-GitHub-Token": "token-b"})
    assert r2.json()["data"]["cached"] is False
    assert client.counter["calls"] > calls_after_first  # a real fetch happened, not a cache hit

    # Same token as the first request should still hit its own cache entry.
    r3 = client.get(f"/api/analyze?url={url}", headers={"X-GitHub-Token": "token-a"})
    assert r3.json()["data"]["cached"] is True


def test_analyze_unknown_url_returns_422(client):
    h = {"X-GitHub-Token": "abc"}
    r = client.get("/api/analyze?url=https://example.com/foo", headers=h)
    assert r.status_code == 422


def test_analyze_requires_token(client):
    r = client.get("/api/analyze?url=https://github.com/octocat")
    assert r.status_code == 401


def test_analyze_pr_url(client):
    h = {"X-GitHub-Token": "abc"}
    r = client.get("/api/analyze?url=https://github.com/torvalds/linux/pull/1", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["type"] == "pr"
    d = body["data"]
    assert d["number"] == 1
    assert d["title"] == "Fix bug"
    assert d["state"] == "open"
    assert d["changed_files"] == 2
    assert len(d["changed_files_detail"]) == 2
    assert d["changed_files_detail"][0]["filename"] == "kernel/sched.c"
    assert d["review_wait_hours"] is None  # no reviews in mock
    assert d["cached"] is False


def test_analyze_pr_non_ascii_digit_number_returns_422(client):
    # Issue #160: "²" (U+00B2) is isdigit() == True but int("²") raises
    # ValueError. This must be a clean 422, not an unhandled 500.
    h = {"X-GitHub-Token": "abc"}
    r = client.get("/api/analyze?url=https://github.com/torvalds/linux/pull/²", headers=h)
    assert r.status_code == 422


def test_analyze_pr_pending_reviews_no_submitted_at(tmp_path):
    """reviews_raw が非空でも submitted_at が全件欠如していても review_wait_hours=None で返る。"""
    from app.github_client import GitHubClient

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/torvalds/linux/pulls/2":
            return httpx.Response(
                200,
                json={
                    "number": 2,
                    "title": "Pending PR",
                    "state": "open",
                    "user": {"login": "octocat"},
                    "base": {"ref": "main"},
                    "head": {"ref": "feat/x"},
                    "additions": 1,
                    "deletions": 0,
                    "changed_files": 1,
                    "comments": 0,
                    "review_comments": 0,
                    "created_at": "2026-08-01T00:00:00Z",
                    "merged_at": None,
                },
            )
        if path == "/repos/torvalds/linux/pulls/2/reviews":
            return httpx.Response(200, json=[{"user": {"login": "reviewer"}, "state": "PENDING"}])
        if path == "/repos/torvalds/linux/pulls/2/files":
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"message": "not found"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = GitHubClient("token", client=http)
    result = client.get_pr("torvalds", "linux", 2)
    assert result["review_wait_hours"] is None


def test_analyze_issue_url(client):
    h = {"X-GitHub-Token": "abc"}
    r = client.get("/api/analyze?url=https://github.com/torvalds/linux/issues/5", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["type"] == "issue"
    d = body["data"]
    assert d["number"] == 5
    assert d["title"] == "Memory leak"
    assert d["labels"] == ["bug"]
    assert d["related_prs"] == [99]
    assert d["cached"] is False


def test_get_issue_related_prs_same_repo_only():
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/torvalds/linux/issues/5":
            return httpx.Response(
                200, json={"number": 5, "title": "t", "state": "open", "labels": []}
            )
        if path == "/repos/torvalds/linux/issues/5/timeline":
            pr = {"url": "..."}
            return httpx.Response(
                200,
                json=[
                    {
                        "event": "cross-referenced",
                        "source": {
                            "issue": {
                                "number": 12,
                                "pull_request": pr,
                                "repository": {"full_name": "Torvalds/Linux"},
                            }
                        },
                    },
                    {
                        "event": "cross-referenced",
                        "source": {
                            "issue": {
                                "number": 13,
                                "pull_request": pr,
                                "repository": {"full_name": "other/repo"},
                            }
                        },
                    },
                    {"event": "cross-referenced", "source": None},
                    {"event": "cross-referenced", "source": {"issue": None}},
                ],
            )
        return httpx.Response(404, json={"message": "not found"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    result = GitHubClient("token", client=http).get_issue("torvalds", "linux", 5)
    assert result["related_prs"] == [12]


# ── Issue #153: degraded sub-fetches are marked partial and never cached ────


def _app_with_handler(tmp_path, handler):
    app = create_app(_settings(tmp_path))
    http = httpx.Client(transport=httpx.MockTransport(handler))

    def override_client(_token: str = Depends(require_token)):
        gh = GitHubClient(_token, client=http)
        try:
            yield gh
        finally:
            gh.close()

    app.dependency_overrides[get_client] = override_client
    return app


def test_user_activity_partial_when_repos_fetch_fails_and_not_cached(tmp_path):
    """A failed repos-pagination sub-fetch must mark the activity partial and
    must not be served back from cache on the next request (Issue #153)."""
    calls = {"repos": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/users/octocat":
            return httpx.Response(
                200,
                json={
                    "login": "octocat",
                    "public_repos": 3,
                    "followers": 1,
                    "following": 2,
                },
            )
        if path == "/users/octocat/events/public":
            return httpx.Response(200, json=[{"type": "PushEvent"}])
        if path == "/users/octocat/repos":
            calls["repos"] += 1
            return httpx.Response(503, json={"message": "rate limited"})
        return httpx.Response(404, json={"message": "not found"})

    app = _app_with_handler(tmp_path, handler)
    with TestClient(app) as client:
        h = {"X-GitHub-Token": "abc"}
        r1 = client.get("/api/users/octocat/activity", headers=h)
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["partial"] is True
        assert body1["cached"] is False
        assert body1["total_stars"] == 0

        # A partial result must not have been cached: the next request
        # re-fetches (and hits the failing repos endpoint again) instead of
        # silently serving the degraded result forever within the TTL.
        r2 = client.get("/api/users/octocat/activity", headers=h)
        assert r2.status_code == 200
        body2 = r2.json()
        assert body2["cached"] is False
        assert body2["partial"] is True
        assert calls["repos"] == 2


def test_analyze_pr_partial_when_reviews_fetch_fails_not_cached(tmp_path):
    calls = {"reviews": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/torvalds/linux/pulls/1":
            return httpx.Response(
                200,
                json={
                    "number": 1,
                    "title": "Fix bug",
                    "state": "open",
                    "user": {"login": "octocat"},
                    "base": {"ref": "main"},
                    "head": {"ref": "fix/bug"},
                    "additions": 10,
                    "deletions": 3,
                    "changed_files": 2,
                    "comments": 1,
                    "review_comments": 0,
                    "created_at": "2026-08-01T00:00:00Z",
                    "merged_at": None,
                },
            )
        if path == "/repos/torvalds/linux/pulls/1/reviews":
            calls["reviews"] += 1
            return httpx.Response(503, json={"message": "rate limited"})
        if path == "/repos/torvalds/linux/pulls/1/files":
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"message": "not found"})

    app = _app_with_handler(tmp_path, handler)
    with TestClient(app) as client:
        h = {"X-GitHub-Token": "abc"}
        url = "https://github.com/torvalds/linux/pull/1"
        r1 = client.get(f"/api/analyze?url={url}", headers=h)
        assert r1.status_code == 200
        d1 = r1.json()["data"]
        assert d1["partial"] is True
        assert d1["cached"] is False

        r2 = client.get(f"/api/analyze?url={url}", headers=h)
        d2 = r2.json()["data"]
        assert d2["cached"] is False
        assert d2["partial"] is True
        assert calls["reviews"] == 2


def test_analyze_issue_partial_when_timeline_fetch_fails_not_cached(tmp_path):
    calls = {"timeline": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/torvalds/linux/issues/5":
            return httpx.Response(
                200,
                json={
                    "number": 5,
                    "title": "Memory leak",
                    "state": "open",
                    "user": {"login": "octocat"},
                    "labels": [],
                    "assignees": [],
                    "comments": 3,
                    "created_at": "2026-08-01T00:00:00Z",
                    "closed_at": None,
                },
            )
        if path == "/repos/torvalds/linux/issues/5/timeline":
            calls["timeline"] += 1
            return httpx.Response(503, json={"message": "rate limited"})
        return httpx.Response(404, json={"message": "not found"})

    app = _app_with_handler(tmp_path, handler)
    with TestClient(app) as client:
        h = {"X-GitHub-Token": "abc"}
        url = "https://github.com/torvalds/linux/issues/5"
        r1 = client.get(f"/api/analyze?url={url}", headers=h)
        assert r1.status_code == 200
        d1 = r1.json()["data"]
        assert d1["partial"] is True
        assert d1["cached"] is False

        r2 = client.get(f"/api/analyze?url={url}", headers=h)
        d2 = r2.json()["data"]
        assert d2["cached"] is False
        assert d2["partial"] is True
        assert calls["timeline"] == 2


# ── /api/summary (Issue #76) ─────────────────────────────────────────────────


def test_summary_user_aggregates_all_repos(client):
    h = {"X-GitHub-Token": "abc"}
    r = client.get("/api/summary?url=https://github.com/octocat", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["owner"] == "octocat"
    assert body["owner_type"] == "user"
    assert body["repo_count"] == 4
    assert body["total_stars"] == 18
    assert body["total_forks"] == 3
    assert body["language_distribution"] == {"Python": 2, "Go": 1}
    assert body["forks_excluded"] is False
    assert body["truncated"] is False
    assert body["cached"] is False


def test_summary_user_exclude_forks(client):
    h = {"X-GitHub-Token": "abc"}
    r = client.get("/api/summary?url=https://github.com/octocat&exclude_forks=true", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["repo_count"] == 3  # forked repo "c" dropped
    assert body["total_stars"] == 15
    assert body["total_forks"] == 2
    assert body["language_distribution"] == {"Python": 2}
    assert body["forks_excluded"] is True


def test_summary_org_url(client):
    h = {"X-GitHub-Token": "abc"}
    r = client.get("/api/summary?url=https://github.com/orgs/acme", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["owner"] == "acme"
    assert body["owner_type"] == "org"
    assert body["repo_count"] == 2
    assert body["total_stars"] == 150
    assert body["language_distribution"] == {"Rust": 2}


def test_summary_caching_keyed_by_exclude_forks(client):
    h = {"X-GitHub-Token": "abc"}
    client.get("/api/summary?url=https://github.com/octocat", headers=h)
    calls_after_first = client.counter["calls"]

    # Same key → cache hit, no new upstream calls.
    r2 = client.get("/api/summary?url=https://github.com/octocat", headers=h)
    assert r2.json()["cached"] is True
    assert client.counter["calls"] == calls_after_first

    # Different exclude_forks → distinct cache key, upstream refetched.
    r3 = client.get("/api/summary?url=https://github.com/octocat&exclude_forks=true", headers=h)
    assert r3.json()["cached"] is False
    assert client.counter["calls"] > calls_after_first


def test_summary_repo_url_returns_422(client):
    h = {"X-GitHub-Token": "abc"}
    r = client.get("/api/summary?url=https://github.com/torvalds/linux", headers=h)
    assert r.status_code == 422


def test_summary_requires_token(client):
    r = client.get("/api/summary?url=https://github.com/octocat")
    assert r.status_code == 401


# ── /api/review ───────────────────────────────────────────────────────────────


@pytest.fixture()
def review_client(tmp_path):
    counter: dict = {}
    app = create_app(_settings(tmp_path, anthropic_key="test-anthropic-key"))

    def override_client(_token: str = Depends(require_token)):
        gh = _mock_github(counter, token=_token)
        try:
            yield gh
        finally:
            gh.close()

    app.dependency_overrides[get_client] = override_client
    with TestClient(app) as c:
        c.counter = counter  # type: ignore[attr-defined]
        yield c


def test_review_pr_url(review_client):
    h = {"X-GitHub-Token": "abc"}
    with patch(
        "app.main.review_diff",
        return_value="## Summary\nLooks good.\n## Verdict\n✅ **Looks good**",
    ) as mock_rd:
        r = review_client.get("/api/review?url=https://github.com/torvalds/linux/pull/1", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["pr_number"] == 1
    assert body["pr_title"] == "Fix bug"
    assert "Looks good" in body["markdown"]
    assert body["cached"] is False
    mock_rd.assert_called_once()


def test_review_caching(review_client):
    h = {"X-GitHub-Token": "abc"}
    with patch("app.main.review_diff", return_value="## Summary\nOK.") as mock_rd:
        review_client.get("/api/review?url=https://github.com/torvalds/linux/pull/1", headers=h)
        r2 = review_client.get(
            "/api/review?url=https://github.com/torvalds/linux/pull/1", headers=h
        )
    assert r2.json()["cached"] is True
    mock_rd.assert_called_once()  # only called once due to cache


def test_review_requires_pr_url(review_client):
    h = {"X-GitHub-Token": "abc"}
    r = review_client.get("/api/review?url=https://github.com/torvalds/linux", headers=h)
    assert r.status_code == 422


def test_review_unavailable_without_any_key(tmp_path):
    app = create_app(_settings(tmp_path, anthropic_key=None, ollama_url=None))
    counter: dict = {}

    def override_client(_token: str = Depends(require_token)):
        gh = _mock_github(counter, token=_token)
        try:
            yield gh
        finally:
            gh.close()

    app.dependency_overrides[get_client] = override_client
    with TestClient(app) as c:
        r = c.get(
            "/api/review?url=https://github.com/torvalds/linux/pull/1",
            headers={"X-GitHub-Token": "abc"},
        )
    assert r.status_code == 503


def test_review_ollama_fallback(tmp_path):
    app = create_app(_settings(tmp_path, anthropic_key=None, ollama_url="http://localhost:11434"))
    counter: dict = {}

    def override_client(_token: str = Depends(require_token)):
        gh = _mock_github(counter, token=_token)
        try:
            yield gh
        finally:
            gh.close()

    app.dependency_overrides[get_client] = override_client
    with (
        TestClient(app) as c,
        patch("app.main.review_diff_ollama", return_value="## Summary\nOllama review.") as mock_ol,
    ):
        r = c.get(
            "/api/review?url=https://github.com/torvalds/linux/pull/1",
            headers={"X-GitHub-Token": "abc"},
        )
    assert r.status_code == 200
    assert r.json()["markdown"] == "## Summary\nOllama review."
    mock_ol.assert_called_once()


def test_review_does_not_fetch_reviews_or_files(tmp_path):
    """/api/review should fetch the PR title with a single call, not full
    get_pr() (which additionally fans out to /reviews and /files)."""
    app = create_app(_settings(tmp_path, anthropic_key="test-anthropic-key"))
    paths_hit: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths_hit.append(request.url.path)
        path = request.url.path
        if path == "/repos/torvalds/linux/pulls/1":
            return httpx.Response(200, json={"title": "Fix bug"})
        raise AssertionError(f"unexpected request: {path}")

    def override_client(_token: str = Depends(require_token)):
        gh = GitHubClient("abc", client=httpx.Client(transport=httpx.MockTransport(handler)))
        try:
            yield gh
        finally:
            gh.close()

    app.dependency_overrides[get_client] = override_client
    with TestClient(app) as c, patch("app.main.review_diff", return_value="## Summary\nOK."):
        r = c.get(
            "/api/review?url=https://github.com/torvalds/linux/pull/1",
            headers={"X-GitHub-Token": "abc"},
        )
    assert r.status_code == 200
    assert r.json()["pr_title"] == "Fix bug"
    assert "/repos/torvalds/linux/pulls/1/reviews" not in paths_hit
    assert "/repos/torvalds/linux/pulls/1/files" not in paths_hit


def test_review_ollama_connect_error_returns_502(tmp_path):
    app = create_app(_settings(tmp_path, anthropic_key=None, ollama_url="http://localhost:11434"))
    counter: dict = {}

    def override_client(_token: str = Depends(require_token)):
        gh = _mock_github(counter, token=_token)
        try:
            yield gh
        finally:
            gh.close()

    app.dependency_overrides[get_client] = override_client
    with (
        TestClient(app) as c,
        patch(
            "app.main.review_diff_ollama",
            side_effect=RuntimeError("Cannot connect to Ollama at http://localhost:11434."),
        ),
    ):
        r = c.get(
            "/api/review?url=https://github.com/torvalds/linux/pull/1",
            headers={"X-GitHub-Token": "abc"},
        )
    assert r.status_code == 502
    assert "Cannot connect" in r.json()["detail"]


def test_benchmark_user(client):
    h = {"X-GitHub-Token": "abc"}
    r = client.get("/api/benchmark?url=https://github.com/octocat", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["type"] == "user"
    assert isinstance(body["python_ms"], float)
    assert body["go_ms"] is None
    assert body["go_available"] is False


def test_benchmark_repo(client):
    h = {"X-GitHub-Token": "abc"}
    r = client.get("/api/benchmark?url=https://github.com/torvalds/linux", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["type"] == "repo"
    assert isinstance(body["python_ms"], float)
    assert body["python_ms"] >= 0


def _benchmark_with_go_failure(tmp_path, exc):
    secret_url = "http://internal-go.secret.example:9999"
    counter: dict = {}
    app = create_app(dataclasses.replace(_settings(tmp_path), go_backend_url=secret_url))

    def override_client(_token: str = Depends(require_token)):
        gh = _mock_github(counter, token=_token)
        try:
            yield gh
        finally:
            gh.close()

    app.dependency_overrides[get_client] = override_client
    with TestClient(app) as c, patch("httpx.get", side_effect=exc):
        r = c.get(
            "/api/benchmark?url=https://github.com/octocat",
            headers={"X-GitHub-Token": "abc"},
        )
    return r, secret_url


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (
            httpx.ConnectError("conn refused http://internal-go.secret.example:9999/api"),
            "connect_error",
        ),
        (httpx.ReadTimeout("timed out http://internal-go.secret.example:9999/api"), "timeout"),
        (RuntimeError("boom http://internal-go.secret.example:9999"), "error"),
    ],
)
def test_benchmark_go_error_is_short_class_without_url(tmp_path, exc, expected):
    r, secret_url = _benchmark_with_go_failure(tmp_path, exc)
    assert r.status_code == 200
    body = r.json()
    assert body["go_error"] == expected
    assert "secret" not in r.text
    assert secret_url not in r.text


def test_benchmark_go_error_http_status(tmp_path):
    req = httpx.Request("GET", "http://internal-go.secret.example:9999/api/analyze")
    resp = httpx.Response(502, request=req)
    exc = httpx.HTTPStatusError("bad gateway", request=req, response=resp)
    r, _ = _benchmark_with_go_failure(tmp_path, exc)
    assert r.json()["go_error"] == "http_502"
    assert "secret" not in r.text


def _benchmark_with_go_response(tmp_path, payload):
    counter: dict = {}
    app = create_app(dataclasses.replace(_settings(tmp_path), go_backend_url="http://go.test"))

    def override_client(_token: str = Depends(require_token)):
        gh = _mock_github(counter, token=_token)
        try:
            yield gh
        finally:
            gh.close()

    app.dependency_overrides[get_client] = override_client
    req = httpx.Request("GET", "http://go.test/api/analyze")
    resp = httpx.Response(200, json=payload, request=req)
    with TestClient(app) as c, patch("httpx.get", return_value=resp) as mget:
        r = c.get(
            "/api/benchmark?url=https://github.com/octocat",
            headers={"X-GitHub-Token": "abc"},
        )
    return r, mget


def test_benchmark_asks_go_to_skip_cache_and_states_basis(tmp_path):
    r, mget = _benchmark_with_go_response(
        tmp_path, {"type": "user", "url": "u", "data": {"cached": False}}
    )
    assert mget.call_args.kwargs["params"]["nocache"] == "1"
    body = r.json()
    assert body["go_ms"] is not None
    assert body["go_error"] is None
    assert "uncached" in body["python_basis"]
    assert "round trip" in body["go_basis"]


def test_benchmark_discards_go_timing_served_from_cache(tmp_path):
    r, _ = _benchmark_with_go_response(
        tmp_path, {"type": "user", "url": "u", "data": {"cached": True}}
    )
    body = r.json()
    assert body["go_ms"] is None
    assert body["speedup"] is None
    assert body["go_error"] == "cached"


def test_benchmark_unsupported_url(client):
    h = {"X-GitHub-Token": "abc"}
    r = client.get("/api/benchmark?url=https://example.com/foo", headers=h)
    assert r.status_code == 422


def test_config_no_go_backend(tmp_path):
    settings = _settings(tmp_path)
    app = create_app(settings)
    c = TestClient(app)
    r = c.get("/api/config")
    assert r.status_code == 200
    assert r.json() == {"go_backend_url": None}


def test_config_with_go_backend(tmp_path):
    import dataclasses

    base = _settings(tmp_path)
    settings = dataclasses.replace(base, go_backend_url="http://localhost:8080")
    app = create_app(settings)
    c = TestClient(app)
    r = c.get("/api/config")
    assert r.status_code == 200
    assert r.json() == {"go_backend_url": "http://localhost:8080"}


def _forbidden_client(tmp_path, response_headers: dict[str, str]):
    """Build a TestClient whose GitHub calls all return a 403 with the given
    response headers, to exercise the 403 vs 429 remap logic."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={"message": "rate limit exceeded"},
            headers=response_headers,
        )

    app = create_app(_settings(tmp_path))

    def override_client(_token: str = Depends(require_token)):
        transport = httpx.MockTransport(handler)
        gh = GitHubClient(_token, client=httpx.Client(transport=transport))
        try:
            yield gh
        finally:
            gh.close()

    app.dependency_overrides[get_client] = override_client
    return TestClient(app)


def test_403_with_rate_limit_exhausted_header_becomes_429(tmp_path):
    c = _forbidden_client(tmp_path, {"X-RateLimit-Remaining": "0"})
    r = c.get("/api/rate-limit", headers={"X-GitHub-Token": "abc"})
    assert r.status_code == 429


def test_403_with_retry_after_header_becomes_429(tmp_path):
    c = _forbidden_client(tmp_path, {"Retry-After": "30"})
    r = c.get("/api/rate-limit", headers={"X-GitHub-Token": "abc"})
    assert r.status_code == 429


def test_403_without_rate_limit_headers_stays_403(tmp_path):
    """A permissions/SAML-enforcement 403 has no rate-limit signal and must
    NOT be remapped to 429."""
    c = _forbidden_client(tmp_path, {})
    r = c.get("/api/rate-limit", headers={"X-GitHub-Token": "abc"})
    assert r.status_code == 403


def test_403_with_nonzero_remaining_stays_403(tmp_path):
    c = _forbidden_client(tmp_path, {"X-RateLimit-Remaining": "10"})
    r = c.get("/api/rate-limit", headers={"X-GitHub-Token": "abc"})
    assert r.status_code == 403


# ── REQUIRE_CLIENT_TOKEN / review rate limit (Issue #158) ─────────────────────

_REVIEW_URL = "/api/review?url=https://github.com/torvalds/linux/pull/1"


def test_server_token_fallback_is_default(tmp_path):
    settings = _settings(tmp_path, github_token="server-token")
    assert require_token(None, settings) == "server-token"


def test_require_client_token_disables_fallback(tmp_path):
    app = create_app(_settings(tmp_path, github_token="server-token", require_client_token=True))
    with TestClient(app) as c:
        assert c.get("/api/rate-limit").status_code == 401
        assert c.get(_REVIEW_URL).status_code == 401


def test_require_client_token_accepts_header(tmp_path):
    app = create_app(_settings(tmp_path, github_token="server-token", require_client_token=True))

    def override_client(_token: str = Depends(require_token)):
        gh = _mock_github({}, token=_token)
        try:
            yield gh
        finally:
            gh.close()

    app.dependency_overrides[get_client] = override_client
    with TestClient(app) as c:
        assert c.get("/api/rate-limit", headers={"X-GitHub-Token": "abc"}).status_code == 200


def test_review_rate_limited_per_ip(tmp_path):
    app = create_app(_settings(tmp_path, anthropic_key="k", review_rate_limit_per_min=2))

    def override_client(_token: str = Depends(require_token)):
        gh = _mock_github({}, token=_token)
        try:
            yield gh
        finally:
            gh.close()

    app.dependency_overrides[get_client] = override_client
    h = {"X-GitHub-Token": "abc"}
    with TestClient(app) as c, patch("app.main.review_diff", return_value="## Verdict\nok"):
        assert c.get(_REVIEW_URL, headers=h).status_code == 200
        assert c.get(_REVIEW_URL, headers=h).status_code == 200
        r = c.get(_REVIEW_URL, headers=h)
        assert r.status_code == 429
        assert "Retry-After" in r.headers
        # other endpoints are not limited
        assert c.get("/api/rate-limit", headers=h).status_code == 200


def test_review_rate_limit_zero_disables(tmp_path):
    app = create_app(_settings(tmp_path, anthropic_key="k", review_rate_limit_per_min=0))
    with TestClient(app) as c:
        for _ in range(3):
            assert c.get(_REVIEW_URL).status_code != 429


_BENCH_URL = "/api/benchmark?url=https://github.com/torvalds/linux"


def test_benchmark_rate_limited_per_ip(tmp_path):
    app = create_app(_settings(tmp_path, benchmark_rate_limit_per_min=2))

    def override_client(_token: str = Depends(require_token)):
        gh = _mock_github({}, token=_token)
        try:
            yield gh
        finally:
            gh.close()

    app.dependency_overrides[get_client] = override_client
    h = {"X-GitHub-Token": "abc"}
    with TestClient(app) as c:
        assert c.get(_BENCH_URL, headers=h).status_code == 200
        assert c.get(_BENCH_URL, headers=h).status_code == 200
        r = c.get(_BENCH_URL, headers=h)
        assert r.status_code == 429
        assert "Retry-After" in r.headers
        # other endpoints are not limited
        assert c.get("/api/rate-limit", headers=h).status_code == 200


def test_benchmark_rate_limit_zero_disables(tmp_path):
    app = create_app(_settings(tmp_path, benchmark_rate_limit_per_min=0))
    with TestClient(app) as c:
        for _ in range(3):
            assert c.get(_BENCH_URL).status_code != 429
