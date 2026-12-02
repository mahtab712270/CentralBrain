"""Search honesty (2.2.0): say "no confident match" instead of guessing.

A search result set is *confident* when it is backed by real evidence in the
project's memories. Otherwise user-facing search (MCP ``memory_search``,
``/api/search``, the web search page, and the eval lab) returns no answers and an
explicit "I don't know" status. Low-confidence hits can still be shown, but only
in a separate, clearly flagged list, never as answers.

Signals (calibrated on a golden set plus out-of-scope negatives):

1. A keyword (full-text) match. Postgres ``plainto_tsquery`` needs every query
   term, so a keyword hit is strong evidence: confident.
2. ``top_similarity``: the best cosine similarity of the returned hits.
3. ``unknown_terms``: query terms (stemmed lexemes) that occur in no memory the
   caller can see in that scope. Out-of-scope questions usually name something
   the project never mentions ("Kafka", "Stripe", "Flutter").
4. ``named_unknown``: the unknown terms written like a name in the query
   (mixed case such as "iOS"/"MongoDB", a digit, or capitalised and not the first
   word). A single plain lowercase word the memories never use ("straight",
   "version") is usually just different wording, so it does not abstain alone.

Rule, with configurable thresholds:

- no hits                                           -> abstain
- any keyword hit                                   -> confident
- top_similarity < MIN_SIM                          -> abstain
- len(unknown_terms) >= MAX_UNKNOWN                 -> abstain
- named_unknown and top_similarity < STRICT_SIM     -> abstain
- otherwise                                         -> confident
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from central_brain.db.database import Database
    from central_brain.models import Memory, User

DEFAULT_MIN_SIM = 0.55
DEFAULT_STRICT_SIM = 0.72
DEFAULT_MAX_UNKNOWN = 2
DEFAULT_LOW_LIMIT = 3

NO_MATCH_MESSAGE = (
    "No confident match: I don't know. Nothing in the memories answers this well enough. "
    "Any hits listed under low_confidence_hits are weak and must not be used as answers."
)

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    return default


@dataclass(frozen=True)
class AbstainSettings:
    enabled: bool = True
    min_sim: float = DEFAULT_MIN_SIM
    strict_sim: float = DEFAULT_STRICT_SIM
    max_unknown: int = DEFAULT_MAX_UNKNOWN
    show_low: bool = True
    low_limit: int = DEFAULT_LOW_LIMIT

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def settings() -> AbstainSettings:
    """Read thresholds from the environment (cheap; read per call so tests can patch)."""
    return AbstainSettings(
        enabled=_env_bool("CENTRALBRAIN_ABSTAIN", True),
        min_sim=_env_float("CENTRALBRAIN_ABSTAIN_MIN_SIM", DEFAULT_MIN_SIM),
        strict_sim=_env_float("CENTRALBRAIN_ABSTAIN_STRICT_SIM", DEFAULT_STRICT_SIM),
        max_unknown=max(1, _env_int("CENTRALBRAIN_ABSTAIN_MAX_UNKNOWN_TERMS", DEFAULT_MAX_UNKNOWN)),
        show_low=_env_bool("CENTRALBRAIN_ABSTAIN_SHOW_LOW", True),
        low_limit=max(0, min(_env_int("CENTRALBRAIN_ABSTAIN_LOW_LIMIT", DEFAULT_LOW_LIMIT), 10)),
    )


@dataclass
class Confidence:
    confident: bool
    reason: str
    top_similarity: float | None = None
    keyword_match: bool = False
    unknown_terms: list[str] = field(default_factory=list)
    named_unknown: list[str] = field(default_factory=list)
    thresholds: dict[str, Any] = field(default_factory=dict)

    @property
    def status(self) -> str:
        return "answered" if self.confident else "no_confident_match"

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["status"] = self.status
        return out


def top_similarity(hits: list[Memory]) -> float | None:
    best: float | None = None
    for h in hits:
        sim = (h.why or {}).get("semantic_similarity")
        if sim is None:
            continue
        val = float(sim)
        if best is None or val > best:
            best = val
    return best


def is_named_token(token: str, position: int) -> bool:
    """True for tokens written like a name: iOS, MongoDB, 2022, or Kafka (not first word)."""
    if any(ch.isdigit() for ch in token):
        return True
    if any(ch.isupper() for ch in token[1:]):
        return True
    return position > 0 and token[:1].isupper()


def named_terms(tokens: list[tuple[str, str]], unknown: list[str]) -> list[str]:
    wanted = set(unknown)
    out: set[str] = set()
    for pos, (token, lex) in enumerate(tokens):
        if lex in wanted and is_named_token(token, pos):
            out.add(lex)
    return sorted(out)


def decide(
    hits: list[Memory],
    unknown_terms: list[str],
    cfg: AbstainSettings | None = None,
    *,
    named_unknown: list[str] | None = None,
) -> Confidence:
    """Pure decision from hits (with ``why``) and the unknown-term list.

    ``named_unknown`` defaults to every unknown term (strictest).
    """
    cfg = cfg or settings()
    thresholds = {
        "min_sim": cfg.min_sim,
        "strict_sim": cfg.strict_sim,
        "max_unknown_terms": cfg.max_unknown,
    }
    sim = top_similarity(hits)
    unknown = list(unknown_terms)
    named = list(unknown if named_unknown is None else named_unknown)
    kw = any((h.why or {}).get("keyword_rank") is not None for h in hits)

    def _out(confident: bool, reason: str) -> Confidence:
        return Confidence(
            confident=confident,
            reason=reason,
            top_similarity=None if sim is None else round(sim, 4),
            keyword_match=kw,
            unknown_terms=unknown,
            named_unknown=named,
            thresholds=thresholds,
        )

    if not hits:
        return _out(False, "no results")
    if kw:
        return _out(True, "keyword match on every query term")
    if sim is None:
        return _out(False, "no similarity signal")
    if sim < cfg.min_sim:
        return _out(False, f"best similarity {sim:.2f} is below {cfg.min_sim:.2f}")
    if len(unknown) >= cfg.max_unknown:
        return _out(False, f"{len(unknown)} query terms appear in no memory: {', '.join(unknown)}")
    if named and sim < cfg.strict_sim:
        return _out(
            False,
            f"named query term not found in any memory ({', '.join(named)}) and best similarity "
            f"{sim:.2f} is below {cfg.strict_sim:.2f}",
        )
    return _out(True, f"best similarity {sim:.2f}")


def assess(
    db: Database,
    query: str,
    hits: list[Memory],
    *,
    project: str = "",
    category: str = "",
    user: User | None = None,
    as_of: str | None = None,
    cfg: AbstainSettings | None = None,
) -> Confidence:
    cfg = cfg or settings()
    unknown: list[str] = []
    named: list[str] = []
    needs_terms = bool(hits) and not any((h.why or {}).get("keyword_rank") is not None for h in hits)
    if needs_terms:
        try:
            unknown = db.unknown_query_terms(
                query, project=project, category=category, user=user, as_of=as_of or None
            )
            if unknown:
                named = named_terms(db.query_lexeme_tokens(query), unknown)
        except Exception:  # noqa: BLE001 - honesty check must never break search
            unknown, named = [], []
    return decide(hits, unknown, cfg, named_unknown=named)


def split_results(
    hits: list[Memory], confidence: Confidence, cfg: AbstainSettings | None = None
) -> tuple[list[Memory], list[Memory]]:
    """(answers, low_confidence_hits). Abstention off: everything is an answer."""
    cfg = cfg or settings()
    if confidence.confident or not cfg.enabled:
        return hits, []
    return [], (hits[: cfg.low_limit] if cfg.show_low else [])


def apply_to_payload(
    payload: dict[str, Any],
    low_hits: list[Memory],
    confidence: Confidence,
    cfg: AbstainSettings | None = None,
) -> dict[str, Any]:
    """Add ``answer_status``/``confidence`` (+ the I-don't-know message and flagged hits)."""
    cfg = cfg or settings()
    payload["answer_status"] = confidence.status if cfg.enabled else "answered"
    payload["confidence"] = confidence.to_dict()
    if cfg.enabled and not confidence.confident:
        payload["message"] = NO_MATCH_MESSAGE
        flagged = []
        for m in low_hits:
            d = m.to_dict()
            d["low_confidence"] = True
            flagged.append(d)
        payload["low_confidence_hits"] = flagged
    return payload
