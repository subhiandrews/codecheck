import json
import subprocess

import pytest
from fakes import FakeRunner
from test_eval_live import LiveRunner, _ctx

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
