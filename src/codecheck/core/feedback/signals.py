"""A feedback signal: what went wrong, where, and a stable fingerprint. Ids are short labels, never names or sentences; only a user-reported note is free text."""

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from codecheck.shadow.scrub import scrub_text

MAX_VALUE = 500
KEY = re.compile(r"[a-z][a-z0-9_]{0,29}")
VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9,._-]{0,119}")  # a short label: a space, slash or # would let a name or a sentence in
SOURCE = re.compile(r"[a-z][a-z0-9-]{0,29}")


@dataclass(frozen=True, slots=True)
class Signal:
    kind: str
    source: str
    fingerprint: str
    detail: dict = field(default_factory=dict)
    judged: bool = False  # true: the model noticed it; false: a deterministic detector in code did
    context: dict = field(default_factory=dict)  # labels that help debugging but stay out of the fingerprint, so a repeat still dedupes


def _labels(kind: str, values: Mapping[str, str | int], what: str) -> dict:
    out = {}
    for key, value in values.items():
        if not KEY.fullmatch(str(key)):
            raise ValueError(f"signal {what} keys must be plain labels, got {key!r}")
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise TypeError(f"signal {what} {key!r} must be a string or an integer")
        if isinstance(value, str) and not (what == "id" and key == "note" and kind == "user-reported") and not VALUE.fullmatch(value):  # only the user's own note may be free text
            raise ValueError(f"signal {what} {key!r} must be a short label, never a name or a sentence")
        out[str(key)] = scrub_text(value)[:MAX_VALUE] if isinstance(value, str) else value
    return out


def make_signal(kind: str, source: str, ids: Mapping[str, str | int], *, judged: bool = False,
                context: Mapping[str, str | int] | None = None) -> Signal:
    if not SOURCE.fullmatch(source):
        raise ValueError(f"signal source must be a plain label, got {source!r}")
    detail = _labels(kind, ids, "id")
    ctx = _labels(kind, context or {}, "context")
    # The fingerprint covers the kind and every id, so the same failure dedupes across runs while two
    # different reports the user typed (their notes) stay two drafts. The context is left out on purpose.
    raw = kind + "\0" + "\0".join(f"{k}={detail[k]}" for k in sorted(detail))
    return Signal(kind, source, hashlib.sha256(raw.encode()).hexdigest()[:12], detail, judged, ctx)
