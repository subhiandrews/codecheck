import json
from pathlib import Path

import pytest
from clihelp import call, make_ctx
from fakes import Call, FakeRunner

from codecheck.core.state import FileLock
from codecheck.errors import CodeCheckError
from codecheck.runner import CommandResult
from codecheck.shadow.pull import export_public, import_dir, pull_github
from codecheck.shadow.queue import claim_next
from codecheck.shadow.store import ShadowStore

RID = "abcdef012345"
LEAK_MARKER = "ghp_" + "Q7" * 20


def artifact_dir(root: Path, rid: str = RID) -> Path:
    """What a CI run uploads: its whole shadow store."""
    src = ShadowStore(root)
    src.append(rid, {"type": "run", "skill": "review-pr", "mode": "pr", "pr": "o/r#1", "repo": "o/r", "ts": 5.0})
    src.append(rid, {"type": "finding", "id": "f1", "file": "a.py", "line": 1, "severity": "warning", "inline": True})
    # The store scrubs what it writes, so the artifact's secrets are planted after it, as a hostile upload could.
    with (root / f"{rid}.jsonl").open("a") as fh:
        fh.write(json.dumps({"type": "dropped", "run_id": rid, "detail": {"message": LEAK_MARKER}}) + "\n")
    (root / f"{rid}.diff").write_text(f"diff --git a/a.py b/a.py\n+k = '{LEAK_MARKER}'\n")
    (root / f"{rid}.raw.json").write_text(json.dumps({"reviewers": {"skeptic": LEAK_MARKER}}))
    folder = src.handoff_dir(rid)
    (folder / "handoff.json").write_text(json.dumps({"transcript": True, "signals": None}))
    (folder / "transcript").mkdir()
    (folder / "transcript" / "s1.jsonl").write_text(f'{{"token": "{LEAK_MARKER}"}}\n')
    return root


def plant_escapes(root: Path, outside: Path, rid: str = RID) -> None:
    """Hand-off entries that would copy files from outside the artifact, or nest without limit."""
    outside.mkdir(exist_ok=True)
    (outside / "private.txt").write_text("LOCAL-PRIVATE")
    folder = root / f"{rid}.handoff"
    (folder / "link.txt").symlink_to(outside / "private.txt")
    (folder / "linkdir").symlink_to(outside, target_is_directory=True)
    deep = folder / "a" / "b" / "c"
    deep.mkdir(parents=True)
    (deep / "deep.txt").write_text("too deep")


def test_import_dir_rewrites_through_the_store_and_is_idempotent(tmp_path):
    src = artifact_dir(tmp_path / "art")
    with (src / f"{RID}.jsonl").open("a") as fh:  # a record that claims another run is dropped
        fh.write(json.dumps({"type": "finding", "run_id": "ffffffffffff", "id": "x"}) + "\n")
    (src / "ffffffffffff.jsonl").symlink_to(src / f"{RID}.jsonl")  # symlinks are never followed
    (src / "not-a-run.jsonl").write_text("{}\n")
    plant_escapes(src, tmp_path / "outside")
    dest = ShadowStore(tmp_path / "store")
    assert import_dir(dest, src) == {"runs": 1, "records": 3, "already_present": 0}
    recs = [r for r in dest.read(RID) if r["type"] != "import"]
    assert [r["type"] for r in recs] == ["run", "finding", "dropped"] and recs[0]["ts"] == 5.0
    assert recs[0]["imported"] is True
    assert dest.read_diff(RID) and dest.read_raw(RID) and dest.has_handoff(RID)
    imported = [p for p in dest.root.rglob("*") if p.is_file()]
    assert all(LEAK_MARKER not in p.read_text() for p in imported)  # every file kind is scrubbed on the way in
    assert all("LOCAL-PRIVATE" not in p.read_text() and p.name != "deep.txt" for p in imported)
    assert not (dest.root / f"{RID}.handoff" / "linkdir").exists()
    assert (dest.root / f"{RID}.jsonl").stat().st_mode & 0o777 == 0o600
    assert not (dest.root / "ffffffffffff.jsonl").exists()
    assert import_dir(dest, src) == {"runs": 0, "records": 0, "already_present": 1}
    assert len([r for r in dest.read(RID) if r["type"] != "import"]) == 3


