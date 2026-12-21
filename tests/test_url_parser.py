import pytest

from app.url_parser import UrlType, is_valid_owner, is_valid_repo, parse_github_url


def test_valid_user_url():
    result = parse_github_url("https://github.com/octocat")
    assert result.type == UrlType.USER
    assert result.params["username"] == "octocat"


def test_valid_repo_url():
    result = parse_github_url("https://github.com/torvalds/linux")
    assert result.type == UrlType.REPO
    assert result.params == {"username": "torvalds", "repo": "linux"}


def test_valid_pr_url():
    result = parse_github_url("https://github.com/torvalds/linux/pull/1")
    assert result.type == UrlType.PR
    assert result.params["number"] == "1"


def test_valid_org_url():
    result = parse_github_url("https://github.com/orgs/github")
    assert result.type == UrlType.ORG
    assert result.params["org"] == "github"


def test_non_github_host_is_unknown():
    result = parse_github_url("https://example.com/foo")
    assert result.type == UrlType.UNKNOWN


# ── Issue #129: reject path-traversal-shaped / reserved identifiers ────────


def test_dotdot_username_rejected():
    result = parse_github_url("https://github.com/..")
    assert result.type == UrlType.UNKNOWN


def test_dotdot_repo_rejected():
    result = parse_github_url("https://github.com/octocat/..")
    assert result.type == UrlType.UNKNOWN


def test_dotdot_owner_in_pr_url_rejected():
    result = parse_github_url("https://github.com/../linux/pull/1")
    assert result.type == UrlType.UNKNOWN


def test_leading_hyphen_username_rejected():
    result = parse_github_url("https://github.com/-octocat")
    assert result.type == UrlType.UNKNOWN


def test_leading_dot_username_rejected():
    result = parse_github_url("https://github.com/.octocat")
    assert result.type == UrlType.UNKNOWN


def test_org_with_invalid_name_rejected():
    result = parse_github_url("https://github.com/orgs/..")
    assert result.type == UrlType.UNKNOWN


def test_repo_name_with_slash_like_traversal_rejected():
    # url-encoded or literal ".." segments never reach here as one path part
    # (urlparse already splits on "/"), but a repo segment that IS ".."
    # must still be rejected explicitly.
    result = parse_github_url("https://github.com/octocat/../pull/1")
    assert result.type == UrlType.UNKNOWN


# ── Issue #160: str.isdigit() accepts non-ASCII digits that int() rejects ──


def test_pr_number_with_unicode_superscript_rejected():
    # "²" (U+00B2) is isdigit() == True but int("²") raises ValueError.
    # parse_github_url must classify this as UNKNOWN, not leak it through
    # as a PR number that later crashes at the int() call site.
    result = parse_github_url("https://github.com/torvalds/linux/pull/²")
    assert result.type == UrlType.UNKNOWN


def test_issue_number_with_unicode_superscript_rejected():
    result = parse_github_url("https://github.com/torvalds/linux/issues/²")
    assert result.type == UrlType.UNKNOWN


def test_valid_issue_number_still_parses():
    # Regression guard: normal ASCII numeric issue numbers keep working.
    result = parse_github_url("https://github.com/torvalds/linux/issues/42")
    assert result.type == UrlType.ISSUE
    assert result.params["number"] == "42"


@pytest.mark.parametrize("value", ["foo\n", "foo\r", "foo\r\n"])
def test_owner_with_trailing_newline_rejected(value):
    assert not is_valid_owner(value)


@pytest.mark.parametrize("value", ["foo\n", "foo\r", "foo\r\n"])
def test_repo_with_trailing_newline_rejected(value):
    assert not is_valid_repo(value)
