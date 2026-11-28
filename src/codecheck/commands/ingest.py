import json
import re
import shutil

from codecheck.commands._common import (
    check_finding_paths,
    finding_items,
    load_meta,
    note_feedback,
    write_json,
)
from codecheck.core.findings import validate_findings

NAME = "ingest"
HELP = "Validate the findings files the reviewers wrote for a run"


def add_arguments(p) -> None:
    p.add_argument("--run", required=True)


def _label(value: object) -> str:
    """A config value (a model name may hold `:`, `[` or `]`) as a short label the feedback validator accepts; debugging context must never veto the signal."""
    text = re.sub(r"[^A-Za-z0-9,._-]", "_", str(value))[:40].lstrip("_.,-")
    return text or "unknown"


def _earlier(path) -> dict:
    """What an earlier ingest wrote, or {}: the attempt count and the reviewers it found missing. Planted values are ignored."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    attempt = data.get("attempt")
    missing = data.get("missing")
    return {"attempt": attempt if isinstance(attempt, int) and not isinstance(attempt, bool) and 0 < attempt < 100 else 1,
            "missing": sorted(m for m in missing if isinstance(m, str)) if isinstance(missing, list) else []}


def _snapshot(fdir) -> list[dict]:
    """Names, sizes and ages of the files in the findings folder: enough to tell a late writer from one that never wrote."""
    rows = []
    for p in sorted(fdir.glob("*")):
        try:
            st = p.lstat()
        except OSError:
            continue
        rows.append({"name": p.name, "size": st.st_size, "mtime": int(st.st_mtime), "symlink": p.is_symlink()})
    return rows


def _earlier_invalid(path) -> dict[str, list[str]]:
    """The `invalid` entries an earlier ingest wrote. Only lists of strings count: nothing else may reach post."""
    try:
        earlier = json.loads(path.read_text(encoding="utf-8")).get("invalid")
    except (OSError, ValueError, AttributeError):
        return {}
    if not isinstance(earlier, dict):
        return {}
    kept = {m: [e for e in errs if isinstance(e, str)] for m, errs in earlier.items() if isinstance(errs, list)}
    return {m: errs for m, errs in kept.items() if errs}


def run(args, ctx) -> dict:
    meta = load_meta(ctx, args.run)
    fdir = ctx.run_dir(args.run) / "findings"
    valid: dict[str, int] = {}
    invalid: dict[str, list[str]] = {}
    missing: list[str] = []
    for member in meta["panel"]["members"]:
        path = fdir / f"{member}.json"
        if path.is_symlink():
            path.unlink()
            invalid[member] = [f"{member}: findings file was a symlink; rejected"]
            continue
        if not path.exists():
            missing.append(member)
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            (fdir / "invalid").mkdir(exist_ok=True)
            shutil.move(path, fdir / "invalid" / path.name)
            invalid[member] = [f"{member}: not valid JSON ({e})"]
            continue
        findings, errors = validate_findings(finding_items(raw), reviewer=member, root=meta["root"])
        findings, errors = check_finding_paths(findings, errors, meta["root"], member)
        path.unlink()  # never write through a symlink planted by a reviewer
        path.write_text(json.dumps([f.to_dict() for f in findings], indent=2), encoding="utf-8")
        valid[member] = len(findings)
        if errors:
            invalid[member] = errors
    ingest_path = ctx.run_dir(args.run) / "ingest.json"
    before = _earlier(ingest_path)
    attempt = before.get("attempt", 0) + 1
    # The skills run ingest again after re-dispatching `missing` reviewers. Validation rewrites a findings file
    # without its bad items and quarantines unparseable ones, so a second run would forget they were invalid.
    for member, errors in _earlier_invalid(ingest_path).items():
        if member not in meta["panel"]["members"]:
            continue
        invalid[member] = errors + [e for e in invalid.get(member, []) if e not in errors]
        if member in missing:
            missing.remove(member)
    # A reviewer that wrote its findings under another name (#105) is `missing`; naming the file makes that visible.
    # `aggregator.json` is not exempt: ingest runs before the aggregator, and `post` reads that file as the review.
    expected = {f"{m}.json" for m in meta["panel"]["members"]}
    stray = sorted(p.name for p in fdir.glob("*.json") if p.name not in expected and p.is_file())
    result = {"valid": valid, "invalid": invalid, "missing": missing, "stray": stray, "incomplete": bool(invalid or missing), "attempt": attempt}
    write_json(ingest_path, result)
    # The skills re-dispatch `missing` reviewers once, so a reviewer still missing on the second ingest is a defect worth
    # reporting; a first-ingest gap the retry fixes is expected. A stray file is reported at once: a retry does not remove it.
    if stray or (missing and attempt > 1):
        models = meta.get("models") or {}
        note_feedback(
            ctx, "findings-missing", "ingest",  # ids only: the member names and whether a stray file exists. No run id or file names, so the same failure in another run counts up
            missing=",".join(sorted(missing))[:120] or "none", stray=int(bool(stray)),
            context={"skill": _label(meta.get("skill") or "unknown"), "mode": _label(meta.get("mode") or "unknown"),
                     "runtime": _label(meta.get("runtime") or "unknown"), "attempt": attempt,
                     "members": len(meta["panel"]["members"]), "chunks": len(meta.get("chunks") or []),
                     "missing_models": ",".join(_label(models.get(m) or "default") for m in sorted(missing))[:120] or "none",
                     "missing_first_try": len(before.get("missing", [])), "invalid": len(invalid), "stray_files": len(stray)},
            evidence={"run_id": args.run, "result": result, "earlier_missing": before.get("missing", []),
                      "members": meta["panel"]["members"], "models": models, "skill": meta.get("skill"), "mode": meta.get("mode"),
                      "runtime": meta.get("runtime"), "head_sha": meta.get("head_sha"), "chunk_sizes": [len(c) for c in meta.get("chunks") or []],
                      "findings_dir": _snapshot(fdir), "stray": stray})
    return result
