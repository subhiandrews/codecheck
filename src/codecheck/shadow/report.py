"""Summarise the local store: coverage, what became of posted findings, cost, and tool failures, by code-check version.

Reads only counts, labels and ids (never a finding's message, a diff or a transcript), so the result can be shared.
Outcome classes for a posted (inline) finding of a PR review:
  disputed      a verdict `incorrect` or `preference`, or a THUMBS_DOWN or CONFUSED reaction
  fixed         the lines it was anchored to changed afterwards (an outdated thread)
  acknowledged  resolved, verdict `valid` or `partial`, a THUMBS_UP, or a human comment that made the same point
  discussed     replies but no decision
  ignored       no signal, and the PR is merged or closed
  unknown       no signal, and the PR is open or its state was never collected
Agreement is (fixed + acknowledged) / (fixed + acknowledged + disputed); `ignored` is not disagreement.
"""

import html
import json
import math
import time
from collections.abc import Callable

from codecheck.shadow.export import run_feedback
from codecheck.shadow.store import ShadowStore
from codecheck.shadow.transcripts import signal_counts

CLASSES = ("fixed", "acknowledged", "disputed", "discussed", "ignored", "unknown")
_DECIDED = ("fixed", "acknowledged", "disputed")
_NEGATIVE = ("THUMBS_DOWN", "CONFUSED")
_REVIEW_SKILLS = {"review-pr", "review-local", None}
MAX_CATEGORIES = 15
MAX_NUM = 1e12  # no real cost or duration comes near it, so no sum of them can overflow to inf


def classify(outcome: dict | None, matched_by_human: bool, pr_state: str | None) -> str:
    """One class per posted finding: a negative verdict or reaction wins, then an outdated thread, then positive signals,
    then replies."""
    o = outcome or {}
    verdict = o.get("verdict")
    reactions = o.get("reactions") if isinstance(o.get("reactions"), dict) else {}
    if verdict in ("incorrect", "preference") or any(reactions.get(r) for r in _NEGATIVE):
        return "disputed"
    if o.get("outdated"):
        return "fixed"
    if verdict in ("valid", "partial") or o.get("resolved") or reactions.get("THUMBS_UP") or matched_by_human:
        return "acknowledged"
    if o.get("replies"):
        return "discussed"
    return "ignored" if pr_state in ("merged", "closed") else "unknown"


def _rate(num: int, den: int) -> float | None:
    return round(num / den, 3) if den else None


def _tally(counts: dict[str, int]) -> dict:
    decided = sum(counts.get(c, 0) for c in _DECIDED)
    return {**{c: counts.get(c, 0) for c in CLASSES},
            "agreement_rate": _rate(counts.get("fixed", 0) + counts.get("acknowledged", 0), decided),
            "fixed_rate": _rate(counts.get("fixed", 0), sum(counts.get(c, 0) for c in CLASSES))}


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def _int(value) -> int:
    """A count from a record; an imported one can be any size, and dividing a huge int by another overflows."""
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_NUM else 0


