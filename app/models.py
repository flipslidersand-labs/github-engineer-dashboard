"""Pydantic response models — the shared contract for the Python and Go
implementations (Issue #2). Keep these stable so the benchmark compares like
for like."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel


class RateLimit(BaseModel):
    limit: int
    remaining: int
    used: int
    reset: int  # epoch seconds


class RecentFork(BaseModel):
    name: str
    full_name: str
    stars: int
    updated_at: str


class UserActivity(BaseModel):
    username: str
    name: str | None = None
    bio: str | None = None
    location: str | None = None
    company: str | None = None
    blog: str | None = None
    created_at: str | None = None
    public_repos: int
    followers: int
    following: int
    total_stars: int = 0
    event_counts: dict[str, int]
    total_events: int
    repo_languages: dict[str, int] = {}
    recent_forks: list[RecentFork] = []
    partial: bool = False
    cached: bool = False


class Contributor(BaseModel):
    username: str
    contributions: int
    avatar_url: str


class ChangedFile(BaseModel):
    filename: str
    additions: int
    deletions: int


class RepoInfo(BaseModel):
    owner: str
    name: str
    full_name: str
    description: str | None = None
    stars: int
    forks: int
    open_issues: int
    open_pr_count: int = 0
    language: str | None = None
    license: str | None = None
    topics: list[str] = []
    updated_at: str
    contributors: list[Contributor] = []
    languages: dict[str, int] = {}
    latest_release: str | None = None
    latest_release_at: str | None = None
    commits_last_30d: int | None = None
    partial: bool = False
    cached: bool = False


class PRInfo(BaseModel):
    number: int
    title: str
    state: str  # open | closed | merged
    author: str
    base: str
    head: str
    additions: int
    deletions: int
    changed_files: int
    comments: int
    review_comments: int
    reviewers: list[str] = []
    review_wait_hours: float | None = None
    changed_files_detail: list[ChangedFile] = []
    created_at: str
    merged_at: str | None = None
    partial: bool = False
    cached: bool = False


class IssueInfo(BaseModel):
    number: int
    title: str
    state: str  # open | closed
    author: str
    labels: list[str] = []
    assignees: list[str] = []
    comments: int
    related_prs: list[int] = []
    created_at: str
    closed_at: str | None = None
    partial: bool = False
    cached: bool = False


class ReviewResult(BaseModel):
    url: str
    pr_number: int
    pr_title: str
    markdown: str
    cached: bool = False


class AnalyzeResult(BaseModel):
    type: str  # "user" | "repo" | "pr" | "issue"
    url: str
    data: Any


class CrossRepoSummary(BaseModel):
    """Cross-repository aggregate for a user or organization (Issue #76)."""

    owner: str
    owner_type: str  # "user" | "org"
    repo_count: int
    total_stars: int
    total_forks: int
    language_distribution: dict[str, int] = {}  # primary language → repo count
    forks_excluded: bool = False
    truncated: bool = False  # True when the repo-page cap was reached
    cached: bool = False


class AppConfig(BaseModel):
    go_backend_url: str | None = None


class BenchmarkResult(BaseModel):
    url: str
    type: str  # "user" | "repo" | "pr" | "issue"
    python_ms: float
    go_ms: float | None = None
    speedup: float | None = None  # python_ms / go_ms; >1 means Go is faster
    go_available: bool = False
    go_error: str | None = None  # set when go_backend_url was configured but the call failed
    # What each time measures (Issue #276), so the numbers are not read as equal-footing
    # server-side times. Both are uncached; Go additionally includes the network round trip.
    python_basis: str = "uncached GitHub fetch inside the Python process"
    go_basis: str = "uncached GitHub fetch in Go, plus Python-to-Go HTTP round trip (nocache=1)"


class Health(BaseModel):
    status: str
    version: str
