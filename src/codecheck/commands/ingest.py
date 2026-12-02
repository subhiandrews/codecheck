import json
import os
import re

from codecheck.commands._common import (
    check_finding_paths,
    finding_items,
    load_meta,
    note_feedback,
    write_json,
)
from codecheck.core.findings import validate_findings
from codecheck.errors import CodeCheckError

NAME = "ingest"
HELP = "Validate the findings files the reviewers wrote for a run"


def add_arguments(p) -> None:
    p.add_argument("--run", required=True)
    p.add_argument("--chunk", type=int, default=None, metavar="N",
                   help="set the findings of chunk N (1 is the first) aside, so the next chunk's reviewers cannot overwrite them")


CHUNKS = "chunks"  # findings/chunks/<n>/<member>.json: one chunk's findings, set aside until the final ingest merges them
MERGED = ".merged"  # a set-aside file the final ingest has already merged keeps its place under this suffix


def _chunk_members(meta) -> list[list[str]]:
    """For each chunk of the plan, the members that review it: a language expert only where its own files are."""
    panel = meta["panel"]
    languages = panel.get("languages") or {}
    plan = []
    for chunk in meta.get("chunks") or []:
        plan.append([m for m in panel["members"]
                     if not m.startswith("lang-") or any(path in languages.get(m.removeprefix("lang-"), []) for path in chunk)])
    return plan


def _chunk_dir(fdir, index: int, create: bool = False):
    """findings/chunks/<index>, refusing a symlink at either level: reviewers can write into the findings folder."""
    folder = fdir / CHUNKS / str(index)
    for part in (fdir / CHUNKS, folder):
        if part.is_symlink():
            raise CodeCheckError("the chunk findings folder is a symlink; rejected")
        if create:
            part.mkdir(exist_ok=True)
    return folder


def _set_aside(meta, fdir, index: int) -> dict:
    """Every chunk's reviewers write the same findings/<member>.json. Move this chunk's files out of the way before the
    next chunk is dispatched, and say which of its reviewers wrote nothing (#167)."""
    plan = _chunk_members(meta)
    if not 1 <= index <= len(plan):
        raise CodeCheckError(f"--chunk must be between 1 and {len(plan)} for this run" if plan else "this run has no chunks")
    fdir.mkdir(exist_ok=True)
    folder = _chunk_dir(fdir, index, create=True)
    moved = []
    for member in meta["panel"]["members"]:
        path = fdir / f"{member}.json"
        if path.is_symlink():
            path.unlink()
        elif path.is_file():
            os.replace(path, folder / path.name)  # replaces whatever is there, a symlink included, never writes through it
            moved.append(member)
    have = {member for member in plan[index - 1] if any(_is_file(folder / f"{member}{suffix}") for suffix in (".json", MERGED))}
    return {"chunk": index, "chunks": len(plan), "set_aside": moved, "missing": [m for m in plan[index - 1] if m not in have]}


def _is_file(path) -> bool:
    return path.is_file() and not path.is_symlink()


def _set_aside_files(meta, fdir, member: str) -> tuple[list, set[int]]:
    """The member's set-aside files that are not merged yet, and the chunks an earlier ingest already merged."""
    pending, merged = [], set()
    for index in range(1, len(meta.get("chunks") or []) + 1):
        folder = fdir / CHUNKS / str(index)
        if _is_file(folder / f"{member}.json"):
            pending.append(folder / f"{member}.json")
        elif _is_file(folder / f"{member}{MERGED}"):
            merged.add(index)
    return pending, merged


def _quarantine(fdir, source, name: str) -> None:
    """Keep an unparseable findings file for inspection, unless `invalid` was planted as a link out of the run folder."""
    folder = fdir / "invalid"
    if folder.is_symlink():
        source.unlink()
        return
    folder.mkdir(exist_ok=True)
    target = folder / name
    if target.is_dir() and not target.is_symlink():  # os.replace would raise; a planted link is replaced, never followed
        source.unlink()
        return
    os.replace(source, target)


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
    if getattr(args, "chunk", None) is not None:
        return _set_aside(meta, fdir, args.chunk)
    valid: dict[str, int] = {}
    invalid: dict[str, list[str]] = {}
    missing: list[str] = []
    plan = _chunk_members(meta)
    for index in range(1, len(plan) + 1):
        _chunk_dir(fdir, index)  # refuse a planted symlink before any member's file is rewritten
    for member in meta["panel"]["members"]:
        path = fdir / f"{member}.json"
        if path.is_symlink():
            path.unlink()
            invalid[member] = [f"{member}: findings file was a symlink; rejected"]
            continue
        pending, merged = _set_aside_files(meta, fdir, member)
        sources = [*pending, *([path] if path.exists() else [])]
        if not sources:
            missing.append(member)
            continue
        items, unreadable, wrong_shape = [], [], []
        for source in sources:
            try:
                part = finding_items(json.loads(source.read_text(encoding="utf-8")))
                if len(sources) == 1:
                    items = part  # one file: validation reports a wrong shape as it always did
                elif isinstance(part, list):
                    items.extend(part)
                else:
                    wrong_shape.append(f"{member}: chunk {source.parent.name if source != path else 'last'}: findings must be a JSON array")
            except (json.JSONDecodeError, UnicodeDecodeError) as e:
                _quarantine(fdir, source, path.name if source == path else f"{member}.chunk{source.parent.name}.json")
                unreadable.append(f"{member}: not valid JSON ({e})")
        if len(unreadable) == len(sources):
            invalid[member] = unreadable
            continue
        findings, errors = validate_findings(items, reviewer=member, root=meta["root"])
        findings, errors = check_finding_paths(findings, errors, meta["root"], member)
        errors = unreadable + wrong_shape + errors
        if path.exists():
            path.unlink()  # never write through a symlink planted by a reviewer
        path.write_text(json.dumps([f.to_dict() for f in findings], indent=2), encoding="utf-8")
        mine = [index for index, chunk in enumerate(plan, 1) if member in chunk]
        counted = len(mine) > 1 and meta.get("runtime") != "codex"  # `panel run` collects each chunk's output itself
        # Every chunk this member reviewed must have left a file. One that was never set aside is the member's raw output
        # only before the first merge (afterwards that path holds the merged result) and stands for one chunk.
        covered = merged | {int(source.parent.name) for source in pending}
        if counted and path in sources and not merged:
            covered.add(next((index for index in mine if index not in covered), mine[-1]))
        for index in sorted(covered - merged):  # only now that the merged file is written, so a failed write loses nothing
            marker = _chunk_dir(fdir, index, create=True) / f"{member}{MERGED}"
            if marker.with_suffix(".json").exists():
                os.replace(marker.with_suffix(".json"), marker)
            else:
                marker.unlink(missing_ok=True)
                marker.write_text("", encoding="utf-8")
        have = sum(index in covered for index in mine)
        if counted and have < len(mine):
            errors.append(f"{member}: findings for {have} of {len(mine)} chunks")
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
