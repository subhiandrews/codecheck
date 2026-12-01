"""Measure the review panel on a public review benchmark (developer tooling; the reviews cost tokens).

This is a thin layer over the PR replay (`codecheck.evals.replay`): it turns a benchmark's list of pull requests
into replay cases, and turns a replay run's results into the files the benchmark's own judge reads. It never judges
anything itself, and no benchmark data is kept in this repository.

    python -m codecheck.evals.bench cases-reviewbench|cases-martian|export|report --help

The commands are described in the "External benchmarks" section of docs/MAINTAINING.md.
"""

import argparse
import json
import re
from pathlib import Path

from codecheck.errors import CodeCheckError
from codecheck.evals import replay

live = replay.live  # taken from replay: importing `codecheck.evals.live` first hits an import cycle through `commands`

NWO = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")
PR_URL = re.compile(r"https://github\.com/(" + NWO.pattern + r")/pull/([1-9]\d{0,8})")
GITHUB = "https://github.com"
REVIEWBENCH_MIRROR = "https://github.com/review-bench"
STATUSES = ("matched_tp", "matched_fp", "novel_tp", "novel_fp")
AGENT = "code-check"
FETCH_TIMEOUT = 3600  # seconds; a large repository's history is a long download
HOST_TIMEOUT = 120
# Never wait at a credentials prompt: the host answers a repository that does not exist by asking for a login.
_GIT_AT = live.GIT.index("git")  # the assignment goes after env's own options
FETCH = (*live.GIT[:_GIT_AT], "GIT_TERMINAL_PROMPT=0", *live.GIT[_GIT_AT:], "fetch", "--quiet", "--no-tags", "--")


def _read_json(path: Path, what: str):
    try:
        return json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise CodeCheckError(f"{what} {path}: not readable JSON: {e}") from e


def _file_name(name: str) -> str:
    return re.sub(r"[^\w.@-]", "_", name)  # the same rule `replay run --raw-dir` names its files by


def _sha(value, what: str) -> str:
    if not isinstance(value, str) or not replay.SHA.fullmatch(value):
        raise CodeCheckError(f"{what} must be a full lowercase 40-character commit id")
    return value


# --- cases -------------------------------------------------------------------------------------------------------


def _has(ctx, clone: Path, *shas: str) -> bool:
    return all(replay._ok(ctx, clone, "cat-file", "-e", f"{sha}^{{commit}}") for sha in shas)


def build_case(ctx, clones: Path, *, name: str, nwo: str, base: str, head: str, urls: list[str], bench: dict) -> dict:
    """A replay case for one benchmark PR. The two commits are fetched into `clones/<owner>_<repo>` from the first of
    `urls` that has them, with their full history (the replay clones from it, so a blob-less fetch would not do).
    The case's base is the merge-base, which is what a three-dot diff and the replay both work from."""
    if not NWO.fullmatch(nwo):
        raise CodeCheckError(f"{name}: {nwo!r} is not an owner/repo name")
    clone = Path(clones).expanduser().resolve() / nwo.replace("/", "_")
    if not (clone / ".git").exists():
        clone.mkdir(parents=True, exist_ok=True)
        live.git(ctx, clone, "init", "--quiet")
    for url in urls:
        if _has(ctx, clone, base, head):
            break
        # The URLs are built from a checked owner/repo name and the refs are checked commit ids: none can be an option.
        ctx.runner.run([*FETCH, url, base, head], cwd=clone, timeout=FETCH_TIMEOUT)
    if not _has(ctx, clone, base, head):
        raise CodeCheckError(f"{name}: could not fetch {base[:10]} and {head[:10]} from {' or '.join(urls)}")
    for kind, sha in (("base", base), ("head", head)):  # a ref, so the commits survive a gc of the clone
        live.git(ctx, clone, "update-ref", f"refs/bench/{_file_name(name)}/{kind}", sha)
    merge_base = replay._out(ctx, clone, "merge-base", base, head).strip()
    diff = replay._out(ctx, clone, "diff", "--no-color", "--no-ext-diff", f"{merge_base}...{head}")
    return replay.validate_case({"name": name, "repo": nwo, "clone": str(clone), "head": head, "base": merge_base,
                                 "diff": diff, "comments": [], "bench": bench})


