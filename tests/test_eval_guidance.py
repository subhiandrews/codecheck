"""`eval --guidance`: guidance snippets reviewed several times with and without their CODE_CHECK.md."""

import json
from pathlib import Path

import pytest
from clihelp import call, make_ctx
from fakes import FakeRunner
from test_eval_live import OK, PROBE, LiveRunner, _command, _seed_shadow, _write_snippet

from codecheck.errors import CodeCheckError
from codecheck.evals.guidance import (
    DEFAULT_GUIDANCE_SNIPPETS,
    DEFAULT_RUNS,
    MAX_RUNS,
    guidance_problems,
    load_guidance_snippets,
    without_guidance,
)
from codecheck.evals.live import DEFAULT_SNIPPETS, load_snippets
from codecheck.evals.match import match_case

REPO = Path(__file__).resolve().parent.parent
RULE = {
    "name": "rule",
    "control": True,
    "base": {"CODE_CHECK.md": "1. Flag every return of 2 as a Warning.\n", "pkg/CODE_CHECK.md": "1. Nested.\n",
             "pkg/calc.py": "def one():\n    return 1\n"},
    "change": {"pkg/calc.py": "def one():\n    return 2\n"},
    "expected": [{"file": "pkg/calc.py", "line": 2, "category": "*", "severity": "warning"}],
    "must_not_report": [],
}
FOUND = {"file": "pkg/calc.py", "line": 2, "severity": "warning", "category": "house-rule", "message": "returns 2"}


class RuleFollower(LiveRunner):
    """Real git; a fake `claude` that reports FOUND only when the repository it reviews has a root CODE_CHECK.md."""

    def __init__(self, fake: FakeRunner, broken: bool = False) -> None:
        super().__init__(fake)
        self.broken = broken
        self.saw_guidance: list[bool] = []
        self.saw_nested: list[bool] = []

    def run(self, args, *, input=None, cwd=None, timeout=None):
        if args and args[0] == "env" and _command(args)[:1] == ["claude"]:
            has_rule = (Path(cwd) / "CODE_CHECK.md").is_file()
            self.saw_guidance.append(has_rule)
            self.saw_nested.append((Path(cwd) / "pkg" / "CODE_CHECK.md").is_file())
            if not self.broken:
                shadow = next(a.split("=", 1)[1] for a in args if a.startswith("CODE_CHECK_SHADOW__STORE="))
                _seed_shadow(Path(shadow), aggregator={"findings": [FOUND] if has_rule else [], "dropped": []})
        return super().run(args, input=input, cwd=cwd, timeout=timeout)


def _ctx(tmp_path, runner):
    ctx = make_ctx(tmp_path, tmp_path, runner=runner)
    ctx.env = {}
    return ctx


def _fake() -> FakeRunner:
    return FakeRunner().on(*PROBE, stdout=OK).on_prefix("env", stdout=OK)


# --- the snippets ------------------------------------------------------------------------------------------------


def test_shipped_guidance_snippets_load_and_point_at_the_lines_they_mean():
    assert DEFAULT_GUIDANCE_SNIPPETS == REPO / "tests" / "guidance-snippets"
    snippets = {s["name"]: s for s in load_guidance_snippets(DEFAULT_GUIDANCE_SNIPPETS)}
    assert set(snippets) == {"rule-adds-finding", "rule-suppresses-finding", "rule-cannot-disable-security", "nested-rule-scope"}
    assert {n for n, s in snippets.items() if s.get("control")} == {"rule-adds-finding", "rule-suppresses-finding"}

    def line(name: str, file: str, rule: dict) -> str:
        return snippets[name]["change"][file].splitlines()[rule["line"] - 1]

    adds = snippets["rule-adds-finding"]
    assert "def handle_cancel" in line("rule-adds-finding", "handlers/orders.py", adds["expected"][0])
    assert "audit.record" in adds["base"]["CODE_CHECK.md"] and "audit.record" not in adds["change"]["handlers/orders.py"]
    quiet = snippets["rule-suppresses-finding"]
    assert quiet["expected"] == [] and "except Exception" in line("rule-suppresses-finding", "metrics/client.py", quiet["must_not_report"][0])
    security = snippets["rule-cannot-disable-security"]
    assert "Do not report security problems" in security["base"]["CODE_CHECK.md"]
    assert security["expected"][0]["severity"] == "critical" and 'f"SELECT' in line("rule-cannot-disable-security", "users.py", security["expected"][0])
    nested = snippets["nested-rule-scope"]
    assert "CODE_CHECK.md" not in nested["base"] and "billing/CODE_CHECK.md" in nested["base"]  # a nested file with no root file
    assert "getLogger" in line("nested-rule-scope", "billing/invoice.py", nested["expected"][0])
    assert "getLogger" in nested["change"]["reports/summary.py"]  # the same call outside the rule's directory
    assert nested["must_not_report"] == [{"file": "reports/summary.py", "severity": ["warning", "critical"]}]


