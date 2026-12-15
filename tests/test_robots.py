"""robots.txt matching per RFC 9309 (JOB-63)."""

from __future__ import annotations

import pytest

from jobops.sources.robots import MAX_BYTES, RobotsRules, product_token

UA = "jobops/0.1 (+https://example.com/contact)"
SITE = "https://careers.example.com"


def allowed(robots: str, path: str, ua: str = UA) -> bool:
    return RobotsRules.parse(robots).can_fetch(ua, SITE + path)


# A careers host that closes everything except its careers pages and job API.
CAREERS_ONLY = """
User-agent: *
Disallow: /
Allow: /careers
Allow: /careers/
Allow: /api/apply
"""


@pytest.mark.parametrize(
    ("path", "ok"),
    [
        ("/careers/", True),
        ("/careers/api/embedjobs/default/active/abc", True),  # longest match is Allow
        ("/api/apply/v2/jobs?domain=example.com", True),
        ("/ats/documents/x.html", False),
        ("/", False),
    ],
)
def test_longest_match_wins_over_order(path: str, ok: bool) -> None:
    assert allowed(CAREERS_ONLY, path) is ok


def test_longer_disallow_beats_shorter_allow() -> None:
    robots = "User-agent: *\nAllow: /jobs/\nDisallow: /jobs/internal/\n"
    assert allowed(robots, "/jobs/123")
    assert not allowed(robots, "/jobs/internal/123")


def test_allow_wins_a_tie() -> None:
    assert allowed("User-agent: *\nDisallow: /page\nAllow: /page\n", "/page")


def test_empty_disallow_is_no_rule() -> None:
    assert allowed("User-agent: *\nDisallow:\n", "/anything")


@pytest.mark.parametrize(
    ("pattern", "path", "ok"),
    [
        ("/*.json", "/jobs/list.json", False),
        ("/*.json$", "/jobs/list.json?x=1", True),  # $ anchors the end
        ("/*.json$", "/jobs/list.json", False),
        ("/search?*q=", "/search?page=2&q=python", False),
        ("/private", "/privately", False),  # plain patterns are prefixes
    ],
)
def test_wildcards(pattern: str, path: str, ok: bool) -> None:
    assert allowed(f"User-agent: *\nDisallow: {pattern}\n", path) is ok


def test_own_group_replaces_star_group() -> None:
    robots = "User-agent: *\nDisallow: /\n\nUser-agent: JobOps\nAllow: /\nDisallow: /admin\n"
    assert allowed(robots, "/jobs")
    assert not allowed(robots, "/admin/x")
    assert not allowed(robots, "/jobs", ua="otherbot/1.0")


def test_only_another_bot_is_allowed() -> None:
    robots = "User-agent: SomePartnerBot\nAllow: /v1/companies/\n\nUser-agent: *\nDisallow: /\n"
    assert not allowed(robots, "/v1/companies/example/postings")
    assert allowed(robots, "/v1/companies/x", ua="SomePartnerBot/2.1")


def test_groups_for_the_same_agent_are_merged() -> None:
    robots = "User-agent: *\nDisallow: /a\n\nUser-agent: *\nDisallow: /b\n"
    assert not allowed(robots, "/a")
    assert not allowed(robots, "/b")
    assert allowed(robots, "/c")


def test_consecutive_agent_lines_share_one_group() -> None:
    robots = "User-agent: otherbot\nUser-agent: jobops\nDisallow: /x\n"
    assert not allowed(robots, "/x")
    assert allowed(robots, "/x", ua="thirdbot")  # no group for it: allowed


def test_comments_unknown_lines_and_case() -> None:
    robots = (
        "# comment\nSitemap: https://careers.example.com/sitemap.xml\n"
        "USER-AGENT: *   # everyone\nCrawl-delay: 5\nDISALLOW: /Private  # keep out\n"
    )
    assert not allowed(robots, "/Private/1")
    assert allowed(robots, "/private/1")  # paths are case-sensitive


def test_rules_before_any_user_agent_are_ignored() -> None:
    assert allowed("Disallow: /\n", "/jobs")


def test_robots_txt_itself_is_always_allowed() -> None:
    assert allowed("User-agent: *\nDisallow: /\n", "/robots.txt")


def test_percent_encoding_is_compared_decoded() -> None:
    assert not allowed("User-agent: *\nDisallow: /caf%C3%A9\n", "/café/menu")


def test_allow_all_and_disallow_all() -> None:
    assert RobotsRules.allow_all().can_fetch(UA, SITE + "/x")
    assert not RobotsRules.disallow_all().can_fetch(UA, SITE + "/x")
    assert not RobotsRules.disallow_all().can_fetch(UA, SITE + "/")


def test_only_the_first_500_kib_are_read() -> None:
    padding = "# " + "x" * MAX_BYTES + "\n"
    assert allowed("User-agent: *\n" + padding + "Disallow: /\n", "/jobs")


@pytest.mark.parametrize(
    ("ua", "token"),
    [(UA, "jobops"), ("Mozilla/5.0 (X11)", "mozilla"), ("*", "*"), ("  ", "")],
)
def test_product_token(ua: str, token: str) -> None:
    assert product_token(ua) == token