def _collect(entries, build) -> dict:
    """One case per entry; an entry that cannot be built is listed, never silently left out."""
    cases, failed = [], []
    for entry in entries:
        try:
            cases.append(build(entry))
        except CodeCheckError as e:
            failed.append(str(e))
    return {"cases": cases, "failed": failed}


def reviewbench_cases(ctx, manifest: list, clones: Path, *, mirror: str = REVIEWBENCH_MIRROR, upstream: str = GITHUB,
                      limit: int | None = None) -> dict:
    """Cases for ReviewBench PRs (`corpus/manifest.json` or `corpus/test/test.json`), named by the benchmark's PR key."""
    if not isinstance(manifest, list) or not all(isinstance(e, dict) for e in manifest):
        raise CodeCheckError("the manifest must be a JSON list of pull requests")

    def build(entry: dict) -> dict:
        nwo, number = entry.get("nwo"), entry.get("pr_number")
        if not isinstance(nwo, str) or not NWO.fullmatch(nwo) or not isinstance(number, int) or isinstance(number, bool):
            raise CodeCheckError(f"manifest entry {nwo!r} #{number!r}: needs an owner/repo `nwo` and a whole `pr_number`")
        base, head = _sha(entry.get("base"), f"{nwo}#{number}: base"), _sha(entry.get("head"), f"{nwo}#{number}: head")
        name = f"{nwo.replace('/', '_')}_{number}-{head[:8]}"
        bench = {"kind": "reviewbench", "repo": f"{GITHUB}/{nwo}", "pr_number": number, "base": base}
        return build_case(ctx, clones, name=name, nwo=nwo, base=base, head=head, bench=bench,
                          urls=[f"{mirror}/{nwo.replace('/', '_')}.git", f"{upstream}/{nwo}.git"])

    return _collect(manifest[:limit], build)


def martian_cases(ctx, golden: list, clones: Path, *, upstream: str = GITHUB, limit: int | None = None) -> dict:
    """Cases for the withmartian/code-review-benchmark PRs in one or more `offline/golden_comments/*.json` lists.
    Each entry names a fork PR by URL; its commits are read from the host with `gh api` (a GET)."""
    if not isinstance(golden, list) or not all(isinstance(e, dict) for e in golden):
        raise CodeCheckError("a golden file must be a JSON list of pull requests")

    def build(entry: dict) -> dict:
        url = entry.get("url")
        found = PR_URL.fullmatch(url) if isinstance(url, str) else None
        if found is None:
            raise CodeCheckError(f"golden entry {url!r}: not a GitHub pull request URL")
        nwo, number = found.group(1), int(found.group(2))
        res = ctx.runner.run(["gh", "api", f"repos/{nwo}/pulls/{number}"], timeout=HOST_TIMEOUT)
        try:
            pr = json.loads(res.stdout) if res.returncode == 0 else None
            base, head = pr["base"]["sha"], pr["head"]["sha"]
        except (json.JSONDecodeError, TypeError, KeyError) as e:
            raise CodeCheckError(f"{url}: could not read the pull request from the host") from e
        name = f"{nwo.replace('/', '_')}_{number}"
        base, head = _sha(base, f"{name}: base"), _sha(head, f"{name}: head")
        bench = {"kind": "martian", "url": url, "repo": f"{GITHUB}/{nwo}", "pr_number": number, "base": base}
        return build_case(ctx, clones, name=name, nwo=nwo, base=base, head=head, bench=bench, urls=[f"{upstream}/{nwo}.git"])

    return _collect(golden[:limit], build)


# --- export ------------------------------------------------------------------------------------------------------


