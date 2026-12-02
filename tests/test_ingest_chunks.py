"""#167: with more than one chunk, every chunk's reviewers write the same findings file, and the last one used to win."""
import json
from pathlib import Path

import pytest
from clihelp import call, pr_setup, run_pr_context, write_findings

pytestmark = pytest.mark.usefixtures("git_env")


def _finding(line: int) -> dict:
    return {"file": "app.py", "line": line, "severity": "warning", "category": "bug", "message": f"problem {line}"}


def _two_chunks(tmp_path):
    ctx, _provider, pr = pr_setup(tmp_path)
    out = run_pr_context(ctx, pr)
    run_dir = Path(out["run_dir"])
    meta = json.loads((run_dir / "context.json").read_text())
    meta["chunks"] = [["app.py"], ["other.py"]]
    (run_dir / "context.json").write_text(json.dumps(meta))
    return ctx, out["run_id"], run_dir, out["panel"]["members"]


def _lines(run_dir, member) -> list[int]:
    return sorted(f["line"] for f in json.loads((run_dir / "findings" / f"{member}.json").read_text()))


def test_findings_of_every_chunk_reach_the_final_ingest(tmp_path):
    ctx, run_id, run_dir, members = _two_chunks(tmp_path)
    write_findings(run_dir, {m: [_finding(1)] for m in members})
    code, first = call(ctx, "ingest", "--run", run_id, "--chunk", "1")
    assert code == 0 and first == {"chunk": 1, "chunks": 2, "set_aside": members, "missing": []}
    assert not (run_dir / "findings" / f"{members[0]}.json").exists()  # nothing left for the next chunk to overwrite
    write_findings(run_dir, {m: [_finding(2)] for m in members})  # a reviewer that does not combine: the old data loss
    _code, second = call(ctx, "ingest", "--run", run_id, "--chunk", "2")
    assert second["missing"] == []
    _code, ing = call(ctx, "ingest", "--run", run_id)
    assert ing["incomplete"] is False and ing["valid"] == dict.fromkeys(members, 2)
    assert _lines(run_dir, members[0]) == [1, 2]


def test_a_second_final_ingest_does_not_count_a_chunk_twice(tmp_path):
    ctx, run_id, run_dir, members = _two_chunks(tmp_path)
    for chunk in (1, 2):
        write_findings(run_dir, {m: [_finding(chunk)] for m in members})
        call(ctx, "ingest", "--run", run_id, "--chunk", str(chunk))
    call(ctx, "ingest", "--run", run_id)
    _code, again = call(ctx, "ingest", "--run", run_id)
    assert again["incomplete"] is False and again["valid"] == dict.fromkeys(members, 2)


def test_a_last_chunk_that_was_not_set_aside_is_still_merged(tmp_path):
    ctx, run_id, run_dir, members = _two_chunks(tmp_path)
    write_findings(run_dir, {m: [_finding(1)] for m in members})
    call(ctx, "ingest", "--run", run_id, "--chunk", "1")
    write_findings(run_dir, {m: [_finding(2)] for m in members})
    _code, ing = call(ctx, "ingest", "--run", run_id)
    assert ing["incomplete"] is False and _lines(run_dir, members[0]) == [1, 2]
    _code, again = call(ctx, "ingest", "--run", run_id)
    assert again["incomplete"] is False and _lines(run_dir, members[0]) == [1, 2]


def test_chunks_that_were_never_set_aside_make_the_review_incomplete(tmp_path):
    """A skill that skips `--chunk` leaves one file per reviewer, which holds one chunk at best: say so."""
    ctx, run_id, run_dir, members = _two_chunks(tmp_path)
    write_findings(run_dir, {m: [_finding(2)] for m in members})
    for _ in range(2):  # the second ingest must not forget
        _code, ing = call(ctx, "ingest", "--run", run_id)
        assert ing["incomplete"] is True and ing["invalid"][members[0]] == [f"{members[0]}: findings for 1 of 2 chunks"]
    assert _lines(run_dir, members[0]) == [2]


