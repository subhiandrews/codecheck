import json

import pytest
from clihelp import call, make_ctx

from codecheck.shadow.report import _version_key, build_report, classify, render_html
from codecheck.shadow.store import ShadowStore

NOW = 1_800_000_000.0


def finding(fid, severity="warning", category="bug", inline=True):
    return {"type": "finding", "id": fid, "file": "a.py", "line": 3, "severity": severity, "category": category,
            "message": "SECRET-MESSAGE-TEXT", "inline": inline}


def outcome(fid, tid, **kw):
    return {"type": "outcome", "finding_id": fid, "thread_id": tid, "resolved": False, "outdated": False,
            "replies": [], "reactions": {}, **kw}


def seed(shadow, rid="aaaaaaaaaaaa", *, version="1.0.0", pr="o/r#7", mode="pr", ts=NOW - 100):
    shadow.append(rid, {"type": "run", "skill": "review-pr", "mode": mode, "repo": pr.split("#")[0], "pr": pr, "ts": ts,
                        "tool_version": version, "panel": [], "models": {}})


@pytest.mark.parametrize(("o", "matched", "state", "want"), [
    ({"verdict": "incorrect", "outdated": True}, False, "merged", "disputed"),
    ({"verdict": "preference"}, False, None, "disputed"),
    ({"reactions": {"THUMBS_DOWN": 1}, "resolved": True}, False, None, "disputed"),
    ({"reactions": {"CONFUSED": 1}}, False, None, "disputed"),
    ({"outdated": True}, False, None, "fixed"),
    ({"outdated": True, "verdict": "valid"}, False, None, "fixed"),
    ({"resolved": True}, False, None, "acknowledged"),
    ({"verdict": "partial"}, False, None, "acknowledged"),
    ({"reactions": {"THUMBS_UP": 2}}, False, None, "acknowledged"),
    (None, True, None, "acknowledged"),
    ({"replies": [{"author": "bob", "body": "hm"}]}, False, "merged", "discussed"),
    (None, False, "merged", "ignored"),
    (None, False, "closed", "ignored"),
    ({}, False, "open", "unknown"),
    (None, False, None, "unknown"),
])
def test_classify(o, matched, state, want):
    assert classify(o, matched, state) == want


def test_report_counts_outcomes_once_per_finding_and_leaves_ignored_out_of_agreement(tmp_path):
    shadow = ShadowStore(tmp_path)
    seed(shadow, "aaaaaaaaaaaa", version="1.9.3")
    for f in (finding("f1", "critical"), finding("f2"), finding("f3"), finding("f4", inline=False), finding("f5")):
        shadow.append("aaaaaaaaaaaa", f)
    shadow.append("aaaaaaaaaaaa", outcome("f1", "T1", outdated=True))
    shadow.append("aaaaaaaaaaaa", outcome("f2", "T2", reactions={"THUMBS_DOWN": 1}))
    shadow.append("aaaaaaaaaaaa", {"type": "decision", "event": "COMMENT", "incomplete": True, "search_unavailable": False})
    shadow.append("aaaaaaaaaaaa", {"type": "signals", "transcript": True, "tool_calls": 10, "tool_errors": 2,
                                   "tool_errors_by_tool": {"Grep": 2}, "retries": 1, "permission_denials": 0,
                                   "output_tokens": 50})
    shadow.append("aaaaaaaaaaaa", {"type": "pr_state", "pr": "o/r#7", "state": "merged"})
    seed(shadow, "bbbbbbbbbbbb", version="1.9.11", ts=NOW - 50)  # a re-review repeats f2 and f3
    shadow.append("bbbbbbbbbbbb", finding("f2"))
    shadow.append("bbbbbbbbbbbb", finding("f3"))
    shadow.append("bbbbbbbbbbbb", {"type": "human_comment", "thread_id": "H1", "path": "a.py", "line": 9,
                                   "author": "bob", "body": "x", "matches_finding": None})
    shadow.append("cccccccccccc", {"type": "headless_run", "pr": "o/r#7", "ok": True, "cost_usd": 0.5, "duration_s": 100})
    shadow.append("dddddddddddd", {"type": "headless_run", "pr": "o/r#8", "ok": False, "cost_usd": 1.5, "duration_s": 300})

    r = build_report(shadow, now=lambda: NOW)
    assert r["coverage"] == {"review_runs": 2, "pr_reviews": 2, "local_reviews": 0, "prs": 1,
                             "decisions": {"COMMENT": 1}, "incomplete": 1, "without_code_search": 0}
    assert r["findings"]["posted_inline_unique"] == 4 and r["findings"]["posted_inline"] == 6
    o = r["outcomes"]
    assert (o["fixed"], o["disputed"], o["ignored"], o["acknowledged"]) == (1, 1, 2, 0)
    assert o["agreement_rate"] == 0.5 and o["fixed_rate"] == 0.25
    assert r["outcomes_by_severity"]["critical"]["fixed"] == 1
    assert r["misses"] == {"human_comments": 1, "unmatched": 1, "unmatched_per_100": 100.0}
    assert r["cost"]["headless_runs"] == 2 and r["cost"]["failed"] == 1 and r["cost"]["total_usd"] == 2.0
    assert r["tools"]["tool_calls"] == 10 and r["tools"]["error_rate"] == 0.2 and r["tools"]["errors_by_tool"] == {"Grep": 2}
    assert list(r["by_version"]) == ["1.9.3", "1.9.11"]  # numeric order, not text order
    assert "SECRET-MESSAGE-TEXT" not in json.dumps(r)  # never a finding's text


