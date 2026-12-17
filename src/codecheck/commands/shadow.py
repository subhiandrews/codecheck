import json
import math
import sys
from pathlib import Path

from codecheck.errors import CodeCheckError
from codecheck.evals.golden import DEFAULT_CASES
from codecheck.runids import check_run_id
from codecheck.shadow.collect import collect_outcomes
from codecheck.shadow.export import export_golden
from codecheck.shadow.promote import draft_case, finalize_case
from codecheck.shadow.pull import export_public, import_dir, pull_github
from codecheck.shadow.report import build_report, render_html
from codecheck.shadow.scrub import scrub
from codecheck.shadow.store import write_private
from codecheck.shadow.synthesize import (
    build_brief,
    check_synthetic,
    load_json_object,
)

NAME = "shadow"
HELP = "Telemetry data: collect human feedback, pull CI artifacts, report, export a golden set, record verdicts"
VERDICTS = {"valid", "partial", "incorrect", "unclear", "preference", "out_of_scope"}
_VERDICT_FIELDS = ("thread_id", "verdict", "reasoning", "action", "commit")


def add_arguments(p) -> None:
    sub = p.add_subparsers(dest="shadow_cmd", required=True)
    c = sub.add_parser("collect", help="match threads to posted findings and record human feedback")
    g = c.add_mutually_exclusive_group(required=True)
    g.add_argument("--pr")
    g.add_argument("--all", action="store_true")
    e = sub.add_parser("export-golden", help="write the auto-labelled golden set as JSONL")
    e.add_argument("--out", required=True)
    v = sub.add_parser("record-verdict", help="record address-comments verdicts (JSON list on stdin)")
    v.add_argument("--run", required=True)
    pl = sub.add_parser("pull", help="import telemetry that CI runs uploaded as artifacts")
    src = pl.add_mutually_exclusive_group(required=True)
    src.add_argument("--repo", help="OWNER/NAME on GitHub: download its code-check-telemetry artifacts with gh")
    src.add_argument("--dir", help="import an unzipped artifact folder (any host, e.g. a GitLab job artifact)")
    pl.add_argument("--since", type=float, default=None, help="with --repo, only artifacts from the last DAYS days")
    pl.add_argument("--include-forks", action="store_true", help="with --repo, also import artifacts of fork PRs (untrusted)")
    ep = sub.add_parser("export-public", help="write the records a public CI artifact may carry: ids, labels, counts")
    ep.add_argument("--out", required=True)
    rp = sub.add_parser("report", help="summarise coverage, finding outcomes, cost and tool failures")
    rp.add_argument("--repo", default=None, help="only this OWNER/NAME")
    rp.add_argument("--since", type=float, default=None, help="only runs from the last DAYS days")
    rp.add_argument("--html", default=None, help="also write a static HTML report to this path")
    # Developer tooling for hand-off runs, hidden from help like `handoff` (a `help=` would print "==SUPPRESS==").
    pr = sub.add_parser("promote")
    mode = pr.add_mutually_exclusive_group(required=True)
    mode.add_argument("--brief", help="write a synthetic-case brief (what is general, nothing identifying) from this case or draft")
    mode.add_argument("--check-synthetic", help="check a hand-written snippet directory against its source case")
    mode.add_argument("--run", help="draft a golden case from this hand-off run")
    mode.add_argument("--finalize", help="check a confirmed draft and write it into the golden set")
    pr.add_argument("--out", help="where to write the draft (with --run) or the brief (with --brief)")
    pr.add_argument("--allow-private", action="store_true", help="promote a case from a private or unknown repository")
    pr.add_argument("--allow-license", action="store_true", help="promote a case whose repository license is not on the allowed list")
    pr.add_argument("--source", help="with --check-synthetic, the private case the snippet was written from")
    pr.add_argument("--against", help="with --check-synthetic, the brief the snippet was written from")
    pr.add_argument("--allow", action="append", default=[], help="with --check-synthetic, accept this shared term as generic")
    pr.add_argument("--force", action="store_true", help="with --finalize, overwrite an existing case with different content")
    pr.add_argument("--dest", default=None, help="golden case directory (default: the plugin repository's tests/golden)")
    sub.metavar = "{collect,export-golden,record-verdict,pull,report,export-public}"


