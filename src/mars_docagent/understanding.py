"""Helpers for working with system_understanding.json artefacts.

system_understanding.json is the shared model of what the product is and does.
It is produced and updated by the Analyst LLM across iterations of the
understanding loop (Fase 6c). This module validates, merges and queries it.
"""
from __future__ import annotations

from typing import Any

from .contracts import validate_contract

# Evidence statuses that constitute real knowledge (Python can gate on these).
FACTUAL_STATUSES = frozenset({"observed", "supported"})

# Evidence statuses that are not yet established facts.
NON_FACTUAL_STATUSES = frozenset({"hypothesis", "contradicted", "unknown"})


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate_understanding(data: dict[str, Any]) -> list[str]:
    """Return a list of error strings. Empty list means the object is valid.

    In addition to the JSON-Schema check, enforces that:
    - Every claim with status observed/supported has at least one evidence item.
    - Claims with status hypothesis/contradicted/unknown are not blocked
      (they are allowed but cannot be treated as facts).
    """
    errors: list[str] = []
    try:
        validate_contract("system_understanding", data)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"schema: {exc}")
        return errors  # structural errors make field-level checks moot

    for category in (
        "systems",
        "components",
        "public_surfaces",
        "functional_areas",
        "flows",
        "data_concepts",
        "external_dependencies",
    ):
        for claim in data.get(category, []):
            cid = claim.get("claim_id", "<no claim_id>")
            status = claim.get("status", "")
            evidence = claim.get("evidence") or []
            if status in FACTUAL_STATUSES and not evidence:
                errors.append(
                    f"claim {cid!r} has status {status!r} but no evidence items"
                )
    return errors


def assert_valid_understanding(data: dict[str, Any]) -> None:
    """Raise ValueError with all errors if the object is invalid."""
    errors = validate_understanding(data)
    if errors:
        raise ValueError(
            "Invalid system_understanding:\n" + "\n".join(f"  - {e}" for e in errors)
        )


# ---------------------------------------------------------------------------
# Querying
# ---------------------------------------------------------------------------