def _finding(item, producer: str) -> tuple[dict, dict] | None:
    """A reviewer or aggregator finding as (judge finding, what the judge format has no field for), or None when it
    has no usable file, line or message."""
    if not isinstance(item, dict):
        return None
    file, line, message = item.get("file"), item.get("line"), item.get("message")
    if not isinstance(file, str) or not file or not isinstance(message, str) or not message.strip():
        return None
    if not isinstance(line, int) or isinstance(line, bool) or line < 1:
        return None
    file = file.removeprefix("./")
    return ({"producer": producer, "file": file, "start_line": line, "end_line": line, "message": message},
            {"producer": producer, "severity": item.get("severity"), "category": item.get("category")})


def _items(found) -> list:
    found = found.get("findings") if isinstance(found, dict) else found
    return found if isinstance(found, list) else []


def export(results: list[dict], cases: list[dict], raw_dir: Path | None, out: Path) -> dict:
    """Write one run's findings as judge input: `kept/<name>.json` holds what the aggregator kept (what a user sees)
    and, with `raw_dir`, `raw/<name>.json` holds every reviewer's findings before aggregation with the role as
    `producer`. `index.json` keeps, in the same order, each finding's role, severity and category, and each review's
    cost. A review that failed gets no file and is listed, so the judge's PR count shows it is missing; a review
    whose raw output is not in `raw_dir` is exported without a `raw` file and listed under `raw_missing`. An `out`
    that already holds an export is refused."""
    by_name = {c["name"]: c for c in cases}
    out = Path(out).expanduser()
    if any((out / leftover).exists() for leftover in ("kept", "raw", "index.json")):
        # A file left by an earlier export would be judged as if it were this run's.
        raise CodeCheckError(f"{out} already holds an export: give each run its own --out directory")
    seen: set = set()
    for result in results:  # every result is checked before any file is written, so a refusal leaves `out` untouched
        name = result.get("name") if isinstance(result, dict) else None
        bench = by_name.get(name, {}).get("bench") if isinstance(name, str) else None
        if not isinstance(bench, dict):
            raise CodeCheckError(f"result {name!r} is not a benchmark case of the cases file")
        if any(key not in bench for key in ("repo", "pr_number", "base")) or "head" not in by_name[name]:
            raise CodeCheckError(f"case {name} lacks the benchmark's repo, pr_number, base or head")
        if name in seen:
            raise CodeCheckError(f"case {name} has more than one result: export one run's --out file at a time")
        seen.add(name)
    index: dict = {}
    failed: list[dict] = []
    raw_missing: list[str] = []
    for result in results:
        name, case = result["name"], by_name[result["name"]]
        claude = result.get("claude") if isinstance(result.get("claude"), dict) else {}
        if result.get("error") or not claude.get("ok") or not isinstance(result.get("got"), list):
            failed.append({"name": name, "error": str(result.get("error") or "the review did not finish")})
            continue
        bench = case["bench"]
        pr = {"repo": bench["repo"], "pr_number": bench["pr_number"], "base": bench["base"], "head": case["head"]}
        sets = {"kept": [f for item in result["got"] if (f := _finding(item, AGENT))]}
        if raw_dir is not None:
            try:  # the replay keeps a review whose raw output could not be saved, so its kept findings still count
                raw = _read_json(Path(raw_dir).expanduser() / (_file_name(name) + ".raw.json"), "raw output")
            except CodeCheckError:
                raw_missing.append(name)
            else:
                reviewers = raw.get("reviewers") if isinstance(raw, dict) and isinstance(raw.get("reviewers"), dict) else {}
                sets["raw"] = [f for role in sorted(reviewers) for item in _items(reviewers[role]) if (f := _finding(item, role))]
        cost = claude.get("cost_usd")
        index[name] = {"cost_usd": cost, **{kind: [meta for _, meta in found] for kind, found in sets.items()}}
        for kind, found in sets.items():
            doc = {"pr": pr, "agent": AGENT, "findings": [finding for finding, _ in found],
                   **({"usage": {"cost_usd": cost}} if isinstance(cost, int | float) and kind == "kept" else {})}
            target = out / kind / (_file_name(name) + ".json")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.json").write_text(json.dumps(index, indent=2), encoding="utf-8")
    return {"exported": sorted(index), "failed": failed, "raw_missing": raw_missing, "out": str(out),
            "findings": {kind: sum(len(v.get(kind, [])) for v in index.values()) for kind in ("kept", "raw")}}