def _from_handoff(shadow: ShadowStore, run_id: str) -> dict | None:
    """Counts from the hand-off folder of a run recorded before runs carried a `signals` record."""
    if not shadow.has_handoff(run_id):
        return None
    try:
        data = json.loads((shadow.root / f"{run_id}.handoff" / "handoff.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    signals = data.get("signals")
    return signal_counts(signals if isinstance(signals, dict) else None, transcript=bool(data.get("transcript")))




def _num(value) -> float | None:
    """A finite number within MAX_NUM; an imported record can hold NaN, inf or an int too large for a float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, int):
        return float(value) if -MAX_NUM <= value <= MAX_NUM else None  # compared as ints: float() of a huge one raises
    return value if math.isfinite(value) and abs(value) <= MAX_NUM else None


def _version_key(version: str) -> tuple:
    return tuple(int(p) if p.isascii() and p.isdecimal() and len(p) < 10 else -1 for p in version.split("."))


def build_report(shadow: ShadowStore, *, repo: str | None = None, since_days: float | None = None,
                 now: Callable[[], float] = time.time) -> dict:
    cutoff = now() - since_days * 86400 if since_days else None
    feedback = run_feedback(shadow)
    runs = {rid: shadow.read(rid) for rid in shadow.ordered_run_ids()}

    def wanted(rec: dict | None) -> bool:
        if rec is None:
            return False
        if repo and str(rec.get("repo")).casefold() != repo.casefold() \
                and not str(rec.get("pr") or "").casefold().startswith(f"{repo.casefold()}#"):
            return False  # GitHub names ignore case
        ts = rec.get("ts")
        return cutoff is None or (isinstance(ts, (int, float)) and ts >= cutoff)

    pr_state: dict[str, str] = {}
    for recs in runs.values():  # oldest first, so the newest state wins
        for r in recs:
            if r.get("type") == "pr_state" and isinstance(r.get("pr"), str):
                pr_state[r["pr"]] = r.get("state")

    cov = {"review_runs": 0, "pr_reviews": 0, "local_reviews": 0, "prs": 0, "decisions": {}, "incomplete": 0,
           "without_code_search": 0}
    prs: set[str] = set()
    severities: dict[str, int] = {}
    total_findings = inline = 0
    labels: dict[tuple[str, str], tuple[str, str, str, str]] = {}  # (pr, id) -> (class, severity, category, version)
    humans_total = humans_unmatched = 0
    sig = {"runs": 0, "runs_with_transcript": 0, "tool_calls": 0, "tool_errors": 0, "retries": 0,
           "permission_denials": 0, "output_tokens": 0}
    by_tool: dict[str, int] = {}
    versions: dict[str, dict] = {}
    costs: list[float] = []
    durations: list[float] = []
    headless = headless_failed = 0

    for rid, recs in runs.items():
        for h in (r for r in recs if r.get("type") == "headless_run"):
            if not wanted(h):
                continue
            headless += 1
            headless_failed += h.get("ok") is False
            if (cost := _num(h.get("cost_usd"))) is not None:
                costs.append(cost)
            if (duration := _num(h.get("duration_s"))) is not None:
                durations.append(duration)
        run = next((r for r in recs if r.get("type") == "run"), None)
        skill = run.get("skill") if run else None
        if not wanted(run) or not isinstance(skill, (str, type(None))) or skill not in _REVIEW_SKILLS:
            continue
        version = str(run.get("tool_version") or "unknown")
        v = versions.setdefault(version, {"runs": 0, "outcomes": {}, "tool_calls": 0, "tool_errors": 0})
        v["runs"] += 1
        cov["review_runs"] += 1
        pr = run.get("pr") if isinstance(run.get("pr"), str) and run.get("mode") == "pr" else None
        if pr:
            cov["pr_reviews"] += 1
            prs.add(pr)
        else:
            cov["local_reviews"] += 1
        decision = next((r for r in reversed(recs) if r.get("type") == "decision"), None)
        if decision:
            event = str(decision.get("event"))
            cov["decisions"][event] = cov["decisions"].get(event, 0) + 1
            cov["incomplete"] += bool(decision.get("incomplete"))
            cov["without_code_search"] += bool(decision.get("search_unavailable"))
        signals = next((r for r in reversed(recs) if r.get("type") == "signals"), None) or _from_handoff(shadow, rid)
        if signals:
            sig["runs"] += 1
            if signals.get("transcript"):
                sig["runs_with_transcript"] += 1
                for key in ("tool_calls", "tool_errors", "retries", "permission_denials", "output_tokens"):
                    sig[key] += _int(signals.get(key))
                v["tool_calls"] += _int(signals.get("tool_calls"))
                v["tool_errors"] += _int(signals.get("tool_errors"))
                errors = signals.get("tool_errors_by_tool")
                for tool, n in (errors.items() if isinstance(errors, dict) else ()):
                    by_tool[str(tool)] = by_tool.get(str(tool), 0) + _int(n)
        outcomes, humans = feedback.get(rid, ({}, {}))
        if pr:
            humans_total += len(humans)
            humans_unmatched += sum(1 for h in humans.values() if not h.get("matches_finding"))
        for f in (r for r in recs if r.get("type") == "finding" and isinstance(r.get("id"), str)):
            total_findings += 1
            sev = str(f.get("severity") or "unknown")
            severities[sev] = severities.get(sev, 0) + 1
            if not (pr and f.get("inline")):
                continue  # only an inline comment on a PR can be answered
            inline += 1
            cls = classify(outcomes.get(f["id"]), any(h.get("matches_finding") == f["id"] for h in humans.values()),
                           pr_state.get(pr))
            key = (pr, f["id"])  # a re-review repeats a finding: count it once; a decided class beats an undecided one
            if key not in labels or cls in _DECIDED or labels[key][0] not in _DECIDED:
                labels[key] = (cls, sev, str(f.get("category") or "other"), version)
    cov["prs"] = len(prs)

    overall: dict[str, int] = {}
    by_sev: dict[str, dict[str, int]] = {}
    by_cat: dict[str, dict[str, int]] = {}
    for cls, sev, cat, version in labels.values():
        for bucket in (overall, by_sev.setdefault(sev, {}), by_cat.setdefault(cat, {}), versions[version]["outcomes"]):
            bucket[cls] = bucket.get(cls, 0) + 1
    top_cats = sorted(by_cat.items(), key=lambda kv: (-sum(kv[1].values()), kv[0]))[:MAX_CATEGORIES]
    return {
        "filter": {"repo": repo, "since_days": since_days},
        "coverage": cov,
        "findings": {"total": total_findings, "by_severity": dict(sorted(severities.items())),
                     "posted_inline": inline, "posted_inline_unique": len(labels)},
        "outcomes": _tally(overall),
        "outcomes_by_severity": {s: _tally(c) for s, c in sorted(by_sev.items())},
        "outcomes_by_category": {c: _tally(n) for c, n in top_cats},
        "misses": {"human_comments": humans_total, "unmatched": humans_unmatched,
                   "unmatched_per_100": _rate(humans_unmatched * 100, humans_total)},
        "cost": {"headless_runs": headless, "failed": headless_failed, "with_cost": len(costs),
                 "total_usd": round(sum(costs), 2), "mean_usd": round(sum(costs) / len(costs), 3) if costs else None,
                 "duration_p50_s": _pct(durations, 0.5), "duration_p95_s": _pct(durations, 0.95)},
        "tools": {**sig, "error_rate": _rate(sig["tool_errors"], sig["tool_calls"]),
                  "errors_by_tool": dict(sorted(by_tool.items(), key=lambda kv: (-kv[1], kv[0])))},
        "by_version": {ver: {"runs": v["runs"], **_tally(v["outcomes"]),
                             "tool_error_rate": _rate(v["tool_errors"], v["tool_calls"])}
                       for ver, v in sorted(versions.items(), key=lambda kv: _version_key(kv[0]))},
    }


def _cell(value) -> str:
    if isinstance(value, dict):
        value = ", ".join(f"{k}: {v}" for k, v in value.items())
    return html.escape("" if value is None else str(value))


def _table(title: str, rows: dict, cols: tuple[str, ...]) -> str:
    head = "".join(f"<th>{html.escape(c)}</th>" for c in ("", *cols))
    body = "".join(f"<tr><th>{html.escape(str(name))}</th>" + "".join(f"<td>{_cell(row.get(c))}</td>" for c in cols)
                   + "</tr>" for name, row in rows.items())
    return f"<h2>{html.escape(title)}</h2>\n<table><tr>{head}</tr>{body}</table>"


def _pairs(title: str, data: dict) -> str:
    return _table(title, {k: {"value": v} for k, v in data.items()}, ("value",))


def render_html(report: dict) -> str:
    """A static page with no scripts or external resources; every value is escaped."""
    cls_cols = (*CLASSES, "agreement_rate", "fixed_rate")
    f = report["filter"]
    scope = ", ".join(x for x in (f.get("repo") and f"repo {f['repo']}",
                                  f.get("since_days") and f"last {f['since_days']} days") if x) or "whole store"
    head = ("<!DOCTYPE html><html><head><meta charset='utf-8'><title>code-check report</title><style>"
            "body{font:14px system-ui,sans-serif;margin:2rem;max-width:80rem}"
            "table{border-collapse:collapse;margin-bottom:1.5rem}th,td{border:1px solid #ccc;padding:.25rem .6rem;"
            "text-align:right}tr>th:first-child{text-align:left}</style></head><body>")
    intro = (f"<h1>code-check report</h1><p>{html.escape(scope)}. Agreement = (fixed + acknowledged) / "
             "(fixed + acknowledged + disputed); ignored findings are not counted as disagreement.</p>")
    return "\n".join((
        head,
        intro,
        _pairs("Coverage", report["coverage"]),
        _table("Outcomes of posted findings", {"all": report["outcomes"]}, cls_cols),
        _table("By severity", report["outcomes_by_severity"], cls_cols),
        _table("By category", report["outcomes_by_category"], cls_cols),
        _pairs("Human comments no finding matched", report["misses"]),
        _pairs("Cost (headless runs)", report["cost"]),
        _pairs("Tool calls (from transcripts)", report["tools"]),
        _table("By code-check version", report["by_version"], ("runs", *cls_cols, "tool_error_rate")),
        "</body></html>",
    ))
