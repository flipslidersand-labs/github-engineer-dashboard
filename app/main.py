"""FastAPI application — Phase 1 dashboard API.

Endpoints:
  GET /healthz                         — liveness (public)
  GET /api/rate-limit                  — current GitHub rate limit (Issue #1)
  GET /api/users/{username}/activity   — profile + recent event summary (cached)
  GET /api/summary                     — cross-repo aggregate for a user/org (Issue #76)

Authentication: every /api route requires a GitHub token, supplied via the
`X-GitHub-Token` header or the server-wide `GITHUB_TOKEN` env var. Requiring a
token both unlocks the 5000 req/h authenticated limit and gates access
(Issue #1).
"""

from __future__ import annotations

import contextvars
import logging
import os
import pathlib
import re
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .cache import SQLiteCache
from .config import Settings
from .github_client import GitHubClient, GitHubError
from .models import (
    AnalyzeResult,
    AppConfig,
    BenchmarkResult,
    CrossRepoSummary,
    Health,
    IssueInfo,
    PRInfo,
    RateLimit,
    RepoInfo,
    ReviewResult,
    UserActivity,
)
from .reviewer import review_diff, review_diff_ollama
from .url_parser import UrlType, is_valid_owner, parse_github_url

_STATIC_DIR = pathlib.Path(__file__).parent / "static"
logger = logging.getLogger(__name__)

# Per-request ID, set by the request-id middleware below and readable from
# anywhere in the request's call chain (including sync route handlers, which
# FastAPI runs in a worker thread — anyio propagates the current contextvars
# context into that thread) so it can be attached to log records or forwarded
# to the Go backend (Issue #164).
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")

request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "request_id", default=None
)


