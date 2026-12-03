import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from fakes import FakeRunner
from test_eval_live import PROBE, LiveRunner, _command, _ctx
from test_eval_replay import make_case, source  # noqa: F401 - source is a fixture

from codecheck.errors import CodeCheckError
from codecheck.evals import bench
from codecheck.evals.replay import build_repo


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def upstream(tmp_path, git_env):
    """A host directory holding `o/r.git`, whose main moved on after the PR branched."""
    src = tmp_path / "src"
    src.mkdir()
    git(src, "init", "-q", "-b", "main")
    (src / "calc.py").write_text("def one():\n    return 1\n")
    git(src, "add", "-A")
    git(src, "commit", "-qm", "base")
    fork_point = git(src, "rev-parse", "HEAD").strip()
    git(src, "checkout", "-qb", "feature")
    (src / "calc.py").write_text("def one():\n    return 2\n")
    git(src, "commit", "-qam", "change")
    head = git(src, "rev-parse", "HEAD").strip()
    git(src, "checkout", "-q", "main")
    (src / "other.py").write_text("x = 1\n")
    git(src, "add", "-A")
    git(src, "commit", "-qm", "main moves on")
    tip = git(src, "rev-parse", "HEAD").strip()
    host = tmp_path / "host"
    (host / "o").mkdir(parents=True)
    git(tmp_path, "clone", "-q", "--bare", str(src), str(host / "o" / "r.git"))
    return {"host": str(host), "fork_point": fork_point, "head": head, "tip": tip}


def entry(upstream, **over):
    return {"nwo": "o/r", "pr_number": 7, "base": upstream["tip"], "head": upstream["head"], **over}


def ctx_for(tmp_path, fake=None):
    return _ctx(tmp_path, LiveRunner(fake or FakeRunner()))


# --- cases -------------------------------------------------------------------------------------------------------


def test_a_reviewbench_case_uses_the_merge_base_and_rebuilds(tmp_path, upstream):
    ctx = ctx_for(tmp_path)
    built = bench.reviewbench_cases(ctx, [entry(upstream)], tmp_path / "clones", mirror=str(tmp_path / "no-mirror"),
                                    upstream=upstream["host"])
    assert built["failed"] == []
    [case] = built["cases"]
    assert case["name"] == f"o_r_7-{upstream['head'][:8]}"  # the benchmark's own PR key
    assert case["base"] == upstream["fork_point"]  # the manifest's base is the tip of main, not an ancestor of the head
    assert case["bench"] == {"kind": "reviewbench", "repo": "https://github.com/o/r", "pr_number": 7, "base": upstream["tip"]}
    assert "return 2" in case["diff"] and "other.py" not in case["diff"]
    work = tmp_path / "work"
    work.mkdir()
    repo = build_repo(ctx, case, work)  # the replay accepts the case as built
    assert git(repo, "rev-parse", "HEAD").strip() == upstream["head"]


def test_the_mirror_is_tried_before_upstream(tmp_path, upstream):
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    git(tmp_path, "clone", "-q", "--bare", f"{upstream['host']}/o/r.git", str(mirror / "o_r.git"))
    ctx = ctx_for(tmp_path)
    built = bench.reviewbench_cases(ctx, [entry(upstream)], tmp_path / "clones", mirror=str(mirror), upstream="/no/such/host")
    assert built["failed"] == [] and len(built["cases"]) == 1
    fetches = [call for call in ctx.runner.git_calls if "fetch" in call]
    assert len(fetches) == 1 and str(mirror / "o_r.git") in fetches[0]


def test_an_entry_that_cannot_be_built_is_listed_and_the_rest_still_build(tmp_path, upstream):
    entries = [entry(upstream, head="0" * 40), entry(upstream, nwo="-x/r"), entry(upstream, base="abc"),
               entry(upstream, pr_number=True), entry(upstream)]
    built = bench.reviewbench_cases(ctx_for(tmp_path), entries, tmp_path / "clones", mirror=str(tmp_path / "none"),
                                    upstream=upstream["host"])
    assert len(built["cases"]) == 1
    assert len(built["failed"]) == 4
    assert "could not fetch" in built["failed"][0]


