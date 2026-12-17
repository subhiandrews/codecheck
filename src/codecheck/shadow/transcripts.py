"""Find and summarise Claude Code session transcripts for a run. Output is always scrubbed."""

import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from codecheck.shadow.scrub import scrub, scrub_text

_ERROR_CAP = 300
_GUIDANCE_CAP = 20  # entries; each is cut to _ERROR_CAP characters
_GUIDANCE = "ignored guidance:"


def find_transcript(
    projects_dir: Path,
    run_id: str,
    *,
    max_age_s: float = 86400,
    now: Callable[[], float] = time.time,
) -> Path | None:
    try:
        cutoff = now() - max_age_s
        candidates = []
        for p in projects_dir.glob("*/*.jsonl"):
            try:
                if p.is_file() and not p.is_symlink() and (m := p.stat().st_mtime) >= cutoff:
                    candidates.append((m, p))
            except OSError:
                continue
        needle = run_id.encode("utf-8")
        for _, p in sorted(candidates, key=lambda c: c[0], reverse=True):
            try:
                if needle in p.read_bytes():
                    return p
            except OSError:
                continue
    except OSError:
        return None
    return None


def subagent_transcripts(main: Path) -> list[Path]:
    folder = main.with_suffix("") / "subagents"
    try:
        return sorted(folder.glob("*.jsonl"))
    except OSError:
        return []


def belongs_to_run(path: Path, run_id: str) -> bool:
    """True when the file's first `user` entry is a string naming this run's directory (`RUN_DIR=<state>/runs/<run_id>`)."""
    needle = f"runs/{run_id}"
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not (isinstance(entry, dict) and entry.get("type") == "user"):
                    continue
                msg = entry.get("message")
                content = msg.get("content") if isinstance(msg, dict) else None
                return isinstance(content, str) and needle in content
    except OSError:
        return False
    return False


def _epoch(entry: dict) -> float | None:
    ts = entry.get("timestamp")
    if not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return None


def _result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            b.get("text", "") if isinstance(b, dict) else str(b) for b in content
        )
    return "" if content is None else str(content)


def _guidance_lines(text: str, found: list[str]) -> None:
    """Collect `done:` lines reporting ignored guidance, scrubbed, capped and without repeats."""
    for line in text.splitlines():
        if len(found) >= _GUIDANCE_CAP:
            return
        stripped = line.strip()
        if stripped.lower().startswith("done:") and _GUIDANCE in stripped.lower():
            entry = scrub_text(stripped)[:_ERROR_CAP]
            if entry not in found:
                found.append(entry)