def _hostile(tmp_path, lines: list[str]) -> Path:
    art = tmp_path / "hostile"
    art.mkdir()
    (art / f"{RID}.jsonl").write_text("\n".join(lines) + "\n")
    return art


def test_import_keeps_only_ci_record_types_and_never_queues_a_run(tmp_path):
    rec = {"run_id": RID, "ts": 1.0}
    art = _hostile(tmp_path, [
        json.dumps({**rec, "type": "run", "skill": "review-pr", "mode": "pr", "pr": "o/r#1", "repo_private": False,
                    "ts": 4e9}),  # claims to be from the future, to become the newest run of its PR
        json.dumps({**rec, "type": "pr_state", "pr": "o/r#1", "state": "merged"}),
        json.dumps({**rec, "type": "verdict", "thread_id": "T", "verdict": "valid"}),
        json.dumps({**rec, "type": "outcome", "finding_id": "f1", "resolved": True}),
        json.dumps({**rec, "type": "human_comment", "id": "c1"}),
        json.dumps({**rec, "type": "finding", "id": "f1", "inline": True}),
    ])
    folder = art / f"{RID}.handoff"
    folder.mkdir()
    (folder / "handoff.json").write_text(json.dumps({"transcript": False}))
    dest = ShadowStore(tmp_path / "store", now=lambda: 2e9)
    assert import_dir(dest, art)["records"] == 2
    recs = [r for r in dest.read(RID) if r["type"] != "import"]
    assert [r["type"] for r in recs] == ["run", "finding"] and "repo_private" not in recs[0]
    assert recs[0]["ts"] == 2e9 and recs[1]["ts"] == 1.0
    assert dest.has_handoff(RID) and claim_next(dest, now=10.0)["run"] is None  # imported runs never reach a round


def test_import_keeps_a_record_holding_a_unicode_line_separator(tmp_path):
    store = ShadowStore(tmp_path / "src")
    store.append(RID, {"type": "run", "skill": "review-pr"})
    store.append(RID, {"type": "finding", "id": "f1", "category": "a\u2028b\u0085c"})  # written unescaped
    dest = ShadowStore(tmp_path / "store")
    assert import_dir(dest, store.root)["records"] == 2
    assert [r["category"] for r in dest.read(RID) if r["type"] == "finding"] == ["a\u2028b\u0085c"]


def test_import_refuses_deep_or_non_finite_json(tmp_path):
    deep = "[" * 5000 + "]" * 5000  # past the parser's recursion limit
    value: list = [1]
    for _ in range(40):  # past the import's depth limit, well within the parser's
        value = [value]
    nested = json.dumps({"run_id": RID, "type": "finding", "id": "f2", "x": value})
    art = _hostile(tmp_path, [
        json.dumps({"run_id": RID, "type": "run", "skill": "review-pr"}),
        deep, nested,
        json.dumps({"run_id": RID, "type": ["finding"]}), json.dumps({"run_id": RID, "type": {"a": 1}}),
        json.dumps({"run_id": RID, "type": "decision", "ts": 10**400}),  # too large for a float: still imported
        json.dumps({"run_id": RID, "type": "finding", "id": "f3", "pr": ["o/r#1"]}),
        json.dumps({"run_id": RID, "type": "finding", "id": 7}), json.dumps({"run_id": RID, "type": "run", "repo": {}}),
        json.dumps({"run_id": RID, "type": "decision", "event": None}),  # null names are kept: a local run's pr is null
        '{"run_id": "' + RID + '", "type": "headless_run", "cost_usd": NaN}',
        '{"run_id": "' + RID + '", "type": "headless_run", "cost_usd": 1e999}',
    ])
    (art / f"{RID}.raw.json").write_text(deep)
    dest = ShadowStore(tmp_path / "store")
    assert import_dir(dest, art)["records"] == 3
    assert dest.read_raw(RID) is None