def test_a_manifest_that_is_not_a_list_of_objects_is_refused(tmp_path):
    with pytest.raises(CodeCheckError, match="JSON list"):
        bench.reviewbench_cases(ctx_for(tmp_path), {"nwo": "o/r"}, tmp_path / "clones")


def test_a_martian_case_reads_the_commits_from_the_host(tmp_path, upstream):
    pr = {"base": {"sha": upstream["tip"]}, "head": {"sha": upstream["head"]}}
    fake = FakeRunner().on("gh", "api", "repos/o/r/pulls/3", stdout=json.dumps(pr))
    golden = [{"url": "https://github.com/o/r/pull/3", "comments": []}, {"url": "https://example.com/o/r/pull/3"}]
    built = bench.martian_cases(ctx_for(tmp_path, fake), golden, tmp_path / "clones", upstream=upstream["host"])
    [case] = built["cases"]
    assert case["name"] == "o_r_3" and case["base"] == upstream["fork_point"]
    assert case["bench"]["url"] == "https://github.com/o/r/pull/3"
    assert len(built["failed"]) == 1 and "not a GitHub pull request URL" in built["failed"][0]


def test_a_martian_pr_the_host_does_not_return_is_listed(tmp_path, upstream):
    fake = FakeRunner().on("gh", "api", "repos/o/r/pulls/3", stdout="not found", returncode=1)
    built = bench.martian_cases(ctx_for(tmp_path, fake), [{"url": "https://github.com/o/r/pull/3"}], tmp_path / "clones")
    assert built["cases"] == [] and "could not read the pull request" in built["failed"][0]


# --- export ------------------------------------------------------------------------------------------------------

HEAD, BASE = "a" * 40, "b" * 40
CASE = {"name": "o_r_7-aaaaaaaa", "head": HEAD, "base": "c" * 40,
        "bench": {"kind": "reviewbench", "repo": "https://github.com/o/r", "pr_number": 7, "base": BASE}}
KEPT = {"file": "./calc.py", "line": 2, "severity": "warning", "category": "bug", "message": "returns 2, not 1"}


def result(**over):
    return {"name": CASE["name"], "got": [KEPT], "claude": {"ok": True, "summary": "", "cost_usd": 1.5}, **over}


def test_export_writes_kept_and_raw_findings_in_the_judge_format(tmp_path):
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    raw = {"reviewers": {"skeptic": {"findings": [KEPT, {"file": "calc.py", "line": 0, "message": "no line"}]},
                         "lang-python": [{"file": "calc.py", "line": 9, "severity": "suggestion", "category": "style",
                                          "message": "rename"}, "junk"]}}
    (raw_dir / "o_r_7-aaaaaaaa.raw.json").write_text(json.dumps(raw))
    out = bench.export([result()], [CASE], raw_dir, tmp_path / "out")
    assert out["exported"] == [CASE["name"]] and out["failed"] == [] and out["findings"] == {"kept": 1, "raw": 2}
    kept = json.loads((tmp_path / "out" / "kept" / "o_r_7-aaaaaaaa.json").read_text())
    assert kept == {"pr": {"repo": "https://github.com/o/r", "pr_number": 7, "base": BASE, "head": HEAD},
                    "agent": "code-check", "usage": {"cost_usd": 1.5},
                    "findings": [{"producer": "code-check", "file": "calc.py", "start_line": 2, "end_line": 2,
                                  "message": "returns 2, not 1"}]}
    raw_out = json.loads((tmp_path / "out" / "raw" / "o_r_7-aaaaaaaa.json").read_text())
    assert [f["producer"] for f in raw_out["findings"]] == ["lang-python", "skeptic"] and "usage" not in raw_out
    index = json.loads((tmp_path / "out" / "index.json").read_text())
    assert index[CASE["name"]] == {"cost_usd": 1.5, "kept": [{"producer": "code-check", "severity": "warning", "category": "bug"}],
                                   "raw": [{"producer": "lang-python", "severity": "suggestion", "category": "style"},
                                           {"producer": "skeptic", "severity": "warning", "category": "bug"}]}