def test_the_codex_panel_combines_chunks_itself_and_is_not_counted(tmp_path):
    ctx, run_id, run_dir, members = _two_chunks(tmp_path)
    meta = json.loads((run_dir / "context.json").read_text())
    (run_dir / "context.json").write_text(json.dumps({**meta, "runtime": "codex"}))
    write_findings(run_dir, {m: [_finding(1), _finding(2)] for m in members})
    _code, ing = call(ctx, "ingest", "--run", run_id)
    assert ing["incomplete"] is False


def test_a_reviewer_with_files_in_one_chunk_only_is_merged_once(tmp_path):
    ctx, run_id, run_dir, members = _two_chunks(tmp_path)
    meta = json.loads((run_dir / "context.json").read_text())
    meta["panel"]["members"] = [*members, "lang-go"]
    meta["panel"]["languages"] = {**meta["panel"].get("languages", {}), "go": ["other.py"]}
    (run_dir / "context.json").write_text(json.dumps(meta))
    for chunk, writers in ((1, members), (2, [*members, "lang-go"])):
        write_findings(run_dir, {m: [_finding(chunk)] for m in writers})
        call(ctx, "ingest", "--run", run_id, "--chunk", str(chunk))
    for _ in range(2):
        _code, ing = call(ctx, "ingest", "--run", run_id)
        assert ing["incomplete"] is False and ing["valid"]["lang-go"] == 1


def test_a_reviewer_silent_in_one_chunk_is_reported_then_makes_the_review_incomplete(tmp_path):
    ctx, run_id, run_dir, members = _two_chunks(tmp_path)
    quiet = members[0]
    write_findings(run_dir, {m: [_finding(1)] for m in members[1:]})
    _code, first = call(ctx, "ingest", "--run", run_id, "--chunk", "1")
    assert first["missing"] == [quiet]
    write_findings(run_dir, {m: [_finding(2)] for m in members})
    call(ctx, "ingest", "--run", run_id, "--chunk", "2")
    _code, ing = call(ctx, "ingest", "--run", run_id)
    assert ing["incomplete"] is True and ing["invalid"][quiet] == [f"{quiet}: findings for 1 of 2 chunks"]
    assert _lines(run_dir, quiet) == [2]  # what it did write is kept


def test_a_retried_reviewer_fills_its_chunk(tmp_path):
    ctx, run_id, run_dir, members = _two_chunks(tmp_path)
    late = members[0]
    write_findings(run_dir, {m: [_finding(1)] for m in members[1:]})
    call(ctx, "ingest", "--run", run_id, "--chunk", "1")
    write_findings(run_dir, {late: [_finding(3)]})
    _code, retried = call(ctx, "ingest", "--run", run_id, "--chunk", "1")
    assert retried["set_aside"] == [late] and retried["missing"] == []
    write_findings(run_dir, {m: [_finding(2)] for m in members})
    call(ctx, "ingest", "--run", run_id, "--chunk", "2")
    _code, ing = call(ctx, "ingest", "--run", run_id)
    assert ing["incomplete"] is False and _lines(run_dir, late) == [2, 3]


def test_a_language_expert_is_expected_only_where_its_files_are(tmp_path):
    ctx, run_id, run_dir, members = _two_chunks(tmp_path)
    meta = json.loads((run_dir / "context.json").read_text())
    meta["panel"]["members"] = [*members, "lang-go"]
    meta["panel"]["languages"] = {**meta["panel"].get("languages", {}), "go": ["other.py"]}
    (run_dir / "context.json").write_text(json.dumps(meta))
    write_findings(run_dir, {m: [] for m in members})
    _code, first = call(ctx, "ingest", "--run", run_id, "--chunk", "1")
    assert first["missing"] == []  # lang-go owns nothing in the first chunk
    write_findings(run_dir, {m: [] for m in [*members, "lang-go"]})
    call(ctx, "ingest", "--run", run_id, "--chunk", "2")
    _code, ing = call(ctx, "ingest", "--run", run_id)
    assert ing["incomplete"] is False and ing["valid"]["lang-go"] == 0


