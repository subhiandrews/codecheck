"""Guidance eval: does a `CODE_CHECK.md` rule change what a review reports, and how often?

A guidance snippet is a live-eval snippet whose `base` holds a `CODE_CHECK.md` (root or nested). Each one is reviewed
`runs` times as written. A snippet with `"control": true` is also reviewed `runs` times with every `CODE_CHECK.md`
removed and matched against the same `expected` and `must_not_report`: the two rates side by side show what the rule
changed, so a rule is not credited with a finding the panel reports anyway, nor with silence it keeps anyway.

Local developer tooling like `eval --live`: it costs real tokens, is never recorded in the eval history and gates
nothing. A review varies from run to run, so the result is a rate, not a verdict.
"""

import tempfile
from pathlib import Path, PurePosixPath

from codecheck.core.guidance import GUIDANCE_FILE
from codecheck.errors import CodeCheckError
from codecheck.evals.live import load_snippets, run_snippet

# The plugin repository's own guidance snippets; an installed package has no `tests/`. Kept apart from
# `tests/snippets` so `eval --live` and the gates that run it stay the size they are.
DEFAULT_GUIDANCE_SNIPPETS = Path(__file__).resolve().parents[3] / "tests" / "guidance-snippets"
DEFAULT_RUNS = 3
MAX_RUNS = 10  # each run is one full review


def _is_guidance(rel: str) -> bool:
    return PurePosixPath(rel).name == GUIDANCE_FILE


def without_guidance(snippet: dict) -> dict:
    """The control arm: the same change and expectations with every `CODE_CHECK.md` removed."""
    return {**snippet, "base": {rel: text for rel, text in snippet["base"].items() if not _is_guidance(rel)}}


def guidance_problems(snippet: dict) -> list[str]:
    """What stops a valid live snippet from being a guidance snippet."""
    out = []
    if not any(_is_guidance(rel) for rel in snippet["base"]):
        out.append(f"base must hold a {GUIDANCE_FILE}: without one there is no rule to measure")
    if any(_is_guidance(rel) for rel in snippet["change"]):
        out.append(f"change must not hold a {GUIDANCE_FILE}: the rules belong to the base, not to the change under review")
    if not isinstance(snippet.get("control", False), bool):
        out.append("control must be true or false")
    if not (snippet["expected"] or snippet["must_not_report"]):
        out.append("expected or must_not_report must name what the rule changes")
    return out


def load_guidance_snippets(directory: Path) -> list[dict]:
    snippets = load_snippets(directory)
    for snippet in snippets:
        problems = guidance_problems(snippet)
        if problems:
            raise CodeCheckError(f"guidance snippet {snippet['name']}: " + "; ".join(problems))
    return snippets


def _arm(ctx, snippet: dict, runs: int) -> dict:
    """`runs` reviews of one snippet. `rate` is over the runs that completed; a broken run is an error, not a miss.

    Each completed case keeps the match `result` (what was missed, forbidden or rated differently) and any `invalid`
    aggregator findings, so a failed run can be read from the output; a run that raised has only its `error`."""
    cases = []
    for _ in range(runs):
        try:
            with tempfile.TemporaryDirectory(prefix="code-check-guidance-", ignore_cleanup_errors=True) as workdir:
                out = run_snippet(ctx, snippet, Path(workdir))
        except (CodeCheckError, OSError) as e:
            # Usually the throwaway repository could not be built (git failed, or a snippet path could not be written).
            # Keep the other runs' reviews; this run's own cost, if it got as far as a review, is not known here.
            cases.append({"passed": False, "got": [], "cost_usd": None, "error": f"{type(e).__name__}: {e}"})
            continue
        case = {"passed": out["result"]["passed"], "got": out["got"], "result": out["result"], "cost_usd": out["claude"]["cost_usd"]}
        for key in ("invalid", "error"):
            if key in out:
                case[key] = out[key]
        cases.append(case)
    done = [c for c in cases if "error" not in c]
    passed = sum(1 for c in done if c["passed"])
    return {"runs": runs, "errors": runs - len(done), "passed": passed,
            "rate": round(passed / len(done), 3) if done else None, "cases": cases}


def _cost(arms: list[dict]) -> float:
    return round(sum(c["cost_usd"] or 0.0 for arm in arms for c in arm["cases"]), 4)


def run_guidance(ctx, snippets: list[dict], runs: int) -> dict:
    """Every snippet `runs` times with its guidance, and `runs` times without when it has a control.

    `passed` says every completed run with guidance met its snippet and no run broke. It is advisory: nothing gates
    on it. Read each case's `with_guidance.rate` against `without_guidance.rate`."""
    cases = []
    for snippet in snippets:
        arm = _arm(ctx, snippet, runs)
        case = {"name": snippet["name"], "with_guidance": arm}
        if snippet.get("control"):
            case["without_guidance"] = _arm(ctx, without_guidance(snippet), runs)
        cases.append(case)
    arms = [c[k] for c in cases for k in ("with_guidance", "without_guidance") if k in c]
    return {"passed": all(c["with_guidance"]["rate"] == 1.0 and not c["with_guidance"]["errors"] for c in cases),
            "advisory": True, "runs": runs, "cost_usd": _cost(arms), "cases": cases}