@pytest.mark.parametrize("over", [{"error": "claude run failed"}, {"claude": {"ok": False}}, {"got": None}])
def test_a_failed_review_gets_no_file_and_is_listed(tmp_path, over):
    out = bench.export([result(**over)], [CASE], None, tmp_path / "out")
    assert out["exported"] == [] and out["failed"][0]["name"] == CASE["name"]
    assert not (tmp_path / "out" / "kept").exists()


def test_a_clean_review_is_exported_with_no_findings(tmp_path):
    bench.export([result(got=[])], [CASE], None, tmp_path / "out")
    assert json.loads((tmp_path / "out" / "kept" / "o_r_7-aaaaaaaa.json").read_text())["findings"] == []


def test_export_refuses_two_runs_in_one_file_and_unknown_cases(tmp_path):
    with pytest.raises(CodeCheckError, match="more than one result"):
        bench.export([result(), result()], [CASE], None, tmp_path / "out")
    assert not (tmp_path / "out").exists()  # refused before anything is written, so the same --out can be used again
    with pytest.raises(CodeCheckError, match="not a benchmark case"):
        bench.export([result(), result(name="other")], [CASE], None, tmp_path / "out")
    assert not (tmp_path / "out").exists()
    incomplete = {**CASE, "bench": {"kind": "reviewbench", "repo": "https://github.com/o/r"}}
    with pytest.raises(CodeCheckError, match="lacks the benchmark's"):
        bench.export([result()], [incomplete], None, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_export_refuses_a_directory_that_already_holds_an_export(tmp_path):
    bench.export([result()], [CASE], None, tmp_path / "out")
    # Otherwise a case that failed this time would keep its file from last time and be judged.
    with pytest.raises(CodeCheckError, match="already holds an export"):
        bench.export([result(error="claude run failed")], [CASE], None, tmp_path / "out")


def test_a_review_without_a_raw_file_is_still_exported_and_listed(tmp_path):
    (tmp_path / "raw").mkdir()
    out = bench.export([result()], [CASE], tmp_path / "raw", tmp_path / "out")
    assert out["exported"] == [CASE["name"]] and out["raw_missing"] == [CASE["name"]] and out["findings"] == {"kept": 1, "raw": 0}
    assert (tmp_path / "out" / "kept" / "o_r_7-aaaaaaaa.json").exists() and not (tmp_path / "out" / "raw").exists()


# --- report ------------------------------------------------------------------------------------------------------


def judged(*findings):
    return [{"pr_key": "pr1", "candidate_findings": [{"status": s, "covered_golden_indices": c} for s, c in findings]}]


@pytest.fixture
def golden(tmp_path):
    items = [{"tp_fp": "tp", "severity": "high"}, {"tp_fp": "tp", "severity": "low"}, {"tp_fp": "fp", "severity": "low"},
             {"tp_fp": "tp", "severity": "high"}]
    (tmp_path / "pr1.json").write_text(json.dumps({"findings": items}))
    return tmp_path


def test_report_counts_precision_by_severity_and_recall(golden):
    index = {"pr1": {"cost_usd": 2.0, "kept": [{"producer": "code-check", "severity": "critical", "category": "bug"},
                                               {"producer": "code-check", "severity": "suggestion", "category": "style"},
                                               {"producer": "code-check", "severity": "suggestion", "category": "style"},
                                               {"producer": "code-check", "severity": "warning", "category": "bug"}]},
             "pr2": {"cost_usd": 9.0, "kept": []}}
    details = judged(("matched_tp", [0]), ("matched_fp", [2]), ("novel_fp", []), ("novel_tp", []))
    out = bench.report(details, index, "kept", golden)
    assert (out["prs"], out["prs_not_judged"], out["findings"], out["findings_per_pr"]) == (1, ["pr2"], 4, 4.0)
    assert out["grounded_precision"] == 0.5 and out["augmented_precision"] == 0.5
    assert out["cost_usd"] == 2.0 and out["cost_per_pr"] == 2.0  # a PR the judge did not score is not in the cost
    assert out["by_severity"]["suggestion"]["matched_fp"] == 1 and out["by_severity"]["suggestion"]["novel_fp"] == 1
    assert out["by_severity"]["critical"]["grounded_precision"] == 1.0
    # A golden false positive is never something to find: index 2 is covered and still not counted.
    assert out["recall"] == {"all": {"golden_tp": 3, "found": 1, "recall": 0.3333},
                             "high": {"golden_tp": 2, "found": 1, "recall": 0.5}}
    assert "by_role" not in out


def test_report_by_role_shows_what_the_panel_finds_without_each_role(golden):
    index = {"pr1": {"cost_usd": None, "raw": [{"producer": "skeptic", "severity": "warning", "category": "bug"},
                                               {"producer": "architect", "severity": "warning", "category": "bug"},
                                               {"producer": "architect", "severity": "critical", "category": "bug"}]}}
    details = judged(("matched_tp", [0]), ("novel_fp", [0]), ("matched_tp", [3]))
    out = bench.report(details, index, "raw", golden)
    assert out["cost_usd"] == 0 and out["cost_per_pr"] is None
    assert out["recall"]["high"]["found"] == 2
    skeptic, architect = out["by_role"]["skeptic"], out["by_role"]["architect"]
    assert skeptic["alone"]["high"]["found"] == 1 and skeptic["panel_without"]["high"]["found"] == 2  # all found twice
    assert architect["alone"]["high"]["found"] == 2 and architect["panel_without"]["high"]["found"] == 1
    assert architect["findings"] == 2 and architect["novel_fp"] == 1


def test_report_refuses_details_that_do_not_line_up_with_the_export():
    index = {"pr1": {"kept": [{"producer": "code-check", "severity": "warning", "category": "bug"}]}}
    with pytest.raises(CodeCheckError, match="do not line up"):
        bench.report(judged(("matched_tp", [0]), ("novel_fp", [])), index, "kept")
    with pytest.raises(CodeCheckError, match="unknown status"):
        bench.report(judged(("maybe", [])), index, "kept")
    with pytest.raises(CodeCheckError, match="do not line up"):
        bench.report(judged(("matched_tp", [])), index, "raw")


@pytest.mark.parametrize("index", [{"pr1": []}, {"pr1": {"kept": ["x"]}}])
def test_report_refuses_a_malformed_index(index):
    with pytest.raises(CodeCheckError):
        bench.report(judged(("novel_fp", [])), index, "kept")


def test_report_takes_an_odd_severity_as_a_label():
    out = bench.report(judged(("novel_fp", [["x"]])), {"pr1": {"kept": [{"severity": ["a"]}]}}, "kept")
    assert out["findings"] == 1 and list(out["by_severity"]) == ["['a']"]


def test_report_refuses_a_golden_file_that_is_not_an_object(tmp_path):
    (tmp_path / "pr1.json").write_text("[]")
    index = {"pr1": {"kept": [{"producer": "code-check", "severity": "warning", "category": "bug"}]}}
    with pytest.raises(CodeCheckError, match="no list of findings"):
        bench.report(judged(("novel_fp", "nope")), index, "kept", tmp_path)
    with pytest.raises(CodeCheckError, match="not in the judge's"):
        bench.report(judged(("novel_fp", "nope")), index, "kept")


def test_fetches_never_wait_for_a_login_and_have_a_time_limit(tmp_path, upstream):
    seen = []

    class Recording(LiveRunner):
        def run(self, args, *, input=None, cwd=None, timeout=None):
            seen.append((list(args), timeout))
            return super().run(args, input=input, cwd=cwd, timeout=timeout)

    ctx = _ctx(tmp_path, Recording(FakeRunner()))
    bench.reviewbench_cases(ctx, [entry(upstream)], tmp_path / "clones", mirror=str(tmp_path / "none"), upstream=upstream["host"])
    fetches = [(argv, timeout) for argv, timeout in seen if "fetch" in argv]
    assert fetches and all("GIT_TERMINAL_PROMPT=0" in argv and timeout == bench.FETCH_TIMEOUT for argv, timeout in fetches)


# --- command line ------------------------------------------------------------------------------------------------


def test_main_exports_then_reports(tmp_path, capsys):
    clone = tmp_path / "clone"
    clone.mkdir()
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps([{**CASE, "repo": "o/r", "clone": str(clone), "diff": "", "comments": []}]))
    results = tmp_path / "results.jsonl"
    results.write_text(json.dumps(result()) + "\n")
    assert bench.main(["export", "--cases", str(cases), "--results", str(results), "--out", str(tmp_path / "out")]) == 0
    assert json.loads(capsys.readouterr().out)["findings"]["kept"] == 1
    details = tmp_path / "results.details.json"
    details.write_text(json.dumps([{"pr_key": CASE["name"], "candidate_findings": [{"status": "novel_tp", "covered_golden_indices": []}]}]))
    assert bench.main(["report", "--details", str(details), "--export", str(tmp_path / "out")]) == 0
    assert json.loads(capsys.readouterr().out)["augmented_precision"] == 1.0
    assert bench.main(["report", "--details", str(tmp_path / "none.json"), "--export", str(tmp_path / "out")]) == 1
    assert "error" in json.loads(capsys.readouterr().out)


