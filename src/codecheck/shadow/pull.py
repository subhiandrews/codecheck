"""Bring telemetry that CI runs uploaded as artifacts into the local store.

Artifact contents are untrusted: a fork's PR can change the workflow that uploads them. So by default only artifacts
of runs whose head repository is the repository itself are fetched, and nothing is copied into place as it is:
records are read, checked to belong to the run their file names, and written again through the store (scrubbed, 0600).
Only the record types a CI review writes are kept. Verdicts, outcomes, human comments and PR states are never imported
(this machine records them from GitHub itself); a run record loses `repo_private`, so an imported run never reaches the
hand-off queue, which takes only runs recorded as public; a timestamp is never later than the import, so an artifact
cannot make its run the newest one for a PR; and `shadow pull --repo` drops a run that names another repository.
JSON nested deeper than MAX_DEPTH or holding NaN or Infinity is refused, and so is a record whose names (LABEL_KEYS)
are neither strings nor null; symlinks, and hand-off files more than three
levels deep, are skipped. An imported run starts and ends with an `import` record, so one that stopped part way is
imported again (a run recorded on this machine has none and is never replaced), and one pull imports at a time.
"""

import json
import math
import tempfile
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from codecheck.config import REPO_NAME
from codecheck.core.state import FileLock
from codecheck.errors import CodeCheckError
from codecheck.runids import check_run_id
from codecheck.shadow.scrub import scrub, scrub_text
from codecheck.shadow.store import ShadowStore, write_private

ARTIFACT_PREFIX = "code-check-telemetry-"
MAX_FILE_BYTES = 50 * 1024 * 1024
LEDGER = "pulled.json"
GH_TIMEOUT = 300  # seconds for one gh call: a stalled download must not hang the pull
MAX_DEPTH = 32  # records are a few levels deep; deeper JSON from an artifact is refused before anything recurses on it
IMPORT_TYPES = {"run", "reviewer_finding", "finding", "dropped", "decision", "signals", "runtime", "headless_run"}
# Fields that commands use as names (PR refs, ids, labels): a record holding one that is not a string is dropped, so
# no reader (collect, report, export) meets a list or a number where it parses a name.
LABEL_KEYS = ("repo", "pr", "skill", "mode", "head_sha", "tool_version", "config_hash", "id", "file", "severity",
              "category", "reviewer", "event", "runtime")
IMPORT_MARK = "import"  # the first and last record of an imported run: "started" without "done" is a partial import


def _reject_constant(name: str):
    raise ValueError(f"not JSON: {name}")


def _loads(text: str):
    """Artifact JSON, or None when it does not parse, holds NaN or Infinity, or nests deeper than MAX_DEPTH."""
    try:
        data = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return None
    stack = [(data, 1)]
    while stack:
        value, depth = stack.pop()
        if depth > MAX_DEPTH:
            return None
        if isinstance(value, dict):
            stack.extend((v, depth + 1) for v in value.values())
        elif isinstance(value, list):
            stack.extend((v, depth + 1) for v in value)
        elif isinstance(value, float) and not math.isfinite(value):
            return None  # a float too large for a double parses as inf
    return data


def _run_id(name: str, suffix: str) -> str | None:
    if not name.endswith(suffix):
        return None
    try:
        return check_run_id(name[: -len(suffix)])
    except CodeCheckError:
        return None


def _text(path: Path) -> str | None:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
        return None
    return path.read_text(encoding="utf-8", errors="replace")


def _import_handoff(shadow: ShadowStore, run_id: str, src: Path, *, replace: bool = False) -> int:
    dest_root = shadow.handoff_dir(run_id)
    n = 0
    for path in sorted(src.rglob("*")):
        rel = path.relative_to(src)
        if path.is_symlink() or not path.is_file() or ".." in rel.parts or len(rel.parts) > 3:
            continue
        if any(p.is_symlink() for p in (src / Path(*rel.parts[:i]) for i in range(1, len(rel.parts)))):
            continue
        text = _text(path)
        dest = dest_root / rel
        if text is None or (dest.exists() and not replace):  # `replace`: redoing our own partial import
            continue
        for parent in reversed(dest.relative_to(dest_root).parents[:-1]):
            (dest_root / parent).mkdir(mode=0o700, exist_ok=True)
        if path.suffix == ".json":
            data = _loads(text)
            if data is None:
                continue
            text = json.dumps(scrub(data), indent=2, ensure_ascii=False)
        else:
            text = scrub_text(text)
        write_private(dest, text)
        n += 1
    return n