def _prs_in_store(shadow) -> list[str]:
    seen = []
    for rid in shadow.run_ids():
        for rec in shadow.read(rid):
            if rec.get("type") == "run" and rec.get("pr") and rec["pr"] not in seen:
                seen.append(rec["pr"])
    return seen


def _record_verdicts(args, ctx) -> dict:
    try:
        items = json.loads(sys.stdin.read())
    except json.JSONDecodeError as e:
        raise CodeCheckError(f"stdin is not valid JSON: {e}") from e
    if not isinstance(items, list):
        raise CodeCheckError("stdin must be a JSON list of verdict objects")
    for item in items:
        if not isinstance(item, dict) or item.get("verdict") not in VERDICTS:
            raise CodeCheckError(f"each item needs a verdict in {sorted(VERDICTS)}")
        if not isinstance(item.get("thread_id"), str):
            raise CodeCheckError("each item needs a string thread_id")
    if not ctx.shadow.read(args.run):  # also validates the run id
        raise CodeCheckError(f"unknown run {args.run}: nothing recorded for it")
    for item in items:
        ctx.shadow.append(args.run, {"type": "verdict", **{k: item[k] for k in _VERDICT_FIELDS if k in item}})
    return {"recorded": len(items)}


def _check_since(days: float | None) -> None:
    if days is not None and not (math.isfinite(days) and days > 0):
        raise CodeCheckError("--since must be a positive number of days")