# --- aggregate ---------------------------------------------------------------------------------------------------

AGG_FOUND = {"file": "calc.py", "line": 2, "severity": "warning", "category": "bug", "message": "returns 2, not 1"}


class AggregatingRunner(LiveRunner):
    """Real git and the real code-check CLI; a fake `claude` that writes the aggregator file into the RUN_DIR its
    prompt names and records what the reviewer files held at that moment."""

    def __init__(self, fake, output):
        super().__init__(fake)
        self.output, self.seen = output, None

    def run(self, args, *, input=None, cwd=None, timeout=None):
        cmd = _command(args)
        if cmd[:1] == [sys.executable]:
            return self.real.run(args, input=input, cwd=cwd, timeout=timeout)
        if cmd[:1] == ["claude"] and "RUN_DIR=" in cmd[cmd.index("-p") + 1]:
            run_dir = Path(re.search(r"RUN_DIR=([^`]+)`", cmd[cmd.index("-p") + 1]).group(1))
            fdir = run_dir / "findings"
            self.seen = {p.stem: json.loads(p.read_text()) for p in fdir.glob("*.json")}
            if self.output is not None:
                (fdir / "aggregator.json").write_text(json.dumps(self.output))
        return super().run(args, input=input, cwd=cwd, timeout=timeout)