# --- report ------------------------------------------------------------------------------------------------------


def _ratio(a: float, b: float) -> float | None:
    return round(a / b, 4) if b else None


def _counts(rows: list[dict]) -> dict:
    n = {s: sum(1 for r in rows if r["status"] == s) for s in STATUSES}
    return {"findings": len(rows), **n,
            "grounded_precision": _ratio(n["matched_tp"], n["matched_tp"] + n["matched_fp"]),
            "augmented_precision": _ratio(n["matched_tp"] + n["novel_tp"], len(rows))}


def _recall(rows: list[dict], golden_tp: dict) -> dict:
    covered = {(r["pr"], i) for r in rows for i in r["covered"]}
    out = {}
    for name, keep in (("all", lambda s: True), ("high", lambda s: s == "high")):
        wanted = {(pr, i) for pr, items in golden_tp.items() for i, severity in items.items() if keep(severity)}
        out[name] = {"golden_tp": len(wanted), "found": len(wanted & covered), "recall": _ratio(len(wanted & covered), len(wanted))}
    return out


def report(details: list, index: dict, kind: str, golden_dir: Path | None = None) -> dict:
    """Break one judged run down in ways the judge's own summary does not: by our severity and, for the `raw` set,
    by reviewer role. `details` is the judge's `results.details.json`, whose findings are in the order `export` wrote
    them. With the benchmark's `golden/` directory, recall is counted too (a golden true positive is found when any
    finding covers it), along with what each role alone found and what the panel would find without that role;
    that last figure is an upper bound, since the aggregator may still drop a finding. A role's status counts depend
    on the order of the roles: the judge credits a reference finding to the first finding that matches it."""
    if kind not in ("kept", "raw"):
        raise CodeCheckError("the set is `kept` or `raw`")
    rows: list[dict] = []
    golden_tp: dict = {}
    judged = set()
    for pr in details:
        key = pr.get("pr_key") if isinstance(pr, dict) else None
        found = pr.get("candidate_findings") if isinstance(pr, dict) else None
        entry = index.get(key) if isinstance(key, str) else None
        meta = entry.get(kind) if isinstance(entry, dict) else None
        if not isinstance(found, list) or not isinstance(meta, list) or len(found) != len(meta):
            raise CodeCheckError(f"details for {key!r} do not line up with the exported `{kind}` findings")
        judged.add(key)
        if golden_dir is not None:
            doc = _read_json(Path(golden_dir).expanduser() / (_file_name(key) + ".json"), "golden file")
            items = doc.get("findings") if isinstance(doc, dict) else None
            if not isinstance(items, list):
                raise CodeCheckError(f"golden file for {key} has no list of findings")
            golden_tp[key] = {i: str(g.get("severity")) for i, g in enumerate(items)
                              if isinstance(g, dict) and g.get("tp_fp") == "tp"}
        for detail, m in zip(found, meta, strict=True):
            status = detail.get("status") if isinstance(detail, dict) else None
            if status not in STATUSES:
                raise CodeCheckError(f"details for {key}: unknown status {status!r}")
            indices = detail.get("covered_golden_indices") or []
            if not isinstance(indices, list) or not isinstance(m, dict):
                raise CodeCheckError(f"details for {key}: a finding is not in the judge's or the export's format")
            covered = [i for i in indices if isinstance(i, int) and i in golden_tp.get(key, {})]
            rows.append({"pr": key, "status": status, "covered": covered,
                         "producer": str(m.get("producer")), "severity": str(m.get("severity"))})
    costs = [v["cost_usd"] for k, v in index.items() if k in judged and isinstance(v.get("cost_usd"), int | float)]  # judged entries are objects
    out = {"set": kind, "prs": len(judged), "prs_not_judged": sorted(set(index) - judged), **_counts(rows),
           "findings_per_pr": _ratio(len(rows), len(judged)),
           "cost_usd": round(sum(costs), 4), "cost_per_pr": _ratio(sum(costs), len(costs)),
           "by_severity": {s: _counts([r for r in rows if r["severity"] == s]) for s in sorted({r["severity"] for r in rows})}}
    if kind == "raw":
        out["by_role"] = {p: _counts([r for r in rows if r["producer"] == p]) for p in sorted({r["producer"] for r in rows})}
    if golden_dir is not None:
        out["recall"] = _recall(rows, golden_tp)
        for role, entry in out.get("by_role", {}).items():
            entry["alone"] = _recall([r for r in rows if r["producer"] == role], golden_tp)
            entry["panel_without"] = _recall([r for r in rows if r["producer"] != role], golden_tp)
    return out