def _record(rec, run_id: str, now: float) -> dict | None:
    if not isinstance(rec, dict) or rec.get("run_id") != run_id:
        return None
    if not isinstance(rec.get("type"), str) or rec["type"] not in IMPORT_TYPES:
        return None
    if any(rec.get(k) is not None and not isinstance(rec[k], str) for k in LABEL_KEYS):  # None: e.g. a local run's pr
        return None
    drop = ("schema", "run_id", "repo_private") if rec["type"] == "run" else ("schema", "run_id")
    out = {k: v for k, v in rec.items() if k not in drop}
    ts = out.pop("ts", None)
    if (isinstance(ts, int) and not isinstance(ts, bool)) or (isinstance(ts, float) and math.isfinite(ts)):
        out["ts"] = min(ts, now)  # no later than the import (an int compares exactly, however long); else import time
    return {**out, "imported": True} if rec["type"] == "run" else out


def _belongs(records: list[dict], repo: str) -> bool:
    """Every repository or PR a run's records name is `repo` (or a PR of it); GitHub names ignore case."""
    want = repo.casefold()
    for rec in records:  # _record has already made `repo` and `pr` strings or None
        if isinstance(rec.get("repo"), str) and rec["repo"].casefold() != want:
            return False
        if isinstance(rec.get("pr"), str) and not rec["pr"].casefold().startswith(f"{want}#"):
            return False
    return True


def import_dir(shadow: ShadowStore, src: Path, *, repo: str | None = None) -> dict:
    """Import one store folder (an unzipped artifact). A run already in the store is skipped whole, so importing
    the same folder twice changes nothing; a run whose earlier import stopped part way is imported again. With `repo`,
    a run whose records name another repository or one of its PRs is skipped."""
    src = Path(src)
    if src.is_symlink() or not src.is_dir():
        raise CodeCheckError(f"not a directory: {src}")
    shadow.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = FileLock(shadow.root / "pull.lock", stale_after=3600)
    if not lock.acquire():
        raise CodeCheckError("another shadow pull is importing into this store")
    try:
        return _import_runs(shadow, src, repo)
    finally:
        lock.release()


def _import_runs(shadow: ShadowStore, src: Path, repo: str | None) -> dict:
    runs = skipped = records = foreign = 0
    for path in sorted(src.glob("*.jsonl")):
        run_id = _run_id(path.name, ".jsonl")
        text = _text(path) if run_id else None
        if text is None:
            continue
        marks = [r.get("state") for r in shadow.read(run_id) if r.get("type") == IMPORT_MARK]
        retry = "started" in marks and "done" not in marks
        if retry:
            (shadow.root / f"{run_id}.jsonl").unlink()  # our own partial import: start that run again
        elif shadow.read(run_id):
            skipped += 1
            continue
        now = shadow.now()
        kept = [r for r in (_record(_loads(line), run_id, now) for line in text.split("\n")) if r is not None]
        if not kept:
            continue
        if repo and not _belongs(kept, repo):
            foreign += 1
            continue
        shadow.append(run_id, {"type": IMPORT_MARK, "state": "started"})
        diff = _text(src / f"{run_id}.diff")
        if diff:
            shadow.save_diff(run_id, diff)
        raw = _text(src / f"{run_id}.raw.json")
        data = _loads(raw) if raw else None
        if isinstance(data, dict):
            shadow.save_raw(run_id, data)
        folder = src / f"{run_id}.handoff"
        if folder.is_dir() and not folder.is_symlink():
            _import_handoff(shadow, run_id, folder, replace=retry)
        for rec in kept:
            shadow.append(run_id, rec)
        shadow.append(run_id, {"type": IMPORT_MARK, "state": "done"})
        records += len(kept)
        runs += 1
    out = {"runs": runs, "records": records, "already_present": skipped}
    return {**out, "other_repository": foreign} if foreign else out


# What may leave the runner for a public repository: what the PR already shows, as ids, labels and counts. No
# finding text (a reviewer's finding the aggregator dropped was never posted), no diff, transcript or raw output.
PUBLIC_FIELDS = {
    "run": ("skill", "mode", "repo", "pr", "head_sha", "tool_version", "config_hash", "panel", "models", "handoff", "blind"),
    "finding": ("id", "file", "line", "severity", "category", "inline", "reviewers", "source"),
    "decision": ("event", "incomplete", "search_unavailable"),
    "signals": ("transcript", "tool_calls", "tool_errors", "tool_errors_by_tool", "retries", "permission_denials",
                "agents", "turns", "output_tokens"),
    "headless_run": ("pr", "mode", "ok", "cost_usd", "usage", "duration_s"),
}