OK = json.dumps({"type": "result", "is_error": False, "result": "done: 1 kept, 0 dropped", "total_cost_usd": 0.25})


@pytest.fixture
def agg(tmp_path, source, monkeypatch):  # noqa: F811 - `source` is the replay tests' fixture
    """A case, a plugin checkout, and a saved review whose panel is what `context --full` plans for that case."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # no user config can change the panel
    plugin = tmp_path / "plugin"
    (plugin / "agents").mkdir(parents=True)
    (plugin / "agents" / "aggregator.md").write_text("---\nname: aggregator\n---\n")
    case = make_case(source)
    probe = tmp_path / "probe"
    probe.mkdir()
    pctx = _ctx(tmp_path, AggregatingRunner(FakeRunner(), None))
    repo = build_repo(pctx, case, probe)
    made = bench._cli_json(pctx, probe.resolve(), repo, "context", "--mode", "local", "--full")
    saved = {"panel": made["panel"], "chunks": made["chunks"], "root": "/gone",
             "reviewers": {"skeptic": [AGG_FOUND], "lang-python": [{**AGG_FOUND, "message": "same, worded otherwise"}]},
             "aggregator": {"findings": [], "dropped": []}}
    raws = tmp_path / "raws"
    raws.mkdir()
    (raws / "pr1.raw.json").write_text(json.dumps(saved))
    return {"case": case, "plugin": plugin, "raws": raws, "saved": saved}


def agg_ctx(tmp_path, output=None):
    fake = FakeRunner().on(*PROBE, stdout=OK).on_prefix("env", stdout=OK)
    runner = AggregatingRunner(fake, output if output is not None else {"findings": [{**AGG_FOUND, "reviewers": ["skeptic"]}], "dropped": []})
    return _ctx(tmp_path, runner), runner, fake


def claude_calls(fake):
    return [c.argv for c in fake.calls if any("RUN_DIR=" in a for a in c.argv)]


def test_aggregate_restores_the_saved_findings_and_runs_only_the_aggregator(tmp_path, agg):
    ctx, runner, fake = agg_ctx(tmp_path)
    out_raw = tmp_path / "new-raw"
    done = bench.aggregate_cases(ctx, [agg["case"]], agg["raws"], plugin=agg["plugin"], raw_dir=out_raw)
    [res] = done["cases"]
    assert "error" not in res and res["got"] == [AGG_FOUND] and done["cost_usd"] == 0.25
    assert res["restored"] == {"skeptic": 1, "lang-python": 1} | {m: 0 for m in res["restored"] if m not in ("skeptic", "lang-python")}
    # the aggregator saw exactly the saved reviewer findings
    assert runner.seen["skeptic"][0]["message"] == AGG_FOUND["message"] and len(runner.seen["lang-python"]) == 1
    [argv] = claude_calls(fake)
    cmd = _command(argv)
    assert cmd[cmd.index("--plugin-dir") + 1] == str(agg["plugin"].resolve())
    assert cmd[cmd.index("--allowedTools") + 1:] == list(bench.AGGREGATE_TOOLS)  # no Bash: the aggregator runs no command
    assert "--strict-mcp-config" in cmd and "code-check:aggregator" in cmd[cmd.index("-p") + 1]
    raw = json.loads((out_raw / "pr1.raw.json").read_text())
    assert raw["reviewers"] == agg["saved"]["reviewers"] and raw["aggregator"]["findings"][0]["line"] == 2
    # the result and raw file export as a replay run's do
    cases = [{**agg["case"], "bench": {"repo": "https://github.com/o/r", "pr_number": 1, "base": agg["case"]["base"]}}]
    exported = bench.export([res], cases, out_raw, tmp_path / "export")
    assert exported["findings"] == {"kept": 1, "raw": 2}


def test_a_saved_review_with_another_panel_is_refused_before_the_paid_run(tmp_path, agg):
    saved = {**agg["saved"], "panel": {**agg["saved"]["panel"], "members": ["skeptic"]}}
    (agg["raws"] / "pr1.raw.json").write_text(json.dumps(saved))
    ctx, _, fake = agg_ctx(tmp_path)
    [res] = bench.aggregate_cases(ctx, [agg["case"]], agg["raws"], plugin=agg["plugin"])["cases"]
    assert "different panel" in res["error"] and claude_calls(fake) == []


def test_findings_that_do_not_ingest_unchanged_are_refused_before_the_paid_run(tmp_path, agg):
    saved = {**agg["saved"], "reviewers": {"skeptic": [AGG_FOUND, {**AGG_FOUND, "file": "../outside.py"}]}}
    (agg["raws"] / "pr1.raw.json").write_text(json.dumps(saved))
    ctx, _, fake = agg_ctx(tmp_path)
    [res] = bench.aggregate_cases(ctx, [agg["case"]], agg["raws"], plugin=agg["plugin"])["cases"]
    assert "did not ingest unchanged" in res["error"] and claude_calls(fake) == []


def test_saved_findings_that_are_not_a_list_are_refused_before_the_paid_run(tmp_path, agg):
    saved = {**agg["saved"], "reviewers": {**agg["saved"]["reviewers"], "skeptic": {"findings": "lost"}}}
    (agg["raws"] / "pr1.raw.json").write_text(json.dumps(saved))
    ctx, _, fake = agg_ctx(tmp_path)
    [res] = bench.aggregate_cases(ctx, [agg["case"]], agg["raws"], plugin=agg["plugin"])["cases"]
    assert "skeptic are not a list" in res["error"] and claude_calls(fake) == []


def test_an_aggregator_output_of_null_is_an_error(tmp_path, agg):
    fake = FakeRunner().on(*PROBE, stdout=OK).on_prefix("env", stdout=OK)
    runner = AggregatingRunner(fake, None)  # writes no file itself; `run` below writes `null`
    orig = runner.run

    def run(args, *, input=None, cwd=None, timeout=None):
        cmd = _command(args)
        if cmd[:1] == ["claude"] and "RUN_DIR=" in cmd[cmd.index("-p") + 1]:
            run_dir = Path(re.search(r"RUN_DIR=([^`]+)`", cmd[cmd.index("-p") + 1]).group(1))
            (run_dir / "findings" / "aggregator.json").write_text("null")
        return orig(args, input=input, cwd=cwd, timeout=timeout)
    runner.run = run
    [res] = bench.aggregate_cases(_ctx(tmp_path, runner), [agg["case"]], agg["raws"], plugin=agg["plugin"])["cases"]
    assert res["error"] == "aggregator output is not a findings object or list" and "got" not in res


def test_raw_output_into_the_saved_reviews_folder_is_refused(tmp_path, agg):
    ctx, _, fake = agg_ctx(tmp_path)
    before = (agg["raws"] / "pr1.raw.json").read_text()
    with pytest.raises(CodeCheckError, match="must differ from --from-raw"):
        bench.aggregate_cases(ctx, [agg["case"]], agg["raws"], plugin=agg["plugin"], raw_dir=agg["raws"] / ".")
    assert (agg["raws"] / "pr1.raw.json").read_text() == before and claude_calls(fake) == []


def test_a_dry_run_restores_but_calls_no_model(tmp_path, agg):
    ctx, _, fake = agg_ctx(tmp_path)
    [res] = bench.aggregate_cases(ctx, [agg["case"]], agg["raws"], plugin=agg["plugin"], dry_run=True)["cases"]
    assert res["built"] is True and res["restored"]["skeptic"] == 1 and fake.calls == []


def test_a_missing_saved_review_or_aggregator_file_is_an_error_and_a_non_plugin_dir_is_refused(tmp_path, agg):
    ctx, _, _ = agg_ctx(tmp_path)
    other = {**agg["case"], "name": "pr2"}
    done = bench.aggregate_cases(ctx, [other, agg["case"]], agg["raws"], plugin=agg["plugin"])
    assert "no saved review" in done["cases"][0]["error"] and "error" not in done["cases"][1]
    with pytest.raises(CodeCheckError, match="not a code-check plugin"):
        bench.aggregate_cases(ctx, [agg["case"]], agg["raws"], plugin=tmp_path)
    class Silent(AggregatingRunner):
        def run(self, args, *, input=None, cwd=None, timeout=None):
            self.output = None  # the aggregator wrote nothing
            return super().run(args, input=input, cwd=cwd, timeout=timeout)
    silent = _ctx(tmp_path, Silent(FakeRunner().on(*PROBE, stdout=OK).on_prefix("env", stdout=OK), None))
    [res] = bench.aggregate_cases(silent, [agg["case"]], agg["raws"], plugin=agg["plugin"])["cases"]
    assert res["error"] == "the aggregator wrote no findings file" and res["claude"]["cost_usd"] == 0.25


def test_each_finding_goes_back_to_the_first_chunk_of_the_member_that_holds_its_file():
    chunks = [["a.py", "b.py"], ["c.py"], ["d.py"]]
    assert bench._chunk_of("c.py", chunks, [1, 2, 3]) == 2
    assert bench._chunk_of("a.py", chunks, [2, 3]) == 2  # a file outside the member's chunks goes to its first chunk
    assert bench._chunk_of("d.py", chunks, [1, 3]) == 3


@pytest.fixture
def two_files(tmp_path, git_env):
    """A change to two files, so a tiny chunk size splits it into two chunks."""
    src = tmp_path / "two"
    src.mkdir()
    git(src, "init", "-q", "-b", "main")
    (src / "a.py").write_text("A = 1\n")
    (src / "b.py").write_text("B = 1\n")
    git(src, "add", "-A")
    git(src, "commit", "-qm", "base")
    base = git(src, "rev-parse", "HEAD").strip()
    git(src, "checkout", "-qb", "feature")
    (src / "a.py").write_text("A = 2\n")
    (src / "b.py").write_text("B = 2\n")
    git(src, "commit", "-qam", "change")
    head = git(src, "rev-parse", "HEAD").strip()
    diff = git(src, "diff", "--no-color", "--no-ext-diff", f"{base}...{head}")
    return {"name": "pr1", "repo": "o/r", "clone": str(src), "head": head, "base": base, "diff": diff, "comments": []}


def test_a_chunked_review_is_restored_chunk_by_chunk_and_every_finding_reaches_the_aggregator(tmp_path, two_files, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODE_CHECK_REVIEW__MAX_CHUNK_CHARS", "1")  # the CLI runs as a subprocess and reads it
    plugin = tmp_path / "plugin"
    (plugin / "agents").mkdir(parents=True)
    (plugin / "agents" / "aggregator.md").write_text("---\nname: aggregator\n---\n")
    probe = tmp_path / "probe"
    probe.mkdir()
    pctx = _ctx(tmp_path, AggregatingRunner(FakeRunner(), None))
    made = bench._cli_json(pctx, probe.resolve(), build_repo(pctx, two_files, probe), "context", "--mode", "local", "--full")
    assert len(made["chunks"]) == 2
    on = {"severity": "warning", "category": "bug", "message": "changed"}
    reviewers = {"skeptic": [{**on, "file": "a.py", "line": 1}, {**on, "file": "b.py", "line": 1}],
                 "lang-python": [{**on, "file": "b.py", "line": 1}]}
    raws = tmp_path / "raws"
    raws.mkdir()
    (raws / "pr1.raw.json").write_text(json.dumps({"panel": made["panel"], "chunks": made["chunks"], "reviewers": reviewers}))
    ctx, runner, fake = agg_ctx(tmp_path)
    [res] = bench.aggregate_cases(ctx, [two_files], raws, plugin=plugin)["cases"]
    assert "error" not in res and res["restored"]["skeptic"] == 2 and res["restored"]["lang-python"] == 1
    assert sorted(f["file"] for f in runner.seen["skeptic"]) == ["a.py", "b.py"] and len(claude_calls(fake)) == 1
    # a saved item that is not an object is refused before the paid run, not a crash
    (raws / "pr1.raw.json").write_text(json.dumps({"panel": made["panel"], "chunks": made["chunks"],
                                                   "reviewers": {**reviewers, "skeptic": [*reviewers["skeptic"], "junk"]}}))
    ctx, _, fake = agg_ctx(tmp_path)
    [res] = bench.aggregate_cases(ctx, [two_files], raws, plugin=plugin)["cases"]
    assert "did not ingest unchanged" in res["error"] and claude_calls(fake) == []


def test_the_cli_never_imports_from_the_replayed_checkout(tmp_path):
    cli = bench._cli(tmp_path)
    assert cli[cli.index(sys.executable):] == [sys.executable, "-P", "-m", "codecheck"]