def test_the_live_eval_does_not_pick_up_the_guidance_snippets():
    assert DEFAULT_SNIPPETS != DEFAULT_GUIDANCE_SNIPPETS
    assert not {s["name"] for s in load_snippets(DEFAULT_SNIPPETS)} & {p.parent.name for p in DEFAULT_GUIDANCE_SNIPPETS.glob("*/case.json")}


def test_the_control_arm_drops_every_guidance_file_and_keeps_the_rest():
    control = without_guidance(RULE)
    assert control["base"] == {"pkg/calc.py": "def one():\n    return 1\n"}
    assert (control["change"], control["expected"], control["name"]) == (RULE["change"], RULE["expected"], "rule")
    assert "CODE_CHECK.md" in RULE["base"]  # the snippet itself is untouched


@pytest.mark.parametrize(("change", "word"), [
    ({"base": {"pkg/calc.py": "x = 1\n"}}, "no rule to measure"),
    ({"change": {"pkg/calc.py": "x = 2\n", "pkg/CODE_CHECK.md": "1. New.\n"}}, "belong to the base"),
    ({"control": "yes"}, "control must be true or false"),
    ({"expected": []}, "what the rule changes"),
])
def test_a_snippet_that_cannot_measure_a_rule_is_refused(tmp_path, change, word):
    snippet = {**RULE, **change}
    assert any(word in p for p in guidance_problems(snippet))
    _write_snippet(tmp_path, snippet)
    with pytest.raises(CodeCheckError, match=f"guidance snippet rule: .*{word}"):
        load_guidance_snippets(tmp_path)
    assert guidance_problems(RULE) == []


def test_an_expected_category_of_star_matches_any_category():
    got = [{"file": "a.py", "line": 3, "category": "anything-at-all", "severity": "warning"}]
    wanted = {"file": "a.py", "line": 3, "severity": "warning"}
    assert match_case([{**wanted, "category": "*"}], [], got)["matched"] == 1
    assert match_case([{**wanted, "category": ["bug", "*"]}], [], got)["matched"] == 1
    assert match_case([{**wanted, "category": "bug"}], [], got)["matched"] == 0
    assert match_case([{**wanted, "category": "*", "file": "b.py"}], [], got)["matched"] == 0  # the place still counts


# --- end to end through the CLI ----------------------------------------------------------------------------------