class _RequestIdLogFilter(logging.Filter):
    """Injects the current request's ID into every log record, if any."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get() or "-"
        return True


def _configure_logging() -> None:
    """Configure the root logger so module-level `logger.info/warning(...)`
    calls actually surface (previously dropped by the default WARNING root
    level, since nothing ever called basicConfig/dictConfig — Issue #164).

    Level is driven by the LOG_LEVEL env var (default INFO). Safe to call
    more than once (e.g. create_app() invoked repeatedly in tests): it only
    attaches a handler the first time.
    """
    root = logging.getLogger()
    if any(getattr(h, "_gh_dashboard_request_id_handler", False) for h in root.handlers):
        return

    level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)

    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s [%(name)s] [request_id=%(request_id)s] %(message)s"
        )
    )
    handler.addFilter(_RequestIdLogFilter())
    handler._gh_dashboard_request_id_handler = True  # marker to avoid duplicates

    root.addHandler(handler)
    root.setLevel(level)


def _is_rate_limit_exhausted(headers) -> bool:
    """True when response headers indicate real rate-limit exhaustion.

    GitHub signals this via X-RateLimit-Remaining: 0 (or, for secondary rate
    limits, a Retry-After header) — not merely by returning a 403.
    """
    if headers is None:
        return False
    return headers.get("X-RateLimit-Remaining") == "0" or headers.get("Retry-After") is not None


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = app.state.settings
    app.state.cache = SQLiteCache(settings.cache_db, settings.cache_ttl_seconds)
    # Shared across all requests so GitHubClient reuses connections (keep-alive)
    # instead of a fresh TCP/TLS handshake to api.github.com per request.
    # follow_redirects: a renamed/transferred repo 301s; without this the
    # redirect isn't followed and _get sees the (often empty-bodied) 301
    # response itself as a "success" (< 400) — see Issue #157.
    app.state.http_client = httpx.Client(timeout=10.0, follow_redirects=True)
    try:
        yield
    finally:
        app.state.cache.close()
        app.state.http_client.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    _configure_logging()
    settings = settings or Settings.from_env()
    app = FastAPI(title="github-engineer-dashboard", version=__version__, lifespan=lifespan)
    app.state.settings = settings

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_methods=["GET"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def _request_id_middleware(request: Request, call_next):
        # Echo an incoming X-Request-ID rather than replace it, so a caller
        # that already has a correlation ID (e.g. a proxy, or the browser
        # replaying a previous request) keeps using it end to end; otherwise
        # generate a fresh one. Always present on the response (Issue #164).
        # Only a well-formed value is adopted: it lands in log lines, the
        # response header and the Go backend call, so anything else (spaces,
        # "request_id=" forgery, very long values) is replaced (Issue #236).
        incoming = request.headers.get("X-Request-ID")
        if incoming and _REQUEST_ID_RE.fullmatch(incoming):
            request_id = incoming
        else:
            request_id = str(uuid.uuid4())
        token = request_id_var.set(request_id)
        try:
            response = await call_next(request)
        finally:
            request_id_var.reset(token)
        response.headers["X-Request-ID"] = request_id
        return response

    csp_sources = ["'self'"]
    if settings.go_backend_url:
        csp_sources.append(settings.go_backend_url)
    # Report-only first: index.html still uses inline script/style, which this
    # policy would block if enforced (Issue #242).
    csp = (
        "default-src 'self'; img-src 'self' https://avatars.githubusercontent.com; "
        f"connect-src {' '.join(csp_sources)}; frame-ancestors 'none'; base-uri 'none'"
    )

    @app.middleware("http")
    async def _security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy-Report-Only"] = csp
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.exception_handler(GitHubError)
    async def _github_error(_req: Request, exc: GitHubError) -> JSONResponse:
        # Only remap 403 -> 429 when GitHub actually signals rate-limit
        # exhaustion (X-RateLimit-Remaining: 0, or a Retry-After hint). A
        # permissions/SAML-enforcement 403 is unrelated to rate limiting and
        # must stay a 403, not masquerade as "rate limit exceeded".
        status = exc.status_code
        if status == 403 and _is_rate_limit_exhausted(exc.headers):
            status = 429
        return JSONResponse(status_code=status, content={"error": exc.message})

    _register_routes(app)
    if _STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")
    return app


# ── dependencies (overridable in tests) ──────────────────────────────────────


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_cache(request: Request) -> SQLiteCache:
    return request.app.state.cache


def require_token(
    x_github_token: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> str:
    token = x_github_token or (None if settings.require_client_token else settings.github_token)
    if not token:
        raise HTTPException(
            status_code=401,
            detail="GitHub token required. Provide the 'X-GitHub-Token' header.",
        )
    return token


_REVIEW_LOCK = threading.Lock()


def _rate_limit(request: Request, limit: int, bucket: str, detail: str) -> None:
    """Per-client-IP sliding window (60s), one independent bucket per route.

    Keyed on the socket peer address; X-Forwarded-For is deliberately not trusted
    (spoofable). Behind a reverse proxy all clients share the proxy's bucket.
    """
    if limit <= 0:
        return
    now = time.monotonic()
    ip = request.client.host if request.client else "unknown"
    with _REVIEW_LOCK:
        hits = request.app.state.__dict__.setdefault(bucket, {})
        for k in [k for k, v in hits.items() if not v or now - v[-1] >= 60]:
            del hits[k]  # bound memory: drop idle IPs
        recent = [t for t in hits.get(ip, []) if now - t < 60]
        if len(recent) >= limit:
            retry = max(1, int(60 - (now - recent[0])) + 1)
            raise HTTPException(
                status_code=429,
                detail=detail,
                headers={"Retry-After": str(retry)},
            )
        recent.append(now)
        hits[ip] = recent


def review_rate_limit(request: Request, settings: Settings = Depends(get_settings)) -> None:
    """Limit for the paid-LLM /api/review route."""
    _rate_limit(
        request,
        settings.review_rate_limit_per_min,
        "review_hits",
        "AI review rate limit exceeded. Try again later.",
    )


def benchmark_rate_limit(request: Request, settings: Settings = Depends(get_settings)) -> None:
    """Limit for the uncached, upstream-heavy /api/benchmark route."""
    _rate_limit(
        request,
        settings.benchmark_rate_limit_per_min,
        "benchmark_hits",
        "Benchmark rate limit exceeded. Try again later.",
    )


def get_client(
    request: Request,
    token: str = Depends(require_token),
    settings: Settings = Depends(get_settings),
) -> Iterator[GitHubClient]:
    # Reuses the process-wide http_client (see lifespan) for connection
    # pooling; GitHubClient.close() is a no-op when the client is injected.
    client = GitHubClient(token, settings.github_api_url, client=request.app.state.http_client)
    try:
        yield client
    finally:
        client.close()


# ── helpers ──────────────────────────────────────────────────────────────────


def _cache_fetch(cache, key: str, fetch_fn, model):
    """Return model from cache, or call fetch_fn(), store, and return fresh.

    Concurrent misses for the same key serialize on a per-key lock so
    fetch_fn runs once, not once per simultaneous request.
    """
    cached_data = cache.get(key)
    if cached_data is not None:
        return model(**{**cached_data, "cached": True})
    with cache.lock_for(key):
        cached_data = cache.get(key)
        if cached_data is not None:
            return model(**{**cached_data, "cached": True})
        raw = fetch_fn()
        result = model(**{**raw, "cached": False})
        if not raw.get("partial"):
            cache.set(key, raw)
        return result


# ── routes ────────────────────────────────────────────────────────────────────


def _register_routes(app: FastAPI) -> None:
    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(_STATIC_DIR / "index.html")

    @app.get("/healthz", response_model=Health, tags=["meta"])
    def healthz() -> Health:
        return Health(status="ok", version=__version__)

    @app.get("/api/config", response_model=AppConfig, tags=["meta"])
    def config(settings: Settings = Depends(get_settings)) -> AppConfig:
        return AppConfig(go_backend_url=settings.go_backend_url)

    @app.get("/api/rate-limit", response_model=RateLimit, tags=["github"])
    def rate_limit(client: GitHubClient = Depends(get_client)) -> RateLimit:
        # Never cached: the whole point is to show live remaining quota.
        core = client.get_rate_limit()
        return RateLimit(**core)

    @app.get(
        "/api/users/{username}/activity",
        response_model=UserActivity,
        tags=["github"],
    )
    def user_activity(
        username: str,
        client: GitHubClient = Depends(get_client),
        cache: SQLiteCache = Depends(get_cache),
    ) -> UserActivity:
        if not is_valid_owner(username):
            raise HTTPException(status_code=422, detail="Invalid GitHub username.")
        return _cache_fetch(
            cache,
            f"{client.token_fingerprint}:activity:{username.lower()}",
            lambda: client.get_user_activity(username),
            UserActivity,
        )

    @app.get("/api/summary", response_model=CrossRepoSummary, tags=["github"])
    def summary(
        url: str,
        exclude_forks: bool = False,
        client: GitHubClient = Depends(get_client),
        cache: SQLiteCache = Depends(get_cache),
    ) -> CrossRepoSummary:
        parsed = parse_github_url(url)

        if parsed.type == UrlType.USER:
            owner = parsed.params["username"]
            owner_key = f"user:{owner.lower()}"
        elif parsed.type == UrlType.ORG:
            owner = parsed.params["org"]
            owner_key = f"org:{owner.lower()}"
        else:
            raise HTTPException(
                status_code=422,
                detail="Summary requires a GitHub user or organization URL.",
            )

        key = f"{client.token_fingerprint}:summary:{owner_key}:forks={int(exclude_forks)}"
        if parsed.type == UrlType.USER:
            return _cache_fetch(
                cache,
                key,
                lambda: client.get_user_repos_summary(owner, exclude_forks=exclude_forks),
                CrossRepoSummary,
            )
        return _cache_fetch(
            cache,
            key,
            lambda: client.get_org_repos_summary(owner, exclude_forks=exclude_forks),
            CrossRepoSummary,
        )

    @app.get("/api/analyze", response_model=AnalyzeResult, tags=["github"])
    def analyze(
        url: str,
        client: GitHubClient = Depends(get_client),
        cache: SQLiteCache = Depends(get_cache),
    ) -> AnalyzeResult:
        parsed = parse_github_url(url)

        if parsed.type == UrlType.USER:
            username = parsed.params["username"]
            data = _cache_fetch(
                cache,
                f"{client.token_fingerprint}:activity:{username.lower()}",
                lambda: client.get_user_activity(username),
                UserActivity,
            )
            return AnalyzeResult(type="user", url=url, data=data)

        if parsed.type == UrlType.REPO:
            username = parsed.params["username"]
            repo = parsed.params["repo"]
            data = _cache_fetch(
                cache,
                f"{client.token_fingerprint}:repo:{username.lower()}/{repo.lower()}",
                lambda: client.get_repo(username, repo),
                RepoInfo,
            )
            return AnalyzeResult(type="repo", url=url, data=data)

        if parsed.type == UrlType.PR:
            username = parsed.params["username"]
            repo = parsed.params["repo"]
            number = int(parsed.params["number"])
            data = _cache_fetch(
                cache,
                f"{client.token_fingerprint}:pr:{username.lower()}/{repo.lower()}/{number}",
                lambda: client.get_pr(username, repo, number),
                PRInfo,
            )
            return AnalyzeResult(type="pr", url=url, data=data)

        if parsed.type == UrlType.ISSUE:
            username = parsed.params["username"]
            repo = parsed.params["repo"]
            number = int(parsed.params["number"])
            data = _cache_fetch(
                cache,
                f"{client.token_fingerprint}:issue:{username.lower()}/{repo.lower()}/{number}",
                lambda: client.get_issue(username, repo, number),
                IssueInfo,
            )
            return AnalyzeResult(type="issue", url=url, data=data)

        raise HTTPException(
            status_code=422,
            detail="Unsupported URL. Provide a GitHub user, repository, PR, or issue URL.",
        )

    @app.get(
        "/api/review",
        response_model=ReviewResult,
        tags=["github"],
        dependencies=[Depends(review_rate_limit)],
    )
    def ai_review(
        url: str,
        client: GitHubClient = Depends(get_client),
        cache: SQLiteCache = Depends(get_cache),
        settings: Settings = Depends(get_settings),
    ) -> ReviewResult:
        if not settings.anthropic_api_key and not settings.ollama_base_url:
            raise HTTPException(
                status_code=503,
                detail="AI review unavailable: set ANTHROPIC_API_KEY or OLLAMA_BASE_URL.",
            )

        parsed = parse_github_url(url)
        if parsed.type != UrlType.PR:
            raise HTTPException(status_code=422, detail="AI review requires a PR URL.")

        username = parsed.params["username"]
        repo = parsed.params["repo"]
        number = int(parsed.params["number"])

        cache_key = f"{client.token_fingerprint}:review:{username.lower()}/{repo.lower()}/{number}"
        cached = cache.get(cache_key)
        if cached is not None:
            return ReviewResult(**{**cached, "cached": True})

        # Serialize concurrent misses for the same PR: the review call is a
        # paid LLM request, so two simultaneous requests for the same PR must
        # not trigger two of them.
        with cache.lock_for(cache_key):
            cached = cache.get(cache_key)
            if cached is not None:
                return ReviewResult(**{**cached, "cached": True})

            pr_title = client.get_pr_title(username, repo, number)
            diff = client.get_pr_diff(username, repo, number)
            try:
                if settings.anthropic_api_key:
                    markdown = review_diff(diff, settings.anthropic_api_key)
                else:
                    markdown = review_diff_ollama(
                        diff, settings.ollama_base_url, settings.ollama_model
                    )
            except RuntimeError as exc:
                raise HTTPException(status_code=502, detail=str(exc))

            raw = {
                "url": url,
                "pr_number": number,
                "pr_title": pr_title,
                "markdown": markdown,
            }
            cache.set(cache_key, raw)
            return ReviewResult(**{**raw, "cached": False})

    @app.get(
        "/api/benchmark",
        response_model=BenchmarkResult,
        tags=["github"],
        dependencies=[Depends(benchmark_rate_limit)],
    )
    def benchmark(
        url: str,
        token: str = Depends(require_token),
        client: GitHubClient = Depends(get_client),
        settings: Settings = Depends(get_settings),
    ) -> BenchmarkResult:
        import time

        import httpx as _httpx

        parsed = parse_github_url(url)
        if parsed.type == UrlType.USER:
            typ = "user"

            def fetch():
                return client.get_user_activity(parsed.params["username"])
        elif parsed.type == UrlType.REPO:
            typ = "repo"

            def fetch():
                return client.get_repo(parsed.params["username"], parsed.params["repo"])
        elif parsed.type == UrlType.PR:
            typ = "pr"

            def fetch():
                return client.get_pr(
                    parsed.params["username"],
                    parsed.params["repo"],
                    int(parsed.params["number"]),
                )
        elif parsed.type == UrlType.ISSUE:
            typ = "issue"

            def fetch():
                return client.get_issue(
                    parsed.params["username"],
                    parsed.params["repo"],
                    int(parsed.params["number"]),
                )
        else:
            raise HTTPException(status_code=422, detail="Unsupported URL type for benchmark.")

        t0 = time.perf_counter()
        fetch()
        python_ms = round((time.perf_counter() - t0) * 1000, 1)

        go_ms: float | None = None
        go_error: str | None = None
        if settings.go_backend_url:
            try:
                t1 = time.perf_counter()
                go_headers = {"X-GitHub-Token": token}
                request_id = request_id_var.get()
                if request_id:
                    # Propagate so a single browser action's Python and Go
                    # log lines can be correlated by the same ID (Issue #164).
                    go_headers["X-Request-ID"] = request_id
                resp = _httpx.get(
                    f"{settings.go_backend_url}/api/analyze",
                    # nocache=1: time a real upstream fetch, not a Go cache hit.
                    params={"url": url, "nocache": "1"},
                    headers=go_headers,
                    timeout=30.0,
                )
                resp.raise_for_status()
                elapsed_ms = round((time.perf_counter() - t1) * 1000, 1)
                # An older Go build ignores nocache; never report a cache hit as a timing.
                try:
                    served_from_cache = resp.json().get("data", {}).get("cached") is True
                except Exception:
                    served_from_cache = False
                if served_from_cache:
                    go_error = "cached"
                else:
                    go_ms = elapsed_ms
            except Exception as exc:
                # Return only a short class; the raw exception text carries the
                # backend URL/host, so it stays in the log (Issue #235).
                if isinstance(exc, _httpx.TimeoutException):
                    go_error = "timeout"
                elif isinstance(exc, _httpx.ConnectError):
                    go_error = "connect_error"
                elif isinstance(exc, _httpx.HTTPStatusError):
                    go_error = f"http_{exc.response.status_code}"
                else:
                    go_error = "error"
                logger.warning("benchmark: Go backend call failed: %s: %s", type(exc).__name__, exc)

        go_available = go_ms is not None
        speedup = round(python_ms / go_ms, 2) if go_ms is not None and go_ms > 0 else None
        return BenchmarkResult(
            url=url,
            type=typ,
            python_ms=python_ms,
            go_ms=go_ms,
            speedup=speedup,
            go_available=go_available,
            go_error=go_error,
        )


# Module-level app for `uvicorn app.main:app`.
app = create_app()