def test_report_filters_by_repo_and_age(tmp_path):
    shadow = ShadowStore(tmp_path)
    seed(shadow, "aaaaaaaaaaaa", ts=NOW - 10 * 86400)
    seed(shadow, "bbbbbbbbbbbb", pr="x/y#1", ts=NOW - 100)
    assert build_report(shadow, since_days=1, now=lambda: NOW)["coverage"]["review_runs"] == 1
    assert build_report(shadow, repo="o/r", now=lambda: NOW)["coverage"]["review_runs"] == 1
    assert build_report(shadow, repo="o/r", since_days=1, now=lambda: NOW)["coverage"]["review_runs"] == 0
    shadow.append("cccccccccccc", {"type": "headless_run", "pr": "o/r#7", "ok": True, "cost_usd": 0.5, "ts": NOW - 100})
    shadow.append("dddddddddddd", {"type": "headless_run", "pr": "x/y#1", "ok": True, "cost_usd": 2.0, "ts": NOW - 10 * 86400})
    assert build_report(shadow, repo="o/r", now=lambda: NOW)["cost"]["total_usd"] == 0.5  # matched by the pr's repo
    assert build_report(shadow, repo="O/R", now=lambda: NOW)["cost"]["total_usd"] == 0.5  # GitHub names ignore case
    assert build_report(shadow, since_days=1, now=lambda: NOW)["cost"]["total_usd"] == 0.5


def test_report_survives_a_malformed_handoff(tmp_path):
    shadow = ShadowStore(tmp_path)
    seed(shadow)
    (shadow.handoff_dir("aaaaaaaaaaaa") / "handoff.json").write_text(json.dumps({"transcript": True, "signals": {
        "tool_calls": "many", "tool_errors": None, "agents": [{"turns": "x", "output_tokens": None}, 7]}}))
    tools = build_report(shadow, now=lambda: NOW)["tools"]
    assert tools["tool_calls"] == 0 and tools["tool_errors"] == 0 and tools["runs_with_transcript"] == 1


