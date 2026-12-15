"""robots.txt rules, matched as RFC 9309 says (JOB-63).

Python's ``urllib.robotparser`` applies the first rule that matches a path and ignores
wildcards. RFC 9309, and the big crawlers, use the most specific rule instead, so a file
such as::

    User-agent: *
    Disallow: /
    Allow: /careers/

allows ``/careers/jobs`` (the ``Allow`` rule is longer). The rules implemented here:

- The group is the one(s) naming our product token (the User-Agent up to the first
  ``/``), compared case-insensitively; otherwise the ``*`` group(s). Several groups for
  the same agent are merged. No matching group means everything is allowed.
- Among the rules matching the path (plus query), the longest pattern wins; on a tie
  ``Allow`` wins. No matching rule means allowed. An empty ``Disallow`` is no rule.
- ``*`` matches any run of characters and a trailing ``$`` anchors the end.
- ``/robots.txt`` itself is always allowed.
- Only the first 500 KiB are read, the limit RFC 9309 sets as a minimum.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

MAX_BYTES = 500 * 1024


@dataclass(frozen=True)
class Rule:
    allow: bool
    pattern: str
    regex: re.Pattern[str] = field(compare=False, repr=False)

    @classmethod
    def make(cls, allow: bool, pattern: str) -> Rule:
        return cls(allow, pattern, _compile(pattern))

    def matches(self, path: str) -> bool:
        return self.regex.match(path) is not None


def _compile(pattern: str) -> re.Pattern[str]:
    anchored = pattern.endswith("$")
    body = unquote(pattern[:-1] if anchored else pattern)
    regex = ".*".join(re.escape(part) for part in body.split("*"))
    return re.compile(regex + ("$" if anchored else ""), re.DOTALL)


def product_token(user_agent: str) -> str:
    """``"jobops/0.1 (+https://...)"`` -> ``"jobops"``."""
    token = user_agent.strip().split("/", 1)[0].split(None, 1)
    return token[0].lower() if token else ""


@dataclass(frozen=True)
class RobotsRules:
    """Parsed robots.txt: a list of (agents, rules) groups."""

    groups: tuple[tuple[frozenset[str], tuple[Rule, ...]], ...] = ()

    @classmethod
    def allow_all(cls) -> RobotsRules:
        return cls()

    @classmethod
    def disallow_all(cls) -> RobotsRules:
        return cls(((frozenset({"*"}), (Rule.make(False, "/"),)),))

    @classmethod
    def parse(cls, text: str | Iterable[str]) -> RobotsRules:
        if isinstance(text, str):
            lines = text.encode("utf-8", "replace")[:MAX_BYTES].decode("utf-8", "ignore")
            source: Iterable[str] = lines.splitlines()
        else:
            source = text
        groups: list[tuple[set[str], list[Rule]]] = []
        agents: set[str] | None = None  # agents of the group being read
        rules: list[Rule] = []
        for raw in source:
            key, sep, value = raw.split("#", 1)[0].partition(":")
            if not sep:
                continue
            key, value = key.strip().lower(), value.strip()
            if key == "user-agent":
                if agents is None or rules:  # a new group starts
                    agents, rules = set(), []
                    groups.append((agents, rules))
                if token := product_token(value):
                    agents.add(token)
            elif key in ("allow", "disallow") and agents is not None and value:
                # an empty value is no rule, so it is skipped
                rules.append(Rule.make(key == "allow", value))
        return cls(tuple((frozenset(a), tuple(r)) for a, r in groups))

    def rules_for(self, user_agent: str) -> list[Rule]:
        token = product_token(user_agent)
        own = [r for agents, rules in self.groups if token in agents for r in rules]
        if own or any(token in agents for agents, _ in self.groups):
            return own
        return [r for agents, rules in self.groups if "*" in agents for r in rules]

    def can_fetch(self, user_agent: str, url: str) -> bool:
        parts = urlsplit(url)
        path = unquote(parts.path or "/") + (f"?{unquote(parts.query)}" if parts.query else "")
        if path == "/robots.txt":
            return True
        best: Rule | None = None
        for rule in self.rules_for(user_agent):
            if not rule.matches(path):
                continue
            if (
                best is None
                or len(rule.pattern) > len(best.pattern)
                or (len(rule.pattern) == len(best.pattern) and rule.allow)
            ):
                best = rule
        return best is None or best.allow