def test_an_unreadable_chunk_file_is_reported_and_the_rest_is_kept(tmp_path):
    ctx, run_id, run_dir, members = _two_chunks(tmp_path)
    broken = members[0]
    write_findings(run_dir, {m: [_finding(1)] for m in members})
    (run_dir / "findings" / f"{broken}.json").write_text("{not json")
    call(ctx, "ingest", "--run", run_id, "--chunk", "1")
    write_findings(run_dir, {m: [_finding(2)] for m in members})
    call(ctx, "ingest", "--run", run_id, "--chunk", "2")
    _code, ing = call(ctx, "ingest", "--run", run_id)
    assert ing["incomplete"] is True and "not valid JSON" in ing["invalid"][broken][0]
    assert _lines(run_dir, broken) == [2]
    assert (run_dir / "findings" / "invalid" / f"{broken}.chunk1.json").exists()


def test_chunk_number_outside_the_plan_is_an_error(tmp_path):
    ctx, run_id, _run_dir, _members = _two_chunks(tmp_path)
    for bad in ("0", "3"):
        code, res = call(ctx, "ingest", "--run", run_id, "--chunk", bad)
        assert code == 1 and "between 1 and 2" in res["error"]


def test_a_symlinked_chunk_folder_is_refused(tmp_path):
    ctx, run_id, run_dir, members = _two_chunks(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (run_dir / "findings" / "chunks").symlink_to(elsewhere)
    write_findings(run_dir, {m: [] for m in members})
    code, res = call(ctx, "ingest", "--run", run_id, "--chunk", "1")
    assert code == 1 and "symlink" in res["error"]
    assert list(elsewhere.iterdir()) == []


def test_a_symlinked_chunk_folder_stops_the_final_ingest_before_it_rewrites_anything(tmp_path):
    ctx, run_id, run_dir, members = _two_chunks(tmp_path)
    write_findings(run_dir, {m: [_finding(1)] for m in members})
    before = (run_dir / "findings" / f"{members[0]}.json").read_text()
    (run_dir / "findings" / "chunks").symlink_to(tmp_path)
    code, res = call(ctx, "ingest", "--run", run_id)
    assert code == 1 and "symlink" in res["error"]
    assert (run_dir / "findings" / f"{members[0]}.json").read_text() == before


def test_an_unreadable_file_is_not_moved_through_a_symlinked_invalid_folder(tmp_path):
    ctx, run_id, run_dir, members = _two_chunks(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (run_dir / "findings" / "invalid").symlink_to(elsewhere)
    write_findings(run_dir, {m: [] for m in members})
    (run_dir / "findings" / f"{members[0]}.json").write_text("{not json")
    _code, ing = call(ctx, "ingest", "--run", run_id)
    assert "not valid JSON" in ing["invalid"][members[0]][0]
    assert list(elsewhere.iterdir()) == []


def test_an_unreadable_file_is_not_moved_through_a_link_inside_the_invalid_folder(tmp_path):
    ctx, run_id, run_dir, members = _two_chunks(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    invalid = run_dir / "findings" / "invalid"
    invalid.mkdir(parents=True)
    (invalid / f"{members[0]}.json").symlink_to(elsewhere)
    write_findings(run_dir, {m: [] for m in members})
    (run_dir / "findings" / f"{members[0]}.json").write_text("{not json")
    _code, ing = call(ctx, "ingest", "--run", run_id)
    assert "not valid JSON" in ing["invalid"][members[0]][0]
    assert list(elsewhere.iterdir()) == []


def test_an_unreadable_file_is_dropped_when_its_quarantine_name_is_a_directory(tmp_path):
    ctx, run_id, run_dir, members = _two_chunks(tmp_path)
    (run_dir / "findings" / "invalid" / f"{members[0]}.json").mkdir(parents=True)
    write_findings(run_dir, {m: [] for m in members})
    (run_dir / "findings" / f"{members[0]}.json").write_text("{not json")
    _code, ing = call(ctx, "ingest", "--run", run_id)
    assert "not valid JSON" in ing["invalid"][members[0]][0]
    assert not (run_dir / "findings" / f"{members[0]}.json").exists()
