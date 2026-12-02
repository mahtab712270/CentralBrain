"""Secret rejection and PII redaction for connector content.

Raw text never leaves this module unredacted: callers persist only the redacted
text and hashes. Typed placeholders: [email] [phone] [nid] [card] [iban].
Bangla digits (০-৯) are handled for phones and NIDs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from central_brain.models import contains_prompt_injection, contains_secrets

_D = "[0-9০-৯]"
_BN = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")

_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){2,7}(?:[ ]?[A-Z0-9]{1,4})?\b")
_CARD = re.compile(r"(?<![0-9০-৯])(?:[0-9০-৯][ -]?){12,18}[0-9০-৯](?![0-9০-৯])")
_NID_CTX = re.compile(
    r"(?i)(?:\bNID\b|national\s*id(?:entity)?(?:\s*card)?|জাতীয়\s*পরিচয়(?:\s*পত্র)?|এনআইডি|birth\s*reg\w*)"
    r"[^0-9০-৯\n]{0,25}((?:[0-9০-৯][ -]?){9,16}[0-9০-৯])"
)
_NID_BARE17 = re.compile(r"(?<![0-9০-৯])[0-9০-৯]{17}(?![0-9০-৯])")
_PHONE_BD = re.compile(
    rf"(?<![0-9০-৯+])(?:(?:\+|00)?(?:880|৮৮০)[ -]?)?(?:0|০)?(?:1|১)[3-9৩-৯]{_D}{{2}}[ -]?{_D}{{3}}[ -]?{_D}{{3}}(?![0-9০-৯])"
)
_PHONE_INTL = re.compile(r"(?<![\w+])\+\d{1,3}[ -]?(?:\(?\d{1,4}\)?[ -]?){2,4}\d{2,4}(?!\d)")


# Extra patterns for documents (on top of models.contains_secrets).
_DOC_SECRETS = [
    re.compile(r"\b(?:sk|rk|pk)[-_](?:live|test|proj)?[-_]?[A-Za-z0-9]{20,}"),
    re.compile(r"\b(?:ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\b(?:password|passwd|pwd|secret|token|api[_ -]?key|access[_ -]?key|client[_ -]?secret)\b"
               r"\s*[:=]\s*['\"]?[^\s'\"]{8,}"),
]


def looks_secret(text: str) -> bool:
    return contains_secrets(text) or any(p.search(text) for p in _DOC_SECRETS)


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s.translate(_BN))


def luhn_ok(number: str) -> bool:
    digits = _digits(number)
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def iban_ok(value: str) -> bool:
    s = value.replace(" ", "").upper()
    if not 15 <= len(s) <= 34:
        return False
    moved = s[4:] + s[:4]
    num = "".join(str(int(c, 36)) for c in moved)
    return int(num) % 97 == 1


@dataclass
class ScrubResult:
    text: str
    rejected: bool = False
    reject_reason: str = ""
    untrusted: bool = False
    pii: dict[str, int] = field(default_factory=dict)


def redact_pii(text: str) -> tuple[str, dict[str, int]]:
    counts: dict[str, int] = {}

    def bump(kind: str) -> str:
        counts[kind] = counts.get(kind, 0) + 1
        return f"[{kind}]"

    out = _EMAIL.sub(lambda m: bump("email"), text)
    out = _IBAN.sub(lambda m: bump("iban") if iban_ok(m.group(0)) else m.group(0), out)
    out = _CARD.sub(lambda m: bump("card") if luhn_ok(m.group(0)) else m.group(0), out)

    def _nid(m: re.Match[str]) -> str:
        num = _digits(m.group(1))
        if len(num) in (10, 13, 17):
            return m.group(0).replace(m.group(1), bump("nid"))
        return m.group(0)

    out = _NID_CTX.sub(_nid, out)
    out = _NID_BARE17.sub(lambda m: bump("nid"), out)
    out = _PHONE_BD.sub(lambda m: bump("phone"), out)
    out = _PHONE_INTL.sub(lambda m: bump("phone") if 8 <= len(_digits(m.group(0))) <= 15 else m.group(0), out)
    return out, counts


def scrub(text: str) -> ScrubResult:
    """Reject secrets, redact PII, flag prompt-injection as untrusted."""
    if looks_secret(text):
        return ScrubResult(text="", rejected=True, reject_reason="secret")
    redacted, counts = redact_pii(text)
    if looks_secret(redacted):
        return ScrubResult(text="", rejected=True, reject_reason="secret")
    return ScrubResult(text=redacted, untrusted=contains_prompt_injection(redacted), pii=counts)
