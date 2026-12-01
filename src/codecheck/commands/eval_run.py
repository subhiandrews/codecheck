"""Evaluate the review pipeline. `--replay` replays the golden cases offline; `--live` reviews the snippets with the
real model (local only, costs tokens); `--calibrate` measures the LLM judge against the golden set's human labels
(local only, costs tokens); `--guidance` reviews the guidance snippets several times with and without their
`CODE_CHECK.md` (local only, costs tokens). The result's `passed` is the verdict, except for `--guidance`, where it is
advisory and the rates are what to read. Full `--live` and `--calibrate` runs are also
appended to `docs/eval-history.jsonl` and `--history` rebuilds the report from it (see `evals/history.py`)."""

import sys
import tempfile
from pathlib import Path

from codecheck.errors import CodeCheckError
from codecheck.evals import history
from codecheck.evals.golden import DEFAULT_CASES, run_replay
from codecheck.evals.guidance import (
    DEFAULT_GUIDANCE_SNIPPETS,
    DEFAULT_RUNS,
    MAX_RUNS,
    load_guidance_snippets,
    run_guidance,
)
from codecheck.evals.judge import run_calibration
from codecheck.evals.live import (
    DEFAULT_SNIPPETS,
    load_snippets,
    run_snippet,
    unreachable_reason,
)

NAME = "eval"
HELP = "Evaluate the review pipeline against the golden cases or live snippets (developer tooling)"


def add_arguments(p) -> None:
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replay", action="store_true",
                      help="replay stored reviewer outputs through the deterministic pipeline (no network, no model)")
    mode.add_argument("--live", action="store_true",
                      help="review each snippet with the real panel through `claude -p` (local only; costs tokens)")
    mode.add_argument("--calibrate", action="store_true",
                      help="ask the judge model about every human-labelled golden finding and report its agreement "
                           "with the humans (local only; costs tokens)")
    mode.add_argument("--guidance", action="store_true",
                      help="review each guidance snippet several times with its CODE_CHECK.md, and without it when the "
                           "snippet has a control, and report how often the rule had its effect (local only; costs "
                           "tokens; advisory, never recorded)")
    mode.add_argument("--history", action="store_true",
                      help="rebuild docs/eval-history.md (the score trend) from docs/eval-history.jsonl; no model, no network")
    p.add_argument("--no-record", action="store_true",
                   help="--live, --calibrate: do not append this run to docs/eval-history.jsonl")
    p.add_argument("--cases", type=Path, default=None,
                   help="--replay, --calibrate: directory of golden case files (default: the plugin repository's tests/golden)")
    p.add_argument("--snippets", type=Path, default=None,
                   help="--live, --guidance: directory of snippet folders (default: the plugin repository's tests/snippets, "
                        "or tests/guidance-snippets for --guidance)")
    p.add_argument("--only", default=None, metavar="NAME",
                   help="--live, --guidance: run just this snippet; --calibrate: just this golden case id")
    p.add_argument("--runs", type=int, default=None, metavar="N",
                   help=f"--guidance: reviews per snippet and arm (default {DEFAULT_RUNS}, at most {MAX_RUNS})")
    p.add_argument("--if-reachable", action="store_true",
                   help="--live, --guidance: when no model is reachable, report a skip instead of failing")


def _dir(ctx, given: Path | None, default: Path, what: str) -> Path:
    if given is None:
        return default  # missing in an installed package: then there is nothing to run, which passes
    path = given if given.is_absolute() else ctx.cwd / given
    if not path.is_dir():
        raise CodeCheckError(f"no such {what} directory: {given}")
    return path


def _record(ctx, mode: str, result: dict, only: str | None) -> None:
    """Recording the score must never fail or alter the eval: swallow and warn."""
    try:
        path = history.record(ctx, mode, result, only)
    except Exception as e:  # noqa: BLE001 - recording is best effort by design
        print(f"warning: eval history not recorded: {type(e).__name__}: {e}", file=sys.stderr)
        return
    if path is not None:
        print(f"eval history: appended to {path} and rebuilt {path.with_name(history.REPORT)}; commit both", file=sys.stderr)