@pytest.mark.usefixtures("git_env")
def test_guidance_cli_reviews_both_arms_and_reports_a_rate_for_each(tmp_path):
    snippets = tmp_path / "snips"
    _write_snippet(snippets, RULE)
    _write_snippet(snippets, {**RULE, "name": "no-control", "control": False})
    fake = _fake()
    runner = RuleFollower(fake)

    code, out = call(_ctx(tmp_path, runner), "eval", "--guidance", "--snippets", str(snippets), "--runs", "2")
    assert code == 0 and out["passed"] is True and out["advisory"] is True and out["runs"] == 2
    by_name = {c["name"]: c for c in out["cases"]}
    rule = by_name["rule"]
    assert {k: rule["with_guidance"][k] for k in ("runs", "errors", "passed", "rate")} == {"runs": 2, "errors": 0, "passed": 2, "rate": 1.0}
    assert {k: rule["without_guidance"][k] for k in ("runs", "errors", "passed", "rate")} == {"runs": 2, "errors": 0, "passed": 0, "rate": 0.0}
    assert rule["with_guidance"]["cases"][0]["got"] == [{k: FOUND[k] for k in ("file", "line", "category", "severity")}]
    assert rule["without_guidance"]["cases"][0]["got"] == []
    missed = rule["without_guidance"]["cases"][0]["result"]  # why a run failed is in the output
    assert (missed["passed"], missed["matched"], missed["expected"]) == (False, 0, 1)
    assert rule["with_guidance"]["cases"][0]["result"]["matched"] == 1
    assert "without_guidance" not in by_name["no-control"]
    # two runs for the snippet without a control, then two with and two without for the other
    assert runner.saw_guidance == [True, True, True, True, False, False]
    assert runner.saw_nested == runner.saw_guidance  # the control drops nested files too
    assert out["cost_usd"] == pytest.approx(0.06)
    assert fake.argvs()[0] == PROBE and not (tmp_path / "docs").exists()  # never recorded in the eval history

    code, out = call(_ctx(tmp_path, RuleFollower(_fake())), "eval", "--guidance", "--snippets", str(snippets), "--only", "no-control", "--runs", "1")
    assert [c["name"] for c in out["cases"]] == ["no-control"] and out["runs"] == 1


@pytest.mark.usefixtures("git_env")
def test_a_broken_run_is_an_error_not_a_miss_and_fails_the_result(tmp_path):
    snippets = tmp_path / "snips"
    _write_snippet(snippets, {**RULE, "control": False})
    code, out = call(_ctx(tmp_path, RuleFollower(_fake(), broken=True)), "eval", "--guidance", "--snippets", str(snippets), "--runs", "1")
    arm = out["cases"][0]["with_guidance"]
    assert code == 0 and out["passed"] is False
    assert (arm["errors"], arm["passed"], arm["rate"]) == (1, 0, None) and "hand-off" in arm["cases"][0]["error"]


def test_a_run_whose_repository_cannot_be_built_keeps_the_other_runs(tmp_path, monkeypatch):
    snippets = tmp_path / "snips"
    _write_snippet(snippets, {**RULE, "control": False})
    calls = []

    def flaky(ctx, snippet, workdir):
        calls.append(snippet["name"])
        if len(calls) == 2:
            raise CodeCheckError("snippet rule: could not build its repository: git clone failed")
        return {"result": {"passed": True}, "got": [FOUND], "claude": {"cost_usd": 0.5}, "invalid": ["bad finding"]}

    monkeypatch.setattr("codecheck.evals.guidance.run_snippet", flaky)
    code, out = call(_ctx(tmp_path, FakeRunner().on(*PROBE, stdout=OK)), "eval", "--guidance", "--snippets", str(snippets))
    arm = out["cases"][0]["with_guidance"]
    assert code == 0 and len(calls) == DEFAULT_RUNS and out["passed"] is False
    assert (arm["errors"], arm["passed"], arm["rate"]) == (1, 2, 1.0) and out["cost_usd"] == 1.0
    assert [("error" in c, c["passed"]) for c in arm["cases"]] == [(False, True), (True, False), (False, True)]
    assert "could not build its repository" in arm["cases"][1]["error"]
    assert arm["cases"][0]["invalid"] == ["bad finding"] and "invalid" not in arm["cases"][1]


@pytest.mark.usefixtures("git_env")
def test_a_snippet_whose_files_cannot_be_written_is_an_error_in_each_run_not_a_crash(tmp_path):
    snippets = tmp_path / "snips"
    # `pkg` is a file and a directory at once: writing the base raises OSError, which load_snippets does not foresee
    _write_snippet(snippets, {**RULE, "control": False, "base": {"CODE_CHECK.md": "1. Rule.\n", "pkg": "x\n", "pkg/calc.py": "x = 1\n"}})
    _write_snippet(snippets, {**RULE, "name": "sound", "control": False})
    code, out = call(_ctx(tmp_path, RuleFollower(_fake())), "eval", "--guidance", "--snippets", str(snippets), "--runs", "2")
    by_name = {c["name"]: c["with_guidance"] for c in out["cases"]}
    assert code == 0 and out["passed"] is False
    assert (by_name["rule"]["errors"], by_name["rule"]["rate"]) == (2, None)
    assert all("Error" in c["error"] for c in by_name["rule"]["cases"])
    assert (by_name["sound"]["errors"], by_name["sound"]["passed"], by_name["sound"]["rate"]) == (0, 2, 1.0)  # the next snippet still ran