def extract_signals(paths: Sequence[Path], *, windows: Mapping[Path, tuple[float, float]] | None = None) -> dict:
    """Deterministic counts from transcripts. `ignored_guidance` comes only from the assistant text of subagent
    transcripts (`agent-*.jsonl`) and only from their `done:` lines, never from the main session, tool results,
    thinking blocks or user prompts. For a path in `windows`, only entries whose `timestamp` lies in the
    closed (start, end) epoch-seconds window count; entries without a usable timestamp are skipped."""
    out = {
        "tool_calls": 0, "tool_errors": [], "retries": 0,
        "permission_denials": 0, "agents": [], "unreadable_lines": 0, "ignored_guidance": [],
    }
    for path in paths:
        is_subagent = path.stem.startswith("agent-")
        agent = {"name": path.stem, "tool_calls": 0, "tool_errors": 0, "turns": 0, "output_tokens": 0}
        uses: dict[str, tuple[str, str]] = {}
        last_error: tuple[str, str] | None = None
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            out["unreadable_lines"] += 1
            out["agents"].append(agent)
            continue
        window = (windows or {}).get(path)
        for line in lines:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
                if not isinstance(entry, dict):
                    raise TypeError("not an object")
                if window is not None and not ((at := _epoch(entry)) is not None and window[0] <= at <= window[1]):
                    continue
                kind = entry.get("type")
                msg = entry.get("message")
                blocks = msg.get("content") if isinstance(msg, dict) else None
                if kind == "assistant":
                    agent["turns"] += 1
                    usage = msg.get("usage") if isinstance(msg, dict) else None
                    tokens = usage.get("output_tokens") if isinstance(usage, dict) else 0
                    agent["output_tokens"] += tokens if isinstance(tokens, int) else 0
                    for b in blocks if isinstance(blocks, list) else []:
                        if is_subagent and isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                            _guidance_lines(b["text"], out["ignored_guidance"])
                        if isinstance(b, dict) and b.get("type") == "tool_use":
                            key = (str(b.get("name")), json.dumps(b.get("input"), sort_keys=True))
                            agent["tool_calls"] += 1
                            out["tool_calls"] += 1
                            if key == last_error:
                                out["retries"] += 1
                            last_error = None
                            uses[str(b.get("id"))] = key
                elif kind == "user":
                    for b in blocks if isinstance(blocks, list) else []:
                        if not (isinstance(b, dict) and b.get("type") == "tool_result"):
                            continue
                        if not b.get("is_error"):
                            continue
                        key = uses.get(str(b.get("tool_use_id")), ("unknown", ""))
                        text = scrub_text(_result_text(b.get("content")))
                        agent["tool_errors"] += 1
                        out["tool_errors"].append(
                            {"agent": path.stem, "tool": key[0], "error": text[:_ERROR_CAP]})
                        if "permission" in text.lower():
                            out["permission_denials"] += 1
                        last_error = key
            except (ValueError, AttributeError, TypeError, RecursionError):  # RecursionError: absurdly deep JSON
                out["unreadable_lines"] += 1
        out["agents"].append(agent)
    return out


def signal_counts(signals: dict | None, *, transcript: bool) -> dict:
    """The transcript signals as counts only, for the run's shadow record: no error text, paths or tool input,
    so a summary of the store can leave the machine without the hand-off folder."""
    record: dict = {"type": "signals", "transcript": transcript and signals is not None}
    if not signals:
        return record
    def count(value) -> int:  # a hand-off may come from an untrusted artifact: anything but an int counts as 0
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    def items(value) -> list:
        return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []

    errors = items(signals.get("tool_errors"))
    by_tool: dict[str, int] = {}
    for e in errors:
        tool = e.get("tool") if isinstance(e.get("tool"), str) else "unknown"
        by_tool[tool] = by_tool.get(tool, 0) + 1
    agents = items(signals.get("agents"))
    record.update(tool_calls=count(signals.get("tool_calls")), tool_errors=len(errors), tool_errors_by_tool=by_tool,
                  retries=count(signals.get("retries")), permission_denials=count(signals.get("permission_denials")),
                  agents=len(agents), turns=sum(count(a.get("turns")) for a in agents),
                  output_tokens=sum(count(a.get("output_tokens")) for a in agents))
    return record


def _write_scrubbed(dest: Path, name: str, text: str) -> None:
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(dest, 0o700)
    target = dest / name
    if target.is_symlink():
        target.unlink()
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        f = os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        raise
    with f:
        os.fchmod(f.fileno(), 0o600)  # the descriptor, not the path: nothing can swap the file in between
        f.write(scrub_text(text).encode("utf-8"))


def copy_scrubbed(paths: Sequence[Path], dest: Path) -> list[str]:
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(dest, 0o700)
    written = []
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        _write_scrubbed(dest, path.name, text)
        written.append(path.name)
    return written


_CODEX_EVENTS = frozenset({"task_started", "task_complete", "user_message", "agent_message"})
_CODEX_IDENTITY = ("creator_user_id", "creator_account_id")


def _entry_time(entry: dict) -> datetime | None:
    """The entry's timestamp, only when it carries a timezone (a naive one cannot be ordered against the others)."""
    try:
        when = datetime.fromisoformat(str(entry.get("timestamp")))
    except ValueError:
        return None
    return when if when.tzinfo is not None else None