def test_a_partial_import_is_imported_again_and_a_local_run_is_left_alone(tmp_path):
    src = artifact_dir(tmp_path / "art")
    dest = ShadowStore(tmp_path / "store")
    dest.append(RID, {"type": "import", "state": "started"})  # an import that stopped part way
    dest.append(RID, {"type": "run", "skill": "review-pr"})
    (dest.handoff_dir(RID) / "handoff.json").write_text('{"transcr')  # cut off mid-write
    assert import_dir(dest, src)["runs"] == 1
    assert json.loads((dest.root / f"{RID}.handoff" / "handoff.json").read_text())["transcript"] is True
    types = [r["type"] for r in dest.read(RID)]
    assert types.count("run") == 1 and types[0] == "import" and dest.read(RID)[-1]["state"] == "done"
    local = ShadowStore(tmp_path / "local")
    local.append(RID, {"type": "run", "skill": "review-local"})  # recorded here, no import marks: never replaced
    assert import_dir(local, src) == {"runs": 0, "records": 0, "already_present": 1}
    assert len(local.read(RID)) == 1


def test_import_refuses_while_another_pull_holds_the_store(tmp_path):
    dest = ShadowStore(tmp_path / "store")
    dest.root.mkdir(parents=True)
    held = FileLock(dest.root / "pull.lock")
    assert held.acquire()
    with pytest.raises(CodeCheckError, match="another shadow pull"):
        import_dir(dest, artifact_dir(tmp_path / "art"))
    held.release()
    assert import_dir(dest, tmp_path / "art")["runs"] == 1


def test_import_dir_skips_a_symlinked_handoff_folder(tmp_path):
    src = artifact_dir(tmp_path / "art")
    real = src / f"{RID}.handoff"
    real.rename(tmp_path / "elsewhere")
    real.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    dest = ShadowStore(tmp_path / "store")
    import_dir(dest, src)
    assert dest.read(RID) and not dest.has_handoff(RID)


def test_export_public_keeps_ids_labels_and_counts_only(tmp_path):
    store = ShadowStore(tmp_path / "store")
    store.append(RID, {"type": "run", "skill": "review-pr", "mode": "pr", "pr": "o/r#1", "repo": "o/r",
                       "repo_license": "mit", "tool_version": "1.10.0"})
    store.append(RID, {"type": "reviewer_finding", "reviewer": "security", "message": "UNPOSTED-VULN", "kept": False})
    store.append(RID, {"type": "finding", "id": "f1", "file": "a.py", "line": 2, "severity": "warning",
                       "category": "bug", "inline": True, "message": "POSTED-TEXT", "suggestion": "x"})
    store.append(RID, {"type": "dropped", "detail": {"message": "UNPOSTED-VULN"}})
    store.append(RID, {"type": "decision", "event": "COMMENT", "reason": "REASON-TEXT", "incomplete": False})
    store.append(RID, {"type": "verdict", "thread_id": "T", "verdict": "valid", "reasoning": "PRIVATE"})
    store.save_diff(RID, "diff --git a/a.py b/a.py\n")
    out = export_public(store, tmp_path / "public")
    assert out["runs"] == 1 and sorted(p.name for p in (tmp_path / "public").iterdir()) == [f"{RID}.jsonl"]
    text = (tmp_path / "public" / f"{RID}.jsonl").read_text()
    for gone in ("UNPOSTED-VULN", "POSTED-TEXT", "REASON-TEXT", "PRIVATE", "reviewer_finding", "repo_license"):
        assert gone not in text, gone
    back = ShadowStore(tmp_path / "back")
    assert import_dir(back, tmp_path / "public")["records"] == 3  # run, finding, decision
    assert [r["type"] for r in back.read(RID) if r["type"] != "import"] == ["run", "finding", "decision"]


