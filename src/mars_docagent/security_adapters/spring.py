from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


# Spring security DSL call names that terminate an authorization rule.
TERMINAL_DECISIONS = {
    "permitAll": "permit",
    "denyAll": "deny",
    "anonymous": "permit",
    "authenticated": "authenticated",
    "fullyAuthenticated": "authenticated",
    "rememberMe": "authenticated",
    "hasRole": "role",
    "hasAnyRole": "role",
    "hasAuthority": "authority",
    "hasAnyAuthority": "authority",
    "access": "authenticated",
}
MATCHER_CALLS = {"requestMatchers", "antMatchers", "mvcMatchers", "regexMatchers", "securityMatcher"}
# Maps a configuration call name to an application authentication mechanism.
MECHANISM_CALLS = {
    "httpBasic": "basic",
    "formLogin": "session",
    "loginPage": "session",
    "rememberMe": "session",
    "oauth2Login": "oauth2",
    "oauth2ResourceServer": "bearer",
    "oauth2Client": "oauth2",
    "jwt": "bearer",
    "bearerTokenResolver": "bearer",
    "opaqueToken": "bearer",
    "saml2Login": "saml2",
    "x509": "x509",
}
# When a single mechanism is active this ordering is irrelevant. When several
# mechanisms are observed, an unconditional config wins over a conditional one;
# among equally-conditional configs HTTP Basic is treated as the baseline that
# most deployments ship with, so it is preferred as the primary claim.
MECHANISM_PRECEDENCE = {"basic": 6, "session": 5, "bearer": 4, "oauth2": 3, "saml2": 2, "x509": 1, "custom": 0}
# Annotations that make a security configuration conditional (profile-gated).
CONDITIONAL_ANNOTATIONS = {
    "Conditional",
    "ConditionalOnProperty",
    "ConditionalOnExpression",
    "ConditionalOnMissingBean",
    "Profile",
}

_LITERAL = re.compile(r'"((?:\\.|[^"\\])*)"')
_AUTHORITY_LITERAL = re.compile(r"'([^']*)'|\"((?:\\.|[^\"\\])*)\"")


@dataclass(frozen=True)
class SecurityRule:
    patterns: tuple[str, ...] | None  # None => anyRequest / default matcher
    decision: str  # permit | deny | authenticated | role | authority
    values: tuple[str, ...]
    source_file: str
    line: int | None

    @property
    def is_default(self) -> bool:
        return self.patterns is None

    def matches(self, path: str) -> bool:
        if self.patterns is None:
            return True
        return any(_ant_match(pattern, path) for pattern in self.patterns)

    def evidence(self) -> str:
        scope = "anyRequest" if self.patterns is None else ",".join(self.patterns)
        return f"{self.source_file}:{self.line}:{scope}->{self.decision}"


class SpringSecurityAdapter:
    """Reads the Spring Security DSL out of the semantic IR call graph."""

    def extract_mechanism(self, calls: list[dict[str, Any]]) -> tuple[str | None, str | None]:
        occurrences = [(mechanism, call, False) for mechanism, call in self.mechanism_occurrences(calls)]
        primary, _, evidence = pick_primary_mechanism(occurrences)
        return primary, evidence

    def mechanism_occurrences(self, calls: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
        occurrences: list[tuple[str, dict[str, Any]]] = []
        for call in calls:
            mechanism = MECHANISM_CALLS.get(str(call.get("call_name") or ""))
            if mechanism:
                occurrences.append((mechanism, call))
        return occurrences

    def extract_rules(self, calls: list[dict[str, Any]]) -> list[SecurityRule]:
        rules: list[SecurityRule] = []
        for call in sorted(calls, key=lambda item: (item.get("source_file") or "", item.get("start_line") or 0)):
            decision = TERMINAL_DECISIONS.get(str(call.get("call_name") or ""))
            if decision is None:
                continue
            scope = str(call.get("scope") or "")
            patterns = _last_matcher_patterns(scope)
            values = _authority_values(call) if decision in {"role", "authority"} else ()
            rules.append(
                SecurityRule(
                    patterns=patterns,
                    decision=decision,
                    values=values,
                    source_file=str(call.get("source_file") or ""),
                    line=call.get("start_line"),
                )
            )
        return rules


def pick_primary_mechanism(
    occurrences: list[tuple[str, dict[str, Any], bool]],
) -> tuple[str | None, tuple[str, ...], str | None]:
    """Choose a primary mechanism and the full set of supported mechanisms.

    Each occurrence is ``(mechanism, call, conditional)``. An unconditional
    mechanism is preferred; ties break by :data:`MECHANISM_PRECEDENCE`.
    """
    if not occurrences:
        return None, (), None
    unconditional = {mechanism for mechanism, _, conditional in occurrences if not conditional}
    supported = tuple(sorted({mechanism for mechanism, _, _ in occurrences}))
    pool = unconditional or {mechanism for mechanism, _, _ in occurrences}
    primary = max(pool, key=lambda mechanism: MECHANISM_PRECEDENCE.get(mechanism, -1))
    evidence = next(
        (
            f"{call.get('source_file')}:{call.get('start_line')}:{call.get('call_name')}"
            for mechanism, call, _ in occurrences
            if mechanism == primary
        ),
        None,
    )
    return primary, supported, evidence


def _last_matcher_patterns(scope: str) -> tuple[str, ...] | None:
    """Return the path patterns of the closest matcher in a fluent DSL scope.

    ``None`` means the rule applies to ``anyRequest`` (the default matcher).
    """
    last_matcher_index = -1
    last_patterns: tuple[str, ...] | None = None
    for match in re.finditer(r"\.([A-Za-z]\w*)\s*\(", scope):
        name = match.group(1)
        if name == "anyRequest":
            if match.start() > last_matcher_index:
                last_matcher_index = match.start()
                last_patterns = None
            continue
        if name in MATCHER_CALLS:
            arguments = _call_arguments(scope, match.end())
            literals = tuple(_decode(value) for value in _LITERAL.findall(arguments))
            if literals and match.start() > last_matcher_index:
                last_matcher_index = match.start()
                last_patterns = literals
    return last_patterns


def _call_arguments(scope: str, open_index: int) -> str:
    depth = 1
    out: list[str] = []
    for char in scope[open_index:]:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                break
        out.append(char)
    return "".join(out)


def _authority_values(call: dict[str, Any]) -> tuple[str, ...]:
    values: list[str] = []
    for argument in call.get("arguments") or []:
        for single, double in _AUTHORITY_LITERAL.findall(str(argument)):
            value = single or double
            if value:
                values.append(_strip_role_prefix(value))
    return tuple(dict.fromkeys(values))


def _strip_role_prefix(value: str) -> str:
    return value[5:] if value.startswith("ROLE_") else value


def _decode(value: str) -> str:
    return bytes(value, "utf-8").decode("unicode_escape")


def _ant_match(pattern: str, path: str) -> bool:
    regex = _ant_to_regex(pattern)
    return re.fullmatch(regex, path) is not None


def _ant_to_regex(pattern: str) -> str:
    out: list[str] = []
    index = 0
    length = len(pattern)
    while index < length:
        char = pattern[index]
        if char == "*" and index + 1 < length and pattern[index + 1] == "*":
            out.append(".*")
            index += 2
            if index < length and pattern[index] == "/":
                index += 1
            continue
        if char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "{":
            close = pattern.find("}", index)
            if close == -1:
                out.append(re.escape(char))
            else:
                out.append("[^/]+")
                index = close
        else:
            out.append(re.escape(char))
        index += 1
    return "".join(out)