def get_factual_claims(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return all claims with status observed or supported across all categories."""
    claims: list[dict[str, Any]] = []
    for category in (
        "systems",
        "components",
        "public_surfaces",
        "functional_areas",
        "flows",
        "data_concepts",
        "external_dependencies",
    ):
        for claim in data.get(category, []):
            if claim.get("status") in FACTUAL_STATUSES:
                claims.append(claim)
    return claims


def get_claims_by_id(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return a mapping from claim_id to claim dict across all categories."""
    mapping: dict[str, dict[str, Any]] = {}
    for category in (
        "systems",
        "components",
        "public_surfaces",
        "functional_areas",
        "flows",
        "data_concepts",
        "external_dependencies",
    ):
        for claim in data.get(category, []):
            cid = claim.get("claim_id")
            if cid:
                mapping[cid] = claim
    return mapping


def is_claim_factual(claim: dict[str, Any]) -> bool:
    return claim.get("status") in FACTUAL_STATUSES


def format_evidence_summary(data: dict[str, Any], *, max_claims: int = 20) -> str:
    """Return a compact text summary of factual claims for LLM context."""
    lines: list[str] = [f"repository_kind: {data.get('repository_kind', 'unknown')}"]
    count = 0
    for category in (
        "components",
        "functional_areas",
        "public_surfaces",
        "flows",
    ):
        for claim in data.get(category, []):
            if count >= max_claims:
                lines.append("...(truncated)")
                return "\n".join(lines)
            status = claim.get("status", "?")
            conf = claim.get("confidence", 0)
            name = claim.get("name", "")
            stmt = claim.get("statement", "")
            lines.append(f"[{status}:{conf:.2f}] {name} — {stmt}")
            count += 1
    open_q = data.get("open_questions", [])
    if open_q:
        lines.append(f"open_questions: {len(open_q)} unresolved")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Merging
# ---------------------------------------------------------------------------


_CLAIM_CATEGORIES = (
    "systems",
    "components",
    "public_surfaces",
    "functional_areas",
    "flows",
    "data_concepts",
    "external_dependencies",
)


def restore_dropped_claims(
    previous: dict[str, Any] | None, updated: dict[str, Any]
) -> dict[str, Any]:
    """Re-inject claims the LLM omitted from ``updated`` back into their category.

    At scale (many baseline claims) the Analyst frequently fails to echo every
    existing claim. Rather than crash the run, preserve omitted claims verbatim
    so deterministic facts persist; the strict :func:`merge_understanding` guard
    still protects against genuinely malformed updates.
    """
    if previous is None:
        return updated
    present = set(get_claims_by_id(updated).keys())
    for category in _CLAIM_CATEGORIES:
        for claim in previous.get(category, []) or []:
            cid = claim.get("claim_id")
            if cid and cid not in present:
                updated.setdefault(category, []).append(claim)
                present.add(cid)
    return updated


def merge_understanding(
    previous: dict[str, Any] | None, updated: dict[str, Any]
) -> dict[str, Any]:
    """Return updated, but verify it is valid and contains all previous claim_ids.

    This is intentionally strict: the Analyst must not silently drop existing
    factual claims. If a claim needs to be invalidated, it should be marked
    contradicted rather than removed.
    """
    if previous is None:
        assert_valid_understanding(updated)
        return updated

    previous_claims = get_claims_by_id(previous)
    updated_claims = get_claims_by_id(updated)
    previous_ids = set(previous_claims.keys())
    updated_ids = set(updated_claims.keys())
    dropped = previous_ids - updated_ids
    if dropped:
        raise ValueError(
            f"Analyst dropped existing claim IDs without marking them contradicted: {dropped}"
        )

    # Deterministic facts are authoritative: the Analyst may add interpretation
    # but must not downgrade an observed deterministic claim to a non-factual
    # status (Repo Manager 1.0 — the LLM never overrides deterministic evidence).
    for claim_id, previous_claim in previous_claims.items():
        is_deterministic = (
            previous_claim.get("status") == "observed"
            and float(previous_claim.get("confidence", 0) or 0) >= 1.0
        )
        if not is_deterministic:
            continue
        current = updated_claims.get(claim_id)
        if current is not None and current.get("status") != "observed":
            current["status"] = "observed"
            current.setdefault("evidence", previous_claim.get("evidence", []))

    assert_valid_understanding(updated)
    return updated


# ---------------------------------------------------------------------------
# Functional summary validation
# ---------------------------------------------------------------------------


def validate_functional_summary_claims(
    functional_summary: str,
    system_understanding: dict[str, Any],
) -> list[str]:
    """Check that FUNCTIONAL_SUMMARY prose doesn't assert non-factual claims as facts.

    This is a heuristic Python check — not a substitute for the Reviewer LLM.
    It detects when a hypothesis/contradicted/unknown claim's key terms appear
    alongside definitive language in the summary, e.g.:

      "The system always manages loans." ← if "loan management" is a hypothesis

    Returns a list of warning strings. Empty list means no obvious violations
    were detected.
    """
    if not functional_summary.strip():
        return []

    import re

    warnings: list[str] = []
    summary_lower = functional_summary.lower()

    # Definitive-assertion markers that flag a claim as "presented as fact"
    definitive_markers = (
        " is ", " are ", " always ", " never ", " handles ", " manages ",
        " provides ", " ensures ", " guarantees ", " requires ", " must ",
    )
    # The marker verbs/words themselves are assertion vocabulary, not the
    # functional subject of a claim. A claim *statement* often contains them
    # (e.g. "...suggesting it provides a unified payment interface..."), and if
    # extracted as a key term they self-trigger against the matching marker in
    # the summary. They must never count as a claim's key terms.
    marker_words = {m.strip() for m in definitive_markers if m.strip()}

    # Generic structural API vocabulary is deterministically true for any HTTP
    # API and must never be flagged as an "unsupported functional claim".
    generic_terms = {
        "endpoint", "endpoints", "api", "apis", "rest", "restful", "http", "https",
        "json", "request", "requests", "response", "responses", "resource", "resources",
        "parameter", "parameters", "header", "headers", "status", "error", "errors",
        "field", "fields", "schema", "schemas", "operation", "operations", "method",
        "methods", "payload", "body", "code", "codes", "path", "paths", "query",
    }
    all_claims = _all_claims(system_understanding)
    # Terms established by factual (observed/supported) claims may be asserted
    # definitively even if a non-factual claim happens to mention them too.
    # Compared in singular-normalized form so that a plural established term
    # (e.g. "payments") also covers its singular ("payment") and vice versa.
    established_terms: set[str] = {_singular(t) for t in generic_terms}
    for claim in all_claims:
        if claim.get("status") in FACTUAL_STATUSES:
            established_terms |= {_singular(t) for t in _key_terms(claim.get("name", ""))}
            established_terms |= {_singular(t) for t in _key_terms(claim.get("statement", ""))}

    marker_singulars = {_singular(w) for w in marker_words}

    for claim in all_claims:
        if claim.get("status") in FACTUAL_STATUSES:
            continue  # factual claims are fine to assert

        # Extract key terms from the claim name and statement
        name_terms = _key_terms(claim.get("name", ""))
        statement_terms = _key_terms(claim.get("statement", ""))
        terms = {
            t for t in (name_terms | statement_terms)
            if _singular(t) not in established_terms
            and _singular(t) not in marker_singulars
        }

        for term in terms:
            if len(term) < 4:
                continue  # skip short stop words
            # Match the term's singular stem on a whole-word boundary, tolerating
            # a plural suffix, so "payment"/"payments" unify both ways without a
            # singular term firing as a substring of an established plural.
            stem = _singular(term)
            match = re.search(rf"\b{re.escape(stem)}(?:e?s)?\b", summary_lower)
            if match is None:
                continue
            term = match.group(0)
            # Check if a definitive marker appears near the term
            idx = match.start()
            window = summary_lower[max(0, idx - 60): idx + len(term) + 60]
            if any(marker in window for marker in definitive_markers):
                warnings.append(
                    f"Non-factual claim {claim.get('claim_id')!r} "
                    f"(status={claim.get('status')!r}) may be presented as fact: "
                    f"term {term!r} appears with definitive language in FUNCTIONAL_SUMMARY"
                )
                break  # one warning per claim is enough

    return warnings


def _all_claims(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return all claims from all claim-bearing fields in an understanding doc."""
    result = []
    for field in ("systems", "components", "public_surfaces", "functional_areas",
                  "flows", "data_concepts", "external_dependencies"):
        result.extend(data.get(field) or [])
    return result


def _singular(word: str) -> str:
    """Crude singular normalization so plural/singular terms compare equal.

    Only collapses a trailing 's' (and 'es') — enough to unify pairs like
    payment/payments and process/processes without a real stemmer.
    """
    if len(word) > 4 and word.endswith("es"):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _key_terms(text: str) -> set[str]:
    """Extract lower-cased content words from a claim name or statement."""
    import re
    stop = {"the", "a", "an", "is", "are", "of", "in", "to", "and", "or", "for",
            "with", "via", "by", "from", "that", "this", "it", "its", "at"}
    words = re.findall(r"[a-zA-Z]{4,}", text.lower())
    return {w for w in words if w not in stop}