def _path(ctx, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else ctx.cwd / path


def _recorded_license(ctx, draft: Path, *, allow_license: bool) -> str | None:
    """The license the run recorded for this draft ("" when it recorded none).

    A draft whose run cannot be read back is refused, because its own `repo_license` could have been edited;
    `--allow-license` is the explicit way past that."""
    try:
        run_id = json.loads(draft.read_text(encoding="utf-8")).get("run_id")
        records = ctx.shadow.read(check_run_id(run_id)) if ctx.shadow else []
        run = next((r for r in records if r.get("type") == "run"), None)
    except (OSError, ValueError, AttributeError, CodeCheckError):
        run = None
    if run is None:
        if allow_license:
            return None
        raise CodeCheckError(f"draft {draft.name}: the run it came from is not in the shadow store, so its repo_license "
                             "cannot be checked; regenerate the draft, or pass --allow-license if you have the right "
                             "to publish this diff")
    lic = run.get("repo_license")
    return lic if isinstance(lic, str) else ""

def _synthetic(args, ctx) -> dict:
    stray = [flag for flag, given in (
        ("--source", args.source and not args.check_synthetic), ("--against", args.against and not args.check_synthetic),
        ("--allow", args.allow and not args.check_synthetic), ("--out", args.out and args.check_synthetic)) if given]
    if stray:
        raise CodeCheckError(f"{', '.join(stray)} does not apply to this mode: --source, --against and --allow go with "
                             "--check-synthetic, and --out goes with --brief")
    if args.brief:
        if not args.out:
            raise CodeCheckError("promote --brief needs --out <brief path>")
        out = _path(ctx, args.out)
        if out.resolve() == _path(ctx, args.brief).resolve():
            raise CodeCheckError("--out is the case --brief reads: the brief would overwrite the labelled case it is built from")
        brief = build_brief(load_json_object(_path(ctx, args.brief), "case"))
        out.parent.mkdir(parents=True, exist_ok=True)
        write_private(out, json.dumps(brief, indent=2, ensure_ascii=False) + "\n")  # private until a person has read it
        return {"brief": str(out), "language": brief["language"], "findings": len(brief["findings"]),
                "next": "fill in each pattern with one sentence about the kind of mistake (never the code), list in `allow` the generic "
                        "API names the defect needs, then have a model write the snippet from this brief alone. You, not the model, then run (its output quotes the source): code-check shadow promote --check-synthetic <dir> --source <case> --against <brief>"}
    if not args.source:
        raise CodeCheckError("promote --check-synthetic needs --source <the case the snippet was written from>")
    snippet_dir = _path(ctx, args.check_synthetic)
    snippet = load_json_object(snippet_dir / "case.json", "snippet")
    against = load_json_object(_path(ctx, args.against), "brief") if args.against else None
    source = load_json_object(_path(ctx, args.source), "case")
    problems = check_synthetic(snippet, source, brief=against, allow=args.allow)
    # The problems quote source terms and copied lines: for a person, never for the model that writes the snippet.
    return {"ok": not problems, "problems": problems, "snippet": snippet.get("name"),
            "next": "read it, run `code-check eval --live --only <name>` twice, then set calibrated and add it to tests/snippets" if not problems
            else "read the problems yourself and allow a shared term only if it is a generic API name; do not pass this output to the model "
                 "that wrote the snippet, since it quotes the source"}


def _promote(args, ctx) -> dict:
    if args.brief or args.check_synthetic:
        return _synthetic(args, ctx)
    if args.finalize:
        if args.dest is not None:
            dest = _path(ctx, args.dest)
        elif DEFAULT_CASES.is_dir():
            dest = DEFAULT_CASES
        else:  # an installed package has no tests/golden; never invent one inside site-packages
            raise CodeCheckError("no tests/golden directory next to this install; pass --dest")
        draft = _path(ctx, args.finalize)
        case = finalize_case(draft, dest, allow_private=args.allow_private, force=args.force,
                             allowed_licenses=ctx.config.golden.licenses, allow_license=args.allow_license,
                             recorded_license=_recorded_license(ctx, draft, allow_license=args.allow_license))
        return {"case": str(case), "case_id": json.loads(case.read_text(encoding="utf-8"))["case_id"]}
    if not args.out:
        raise CodeCheckError("promote --run needs --out <draft path>")
    if ctx.shadow is None:
        raise CodeCheckError("telemetry is off: set telemetry = true in your user config")
    case = draft_case(ctx.shadow, check_run_id(args.run))
    out = _path(ctx, args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    write_private(out, json.dumps(scrub(case), indent=2, ensure_ascii=False) + "\n")  # private code: 0600 until confirmed
    return {"draft": str(out), "case_id": case["case_id"], "label_status": case["label_status"],
            "labels": case["labels"], "expected_decision": case["expected_decision"],
            "next": "check each label (expected or not_expected), set label_status to \"confirmed\", "
                    "then run: code-check shadow promote --finalize <draft>"}


def run(args, ctx) -> dict:
    if args.shadow_cmd == "promote":
        return _promote(args, ctx)
    if ctx.shadow is None:
        raise CodeCheckError("telemetry is off: set telemetry = true in your user config")
    if args.shadow_cmd == "export-golden":
        return {"exported": export_golden(ctx.shadow, args.out), "out": args.out}
    if args.shadow_cmd == "record-verdict":
        return _record_verdicts(args, ctx)
    if args.shadow_cmd == "report":
        _check_since(args.since)
        report = build_report(ctx.shadow, repo=args.repo, since_days=args.since)
        if args.html:
            out = _path(ctx, args.html)
            out.parent.mkdir(parents=True, exist_ok=True)
            write_private(out, render_html(report))
            report["html"] = str(out)
        return report
    if args.shadow_cmd == "export-public":
        return export_public(ctx.shadow, _path(ctx, args.out))
    if args.shadow_cmd == "pull":
        if args.dir:
            if args.since is not None or args.include_forks:
                raise CodeCheckError("--since and --include-forks apply to --repo, not --dir")
            return import_dir(ctx.shadow, _path(ctx, args.dir))
        _check_since(args.since)
        return pull_github(ctx.runner, ctx.shadow, args.repo, cwd=ctx.cwd, since_days=args.since,
                           include_forks=args.include_forks)
    me = ctx.provider.whoami()
    if args.pr:
        return collect_outcomes(ctx.provider, ctx.shadow, ctx.resolve_ref(args.pr), me)
    results = []
    for pr in _prs_in_store(ctx.shadow):
        try:
            results.append({"pr": pr, **collect_outcomes(ctx.provider, ctx.shadow, ctx.parse_ref(pr), me)})
        except (CodeCheckError, ValueError) as e:
            results.append({"pr": pr, "error": str(e)})
    return {"results": results}