def _is_context_result(entry: dict, run_id: str) -> bool:
    """A tool result holding `context`'s JSON for this run: the session that ran the command, not one that quotes the id."""
    payload = entry.get("payload")
    return (isinstance(payload, dict) and str(payload.get("type", "")).endswith("_output")
            and f'"run_id": "{run_id}"' in str(payload.get("output")))


def _first_mention(path: Path, run_id: str) -> tuple[int, datetime] | None:
    """Rank of a session for this run: (0 if it holds context's result else 1, time of the first readable mention)."""
    best = None
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                if run_id not in line:
                    continue
                try:
                    entry = json.loads(line)
                except (ValueError, RecursionError):
                    continue  # a partly written line says nothing reliable
                when = _entry_time(entry) if isinstance(entry, dict) else None
                if when is None:
                    continue
                rank = (0 if _is_context_result(entry, run_id) else 1, when)
                if best is None or rank < best:
                    best = rank
    except OSError:
        return None
    return best


def find_codex_transcript(
    sessions_dir: Path,
    run_id: str,
    *,
    max_age_s: float = 86400,
    now: Callable[[], float] = time.time,
) -> Path | None:
    """The Codex session that ran `context` for this run, else the one that mentioned the id first.

    Later sessions may quote the id (a hand-off pasted into another session), so the newest match would be wrong."""
    try:
        cutoff = now() - max_age_s
        found = []
        for p in sessions_dir.glob("*/*/*/rollout-*.jsonl"):
            try:
                if not p.is_file() or p.is_symlink() or p.stat().st_mtime < cutoff:
                    continue
            except OSError:
                continue
            if (rank := _first_mention(p, run_id)) is not None:
                found.append((rank, p))
    except OSError:
        return None
    return min(found, key=lambda c: c[0])[1] if found else None


def _codex_keep(entry: dict) -> bool:
    payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
    kind = entry.get("type")
    if kind == "session_meta":
        return True
    if kind == "response_item":
        return payload.get("type") != "reasoning"  # the model's reasoning is encrypted noise here
    return kind == "event_msg" and payload.get("type") in _CODEX_EVENTS


def _codex_window(entries: list[dict], started: float) -> tuple[datetime, datetime | None]:
    """Bound the review by surrounding turn starts, with a one-minute lookback if there is no start."""
    run_start = datetime.fromtimestamp(started, UTC)
    turns = [t for e in entries
             if e.get("type") == "event_msg" and isinstance(e.get("payload"), dict)
             and e["payload"].get("type") == "task_started" and (t := _entry_time(e)) is not None]
    start = max((t for t in turns if t <= run_start), default=run_start - timedelta(seconds=60))
    end = min((t for t in turns if t > run_start), default=None)
    return start, end


def copy_codex_scrubbed(path: Path, dest: Path, *, started: float) -> list[str]:
    """Copy the turn that began this review from its Codex session.

    Earlier and later turns can contain unrelated work. Reasoning, token counts
    and account ids are dropped, and every string is scrubbed before it is serialised so that a credential inside
    embedded JSON is seen unescaped."""
    entries = []
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(entry, dict) and _codex_keep(entry):
                    entries.append(entry)
    except OSError:
        return []
    start, end = _codex_window(entries, started)
    kept = []
    for entry in entries:
        if entry.get("type") != "session_meta":
            when = _entry_time(entry)
            if when is None or when < start or (end is not None and when >= end):
                continue
        elif isinstance(entry.get("payload"), dict):
            for key in _CODEX_IDENTITY:
                entry["payload"].pop(key, None)
        kept.append(json.dumps(scrub(entry), ensure_ascii=False))
    _write_scrubbed(dest, path.name, "\n".join(kept) + "\n")
    return [path.name]