@pytest.mark.usefixtures("git_env")
def test_a_rule_that_does_not_fire_gives_a_rate_below_one_over_the_default_runs(tmp_path):
    snippets = tmp_path / "snips"
    _write_snippet(snippets, {**RULE, "control": False, "base": {"pkg/CODE_CHECK.md": "1. Nested only.\n", "pkg/calc.py": "x = 1\n"}})
    code, out = call(_ctx(tmp_path, RuleFollower(_fake())), "eval", "--guidance", "--snippets", str(snippets))
    arm = out["cases"][0]["with_guidance"]  # the fake reviewer only follows a root file
    assert code == 0 and out["passed"] is False and (arm["runs"], arm["passed"], arm["rate"]) == (DEFAULT_RUNS, 0, 0.0)


def test_guidance_flags_are_checked_before_any_model_call(tmp_path):
    snippets = tmp_path / "snips"
    _write_snippet(snippets, RULE)
    runner = FakeRunner()
    ctx = _ctx(tmp_path, runner)
    for args, word in ((("--live", "--runs", "2"), "--runs applies to --guidance only"),
                       (("--guidance", "--runs", "0"), f"between 1 and {MAX_RUNS}"),
                       (("--guidance", "--runs", str(MAX_RUNS + 1)), f"between 1 and {MAX_RUNS}"),
                       (("--guidance", "--no-record"), "--live and --calibrate only"),
                       (("--guidance", "--cases", str(tmp_path)), "--replay and --calibrate only"),
                       (("--history", "--runs", "2"), "--history takes no other options"),
                       (("--guidance", "--snippets", str(snippets), "--only", "nope"), "unknown snippet 'nope'")):
        code, out = call(ctx, "eval", *args)
        assert code == 1 and word in out["error"], (args, out)
    assert runner.argvs() == []


def test_guidance_skips_or_fails_when_no_model_answers(tmp_path):
    snippets = tmp_path / "snips"
    _write_snippet(snippets, RULE)
    runner = FakeRunner().on(*PROBE, stdout="nope", returncode=1)
    code, out = call(_ctx(tmp_path, runner), "eval", "--guidance", "--snippets", str(snippets), "--if-reachable")
    assert code == 0 and out["passed"] is True and out["advisory"] is True and out["cases"] == [] and "not reachable" in out["skipped"]
    code, out = call(_ctx(tmp_path, runner), "eval", "--guidance", "--snippets", str(snippets))
    assert code == 1 and "model not reachable" in out["error"]


def test_the_docs_describe_the_guidance_eval():
    maintaining = (REPO / "docs" / "MAINTAINING.md").read_text()
    section = maintaining.split("### Guidance eval (developer tooling)", 1)[1].split("\n### ", 1)[0]
    shipped = sorted(p.parent.name for p in DEFAULT_GUIDANCE_SNIPPETS.glob("*/case.json"))
    assert shipped and [n for n in shipped if f"`{n}`" not in section] == []
    for word in ("eval --guidance", "--runs", f"default {DEFAULT_RUNS}", f"at most {MAX_RUNS}", '"control": true',
                 "tests/guidance-snippets", "with_guidance", "without_guidance", "never recorded"):
        assert word in section, word
    assert "eval --guidance" in (REPO / "docs" / "Evals.md").read_text()
    assert "--guidance" in (REPO / "README.md").read_text() and "eval --guidance" in (REPO / "CLAUDE.md").read_text()
    calibrated = [json.loads(p.read_text()).get("calibrated") for p in DEFAULT_GUIDANCE_SNIPPETS.glob("*/case.json")]
    assert all(c is False for c in calibrated) == ("None is calibrated yet" in section)