def test_import_dir_refuses_a_missing_directory(tmp_path):
    with pytest.raises(CodeCheckError, match="not a directory"):
        import_dir(ShadowStore(tmp_path / "s"), tmp_path / "nope")


def _artifact(art_id, run, *, name=None, fork=False, expired=False, created="2026-12-01T00:00:00Z", ids=True):
    wf = {"id": run, **({"repository_id": 1, "head_repository_id": 2 if fork else 1} if ids else {})}
    return json.dumps({"id": art_id, "name": name or f"code-check-telemetry-{run}-1", "expired": expired,
                       "created_at": created, "workflow_run": wf})


class Downloader(FakeRunner):
    """`gh run download` writes the artifact into --dir, as the real one does."""

    def __init__(self, listing: str, failing: tuple[str, ...] = ()):
        super().__init__()
        self.on_prefix("gh", "api", stdout=listing)
        self.failing = failing
        self.timeouts: list = []

    def run(self, args, *, input=None, cwd=None, timeout=None, env=None):
        self.timeouts.append(timeout)
        if tuple(args[:3]) != ("gh", "run", "download"):
            return super().run(args, input=input, cwd=cwd, timeout=timeout, env=env)
        self.calls.append(Call(tuple(args), input, cwd, env))
        if args[3] in self.failing:
            return CommandResult(1, "", "HTTP 500")
        artifact_dir(Path(args[args.index("--dir") + 1]), rid=f"{int(args[3]):012d}")
        return CommandResult(0, "", "")


def test_pull_github_skips_forks_expired_malformed_and_already_pulled(tmp_path):
    listing = "\n".join((_artifact(10, 111), _artifact(11, 222, fork=True), _artifact(12, 333, expired=True),
                         _artifact(13, 444, name="code-check-telemetry-x;rm"), _artifact(14, 555, ids=False), "not json",
                         "[1, 2]", "7"))
    shadow = ShadowStore(tmp_path / "store")
    runner = Downloader(listing)
    out = pull_github(runner, shadow, "o/r", cwd=tmp_path)
    assert out["artifacts"] == 1 and out["runs"] == 1
    assert out["skipped"] == {"fork": 2, "expired": 1, "malformed": 1}  # no repository ids counts as a fork
    assert shadow.read("000000000111") and set(runner.timeouts) == {300}
    [download] = [c.argv for c in runner.calls if c.argv[:3] == ("gh", "run", "download")]
    assert download[:-1] == ("gh", "run", "download", "111", "--repo", "o/r", "--name", "code-check-telemetry-111-1",
                             "--dir")
    assert Path(download[-1]).is_absolute()
    again = pull_github(Downloader(listing), shadow, "o/r", cwd=tmp_path)
    assert again["artifacts"] == 0 and again["skipped"]["already_pulled"] == 1
    forks = pull_github(Downloader(listing), shadow, "o/r", cwd=tmp_path, include_forks=True)
    assert forks["artifacts"] == 2 and shadow.read("000000000222") and shadow.read("000000000555")


def test_pull_github_a_failed_download_is_retried_next_time(tmp_path):
    shadow = ShadowStore(tmp_path / "store")
    listing = "\n".join((_artifact(10, 111), _artifact(11, 222)))
    out = pull_github(Downloader(listing, failing=("111",)), shadow, "o/r", cwd=tmp_path)
    assert out["artifacts"] == 1 and out["errors"] == [{"artifact": "code-check-telemetry-111-1", "error": "HTTP 500"}]
    assert shadow.read("000000000222") and not shadow.read("000000000111")
    again = pull_github(Downloader(listing), shadow, "o/r", cwd=tmp_path)
    assert again["artifacts"] == 1 and shadow.read("000000000111")