def export_public(shadow: ShadowStore, dest: Path) -> dict:
    """Write each run's records, reduced to PUBLIC_FIELDS, into `dest` as `<run_id>.jsonl` (what `import_dir` reads)."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    runs = records = 0
    for run_id in shadow.run_ids():
        lines = []
        for rec in shadow.read(run_id):
            keep = PUBLIC_FIELDS.get(rec.get("type"))
            if keep is None:
                continue
            lines.append(json.dumps({"schema": rec.get("schema"), "ts": rec.get("ts"), "run_id": run_id,
                                     "type": rec["type"], **{k: rec[k] for k in keep if k in rec}}, sort_keys=True))
        if lines:
            write_private(dest / f"{run_id}.jsonl", "\n".join(lines) + "\n")
            runs += 1
            records += len(lines)
    return {"runs": runs, "records": records, "out": str(dest)}


def _ledger(shadow: ShadowStore) -> dict:
    path = shadow.root / LEDGER
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() and not path.is_symlink() else {}
    except (OSError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def pull_github(runner, shadow: ShadowStore, repo: str, *, cwd: Path, since_days: float | None = None,
                include_forks: bool = False, now: Callable[[], float] = time.time) -> dict:
    """Download the repository's telemetry artifacts with `gh` and import each one."""
    if not REPO_NAME.fullmatch(repo or ""):
        raise CodeCheckError(f"--repo must look like OWNER/NAME: {repo!r}")
    res = runner.run(["gh", "api", "--paginate", f"repos/{repo}/actions/artifacts?per_page=100",
                      "--jq", f'.artifacts[] | select(.name | startswith("{ARTIFACT_PREFIX}"))'], cwd=cwd,
                     timeout=GH_TIMEOUT)
    if res.returncode != 0:
        raise CodeCheckError(f"could not list artifacts of {repo}: {(res.stderr or res.stdout).strip()[:300]}")
    shadow.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    ledger = _ledger(shadow)
    done: list[int] = [i for i in ledger.get(repo, []) if isinstance(i, int)]
    cutoff = now() - since_days * 86400 if since_days else None
    out = {"artifacts": 0, "runs": 0, "records": 0, "skipped": {}, "errors": []}

    def skip(reason: str) -> None:
        out["skipped"][reason] = out["skipped"].get(reason, 0) + 1

    for line in res.stdout.split("\n"):  # one JSON value per line; splitlines() also breaks on U+2028
        art = _loads(line) if line.strip() else None
        if not isinstance(art, dict):
            continue
        art_id, name = art.get("id"), art.get("name")
        wf = art.get("workflow_run") if isinstance(art.get("workflow_run"), dict) else {}
        run = wf.get("id")
        if not (isinstance(art_id, int) and isinstance(run, int) and isinstance(name, str)
                and name.startswith(ARTIFACT_PREFIX) and name[len(ARTIFACT_PREFIX):].replace("-", "").isdigit()):
            skip("malformed")
            continue
        if art_id in done:
            skip("already_pulled")
            continue
        if art.get("expired"):
            skip("expired")
            continue
        head, base = wf.get("head_repository_id"), wf.get("repository_id")
        if not include_forks and not (isinstance(head, int) and head == base):  # unknown counts as a fork
            skip("fork")
            continue
        if cutoff is not None and _epoch(art.get("created_at")) < cutoff:
            skip("older")
            continue
        with tempfile.TemporaryDirectory(prefix="code-check-pull-") as tmp:
            got = runner.run(["gh", "run", "download", str(run), "--repo", repo, "--name", name, "--dir", tmp], cwd=cwd,
                             timeout=GH_TIMEOUT)
            if got.returncode != 0:
                out["errors"].append({"artifact": name, "error": (got.stderr or got.stdout).strip()[:300]})
                continue
            counts = import_dir(shadow, Path(tmp), repo=repo)
        out["artifacts"] += 1
        out["runs"] += counts["runs"]
        out["records"] += counts["records"]
        if counts.get("other_repository"):
            out["skipped"]["other_repository"] = out["skipped"].get("other_repository", 0) + counts["other_repository"]
        done.append(art_id)
        ledger[repo] = done
        write_private(shadow.root / LEDGER, json.dumps(ledger, sort_keys=True))
    return out


def _epoch(value) -> float:
    """Seconds since the epoch for an ISO-8601 time such as GitHub's `2026-01-02T03:04:05Z`; 0 when unreadable."""
    try:
        return datetime.fromisoformat(value).timestamp() if isinstance(value, str) else 0.0
    except ValueError:
        return 0.0