def test_report_falls_back_to_the_handoff_signals_of_older_runs(tmp_path):
    shadow = ShadowStore(tmp_path)
    seed(shadow)
    folder = shadow.handoff_dir("aaaaaaaaaaaa")
    (folder / "handoff.json").write_text(json.dumps({"transcript": True, "signals": {
        "tool_calls": 4, "tool_errors": [{"agent": "a", "tool": "Read", "error": "boom"}], "retries": 0,
        "permission_denials": 0, "agents": [{"tool_calls": 4, "tool_errors": 1, "turns": 3, "output_tokens": 9}]}}))
    tools = build_report(shadow, now=lambda: NOW)["tools"]
    assert tools["tool_calls"] == 4 and tools["errors_by_tool"] == {"Read": 1} and tools["output_tokens"] == 9


def test_html_escapes_every_value():
    report = {"filter": {"repo": "<b>o/r</b>", "since_days": None}, "coverage": {"decisions": {"<script>": 1}},
              "outcomes": {}, "outcomes_by_severity": {"<x>": {}}, "outcomes_by_category": {}, "misses": {},
              "cost": {}, "tools": {}, "by_version": {}}
    page = render_html(report)
    assert "<script" not in page and "<b>o/r" not in page and "&lt;script&gt;" in page and "&lt;x&gt;" in page


def test_cli_report_writes_html_and_needs_telemetry(tmp_path):
    ctx = make_ctx(tmp_path, tmp_path)
    seed(ctx.shadow)
    code, out = call(ctx, "shadow", "report", "--html", str(tmp_path / "out" / "r.html"))
    assert code == 0 and out["coverage"]["review_runs"] == 1 and (tmp_path / "out" / "r.html").is_file()
    assert (tmp_path / "out" / "r.html").stat().st_mode & 0o777 == 0o600
    for bad in ("0", "-1", "nan", "inf"):
        code, out = call(ctx, "shadow", "report", "--since", bad)
        assert code == 1 and "--since" in out["error"], bad
    code, out = call(make_ctx(tmp_path / "off", tmp_path, telemetry=False), "shadow", "report")
    assert code == 1 and "telemetry is off" in out["error"]


def test_report_survives_odd_imported_values(tmp_path):
    shadow = ShadowStore(tmp_path)
    seed(shadow)
    shadow.append("eeeeeeeeeeee", {"type": "run", "skill": ["review-pr"], "mode": "pr", "pr": "o/r#9", "ts": NOW})
    shadow.append("dddddddddddd", {"type": "run", "mode": "pr", "pr": "o/r#10", "ts": NOW})  # no skill key at all
    shadow.append("ffffffffffff", {"type": "run", "skill": "review-pr", "mode": "pr", "pr": "o/r#8", "ts": NOW,
                                   "tool_version": "1.\u00b2.0"})
    shadow.append("ffffffffffff", {"type": "headless_run", "pr": "o/r#8", "cost_usd": float("nan"), "duration_s": True})
    shadow.append("ffffffffffff", {"type": "headless_run", "pr": "o/r#8", "cost_usd": 10**400, "duration_s": 1e308})
    shadow.append("ffffffffffff", {"type": "headless_run", "pr": "o/r#8", "cost_usd": 1e308})
    seeded = ShadowStore(tmp_path / "seed-only")
    seed(seeded)
    before = build_report(seeded, now=lambda: NOW)["coverage"]["review_runs"]
    shadow.append("ffffffffffff", {"type": "signals", "transcript": True, "tool_calls": 5, "tool_errors": 10**400})
    # a huge error count over a few calls: the rate would overflow a float
    report = build_report(shadow, now=lambda: NOW)
    # the list skill is left out; no skill counts, as runs recorded before `skill` existed do; ffff counts
    assert report["coverage"]["review_runs"] == before + 2
    assert "1.\u00b2.0" in report["by_version"] and report["cost"]["with_cost"] == 0  # NaN cost and bool duration dropped
    assert report["cost"]["duration_p50_s"] is None
    json.loads(json.dumps(report, allow_nan=False))  # still one valid JSON document


def test_version_key_orders_numerically_and_never_raises():
    assert _version_key("1.10.0") > _version_key("1.9.12")
    assert _version_key("1.\u00b2") == (1, -1) and _version_key("1." + "9" * 5000) == (1, -1)