# --- command line ------------------------------------------------------------------------------------------------


def _lines(path: Path) -> list[dict]:
    try:
        return [json.loads(ln) for ln in Path(path).expanduser().read_text(encoding="utf-8").splitlines() if ln.strip()]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise CodeCheckError(f"results file {path}: not readable JSON lines: {e}") from e


def _as_list(value) -> list:
    if not isinstance(value, list):
        raise CodeCheckError("a golden file must be a JSON list of pull requests")
    return value


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m codecheck.evals.bench", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    limit = replay._non_negative(int)
    rb = sub.add_parser("cases-reviewbench", help="build replay cases from a ReviewBench manifest (fetches commits; no model)")
    rb.add_argument("--manifest", type=Path, required=True, help="corpus/manifest.json or corpus/test/test.json")
    mt = sub.add_parser("cases-martian", help="build replay cases from code-review-benchmark golden files (fetches commits; no model)")
    mt.add_argument("--golden", type=Path, action="append", required=True, help="an offline/golden_comments/*.json file")
    for p in (rb, mt):
        p.add_argument("--clones", type=Path, required=True, help="directory that holds one clone per repository")
        p.add_argument("--limit", type=limit, default=None)
        p.add_argument("--out", type=Path, required=True, help="write the cases here, for `replay run`")
    ex = sub.add_parser("export", help="write one replay run's findings as judge input (no model)")
    ex.add_argument("--cases", type=Path, required=True)
    ex.add_argument("--results", type=Path, required=True, help="the --out file of one `replay run` of those cases")
    ex.add_argument("--raw-dir", type=Path, default=None, help="the --raw-dir of that run, to also export each role's findings")
    ex.add_argument("--out", type=Path, required=True)
    rp = sub.add_parser("report", help="break a judged run down by severity and reviewer role (no model)")
    rp.add_argument("--details", type=Path, required=True, help="the judge's results.details.json")
    rp.add_argument("--export", type=Path, required=True, help="the --out directory of `export`")
    rp.add_argument("--set", choices=("kept", "raw"), default="kept", help="which exported set the judge was given")
    rp.add_argument("--golden", type=Path, default=None, help="the benchmark's golden/ directory, to count recall")
    args = parser.parse_args(argv)
    try:
        if args.command == "export":
            print(json.dumps(export(_lines(args.results), replay.load_cases(args.cases), args.raw_dir, args.out), indent=2))
            return 0
        if args.command == "report":
            details, index = _read_json(args.details, "details"), _read_json(args.export / "index.json", "export index")
            if not isinstance(details, list) or not isinstance(index, dict):
                raise CodeCheckError("the details must be a list and the export index an object")
            print(json.dumps(report(details, index, args.set, args.golden), indent=2))
            return 0
        ctx = replay._context()
        if args.command == "cases-reviewbench":
            built = reviewbench_cases(ctx, _read_json(args.manifest, "manifest"), args.clones, limit=args.limit)
        else:
            golden = [entry for path in args.golden for entry in _as_list(_read_json(path, "golden file"))]
            built = martian_cases(ctx, golden, args.clones, limit=args.limit)
        args.out.expanduser().write_text(json.dumps(built["cases"], indent=2), encoding="utf-8")
        print(json.dumps({"cases": len(built["cases"]), "failed": built["failed"], "out": str(args.out)}, indent=2))
        return 1 if built["failed"] else 0
    except (CodeCheckError, OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        print(json.dumps({"error": str(e)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