def test_pull_github_since_and_listing_errors(tmp_path):
    shadow = ShadowStore(tmp_path / "store")
    listing = "\n".join((_artifact(10, 111, created="2020-01-01T00:00:00Z"), _artifact(11, 222, created="garbage"),
                         _artifact(12, 333, created="2030-03-17T00:00:00Z")))
    out = pull_github(Downloader(listing), shadow, "o/r", cwd=tmp_path, since_days=7, now=lambda: 1_900_000_000.0)
    assert out["artifacts"] == 1 and out["skipped"] == {"older": 2} and shadow.read("000000000333")
    failing = FakeRunner().on_prefix("gh", "api", returncode=1, stderr="HTTP 404")
    with pytest.raises(CodeCheckError, match="could not list artifacts"):
        pull_github(failing, shadow, "o/r", cwd=tmp_path)


@pytest.mark.parametrize("repo", ["-o/r", "o", "o/r/x", "o/r --jq x", ""])
def test_pull_github_refuses_a_bad_repo_before_running_gh(tmp_path, repo):
    runner = FakeRunner()
    with pytest.raises(CodeCheckError, match="OWNER/NAME"):
        pull_github(runner, ShadowStore(tmp_path), repo, cwd=tmp_path)
    assert runner.calls == []


def test_cli_pull_dir(tmp_path):
    ctx = make_ctx(tmp_path, tmp_path)
    code, out = call(ctx, "shadow", "pull", "--dir", str(artifact_dir(tmp_path / "art")))
    assert code == 0 and out["runs"] == 1 and ctx.shadow.read(RID)


def test_cli_pull_dir_refuses_repo_only_options(tmp_path):
    ctx = make_ctx(tmp_path, tmp_path)
    art = artifact_dir(tmp_path / "art")
    for extra in (["--since", "3"], ["--include-forks"]):
        code, out = call(ctx, "shadow", "pull", "--dir", str(art), *extra)
        assert code == 1 and "apply to --repo" in out["error"], extra


def test_pull_repo_skips_a_run_that_names_another_repository(tmp_path):
    other = tmp_path / "other"
    artifact_dir(other)
    dest = ShadowStore(tmp_path / "store")
    assert import_dir(dest, other, repo="x/y") == {"runs": 0, "records": 0, "already_present": 0, "other_repository": 1}
    assert not dest.read(RID) and import_dir(dest, other, repo="O/R")["runs"] == 1  # GitHub names ignore case


def test_pull_github_reports_runs_of_another_repository(tmp_path):
    shadow = ShadowStore(tmp_path / "store")
    out = pull_github(Downloader(_artifact(10, 111)), shadow, "x/y", cwd=tmp_path)
    assert out["artifacts"] == 1 and out["runs"] == 0 and out["skipped"] == {"other_repository": 1}


def test_pull_github_reads_a_listing_line_holding_a_unicode_line_separator(tmp_path):
    shadow = ShadowStore(tmp_path / "store")
    art = json.loads(_artifact(10, 111))
    art["note"] = "a\u2028b\u0085c"  # gh prints it unescaped
    out = pull_github(Downloader(json.dumps(art, ensure_ascii=False)), shadow, "o/r", cwd=tmp_path)
    assert out["artifacts"] == 1 and shadow.read("000000000111")


def test_a_local_run_survives_export_and_import(tmp_path):
    store = ShadowStore(tmp_path / "src")
    store.append(RID, {"type": "run", "skill": "review-local", "mode": "local", "repo": None, "pr": None})
    export_public(store, tmp_path / "public")
    for repo in (None, "o/r"):  # a fresh store each time, so the --repo pass reaches the repository check
        dest = ShadowStore(tmp_path / f"store-{repo or 'all'}")
        out = import_dir(dest, tmp_path / "public", repo=repo)
        assert out["runs"] == 1 and "other_repository" not in out
        [run] = [r for r in dest.read(RID) if r["type"] == "run"]
        assert run["skill"] == "review-local" and run["pr"] is None