def run(args, ctx) -> dict:
    if args.history:
        if (args.cases, args.snippets, args.only, args.runs) != (None, None, None, None) or args.if_reachable or args.no_record:
            raise CodeCheckError("--history takes no other options")
        return history.regenerate()
    if args.no_record and (args.replay or args.guidance):
        raise CodeCheckError("--no-record applies to --live and --calibrate only")
    if args.runs is not None and not args.guidance:
        raise CodeCheckError("--runs applies to --guidance only")
    if args.replay:
        if args.snippets is not None or args.only is not None or args.if_reachable:
            raise CodeCheckError("--snippets and --if-reachable apply to --live and --guidance only; --only applies to --live, --guidance and --calibrate")
        # Exit status stays 0 when a case fails: callers (CI, the commit gate) read `passed`.
        return run_replay(_dir(ctx, args.cases, DEFAULT_CASES, "cases"))
    if args.calibrate:
        if args.snippets is not None or args.if_reachable:
            raise CodeCheckError("--snippets and --if-reachable apply to --live and --guidance only")
        directory = _dir(ctx, args.cases, DEFAULT_CASES, "cases")
        reason = unreachable_reason(ctx)
        if reason is not None:
            raise CodeCheckError(f"model not reachable: {reason}")
        # Exit status stays 0 when the bar is missed: read `passed`.
        result = run_calibration(ctx, directory, args.only)
        if not args.no_record and args.cases is None:  # a custom case set is not comparable with the history
            _record(ctx, "calibrate", result, args.only)
        return result
    if args.cases is not None:
        raise CodeCheckError("--cases applies to --replay and --calibrate only")
    if args.guidance:
        runs = DEFAULT_RUNS if args.runs is None else args.runs
        if not 1 <= runs <= MAX_RUNS:
            raise CodeCheckError(f"--runs must be between 1 and {MAX_RUNS}")
        snippets = _select(load_guidance_snippets(_dir(ctx, args.snippets, DEFAULT_GUIDANCE_SNIPPETS, "snippets")), args.only)
        skipped = _nothing_to_run(ctx, snippets, args.if_reachable)
        # Never recorded: the history charts `--live` and `--calibrate`, and a rate over a few runs is not a score.
        return {**skipped, "advisory": True} if skipped is not None else run_guidance(ctx, snippets, runs)
    result = run_live(ctx, _dir(ctx, args.snippets, DEFAULT_SNIPPETS, "snippets"), args.only, args.if_reachable)
    if not args.no_record and args.snippets is None:
        _record(ctx, "live", result, args.only)
    return result


def _select(snippets: list[dict], only: str | None) -> list[dict]:
    if only is None:
        return snippets
    names = [s["name"] for s in snippets]
    if only not in names:
        raise CodeCheckError(f"unknown snippet {only!r}; known: {', '.join(names) or 'none'}")
    return [s for s in snippets if s["name"] == only]


def _nothing_to_run(ctx, snippets: list[dict], if_reachable: bool) -> dict | None:
    """The result when no review will run (no snippets, or no model and `--if-reachable`), else None."""
    if not snippets:
        return {"passed": True, "cases": []}
    reason = unreachable_reason(ctx)
    if reason is None:
        return None
    if if_reachable:
        return {"passed": True, "skipped": f"model not reachable: {reason}", "cases": []}
    raise CodeCheckError(f"model not reachable: {reason}")


def run_live(ctx, directory: Path, only: str | None, if_reachable: bool) -> dict:
    snippets = _select(load_snippets(directory), only)
    skipped = _nothing_to_run(ctx, snippets, if_reachable)
    if skipped is not None:
        return skipped
    # One review per snippet, one after another, never retried: each costs real tokens.
    cases = []
    for snippet in snippets:
        with tempfile.TemporaryDirectory(prefix="code-check-eval-", ignore_cleanup_errors=True) as workdir:
            cases.append(run_snippet(ctx, snippet, Path(workdir)))
    # Exit status stays 0 when a case fails, as with --replay: read `passed`.
    return {"passed": all(c["result"]["passed"] for c in cases), "cases": cases}
