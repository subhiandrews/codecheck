import argparse
import json
import os
import re
import stat
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

from codecheck import __version__, commands

REPO = Path(__file__).resolve().parent.parent
SKILLS = sorted((REPO / "skills").glob("*/SKILL.md"))
SUBCOMMANDS = {m.NAME for m in commands.ALL}
CLI_REF = re.compile(r"`code-check (?:--cwd \S+ )?([a-z][a-z-]*)")
NAMESPACED = re.compile(r"code-check:([a-z][a-z-]*)")


def frontmatter_of(path: Path) -> dict:
    return frontmatter(path.read_text())


SPAN = re.compile(r"`(code-check (?:--cwd \S+ )?[a-z][^`]*)`")


def _subparsers(parser):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices
    return {}


def invocation_errors(span: str) -> list[str]:
    """Check one backticked `code-check ...` invocation against the real argparse parser."""
    from codecheck.cli import build_parser

    parser = build_parser()
    tokens = span.split()[1:]
    if tokens[:1] == ["--cwd"]:
        tokens = tokens[2:]
    subs = _subparsers(parser)
    if not tokens or tokens[0] not in subs:
        return [f"unknown subcommand in `{span}`"]
    current = subs[tokens[0]]
    rest = tokens[1:]
    nested = _subparsers(current)
    if nested and rest and rest[0] in nested:
        current, rest = nested[rest[0]], rest[1:]
    known = {opt for a in current._actions for opt in a.option_strings}
    return [f"unknown flag {t} in `{span}`" for t in rest if t.startswith("--") and t not in known]


def frontmatter(text: str) -> dict:
    head = text.split("---\n")[1]
    return {k.strip(): v.strip().strip('"') for k, v in (line.split(":", 1) for line in head.strip().splitlines())}


AGENT_NAMES = {frontmatter_of(p)["name"] for p in (REPO / "agents").glob("*.md")}


ALIASES = {"review-prs": "review-pr", "babysit-prs": "babysit-pr"}  # loop forms that only delegate
WORKING = [p for p in SKILLS if p.parent.name not in ALIASES]


def test_aliases_stay_tiny_and_name_the_skill_they_delegate_to():
    for alias, target in ALIASES.items():
        text = (REPO / f"skills/{alias}/SKILL.md").read_text()
        assert len(text.splitlines()) <= 12 and f"`code-check:{target}`" in text and target in {p.parent.name for p in SKILLS}


def test_exactly_the_seven_skills():
    assert {p.parent.name for p in SKILLS} == {
        "review-local", "review-pr", "review-prs", "address-comments", "babysit-pr", "babysit-prs", "feedback"}


@pytest.mark.parametrize(("caller", "called"), [("address-comments", "review-local"), ("babysit-pr", "address-comments")])
def test_a_calling_skill_skips_the_feedback_hand_off_of_the_skill_it_calls(caller, called):
    """The hand-off now ends the turn, so one from a nested skill would strand its caller's remaining steps."""
    text = (REPO / f"skills/{caller}/SKILL.md").read_text()
    step = next(line for line in text.splitlines() if f"`code-check:{called}`" in line and re.match(r"\d+\. ", line))
    assert "Skip its Feedback section" in step
    assert "Feedback section" not in (REPO / f"codex/skills/{caller}/SKILL.md").read_text()  # Codex has no hand-off


@pytest.mark.parametrize("name", ["review-local", "review-pr", "address-comments", "babysit-pr"])
def test_working_skills_hand_off_to_the_feedback_skill_in_one_line(tmp_path, name):
    text = (REPO / f"skills/{name}/SKILL.md").read_text()
    section = text.split("## Feedback\n\n")[1].strip()
    assert "\n" not in section and "invoke the `code-check:feedback` skill with no argument" in section
    assert "`CODE_CHECK_UNATTENDED` or `CODE_CHECK_HEADLESS`" in section


def test_the_feedback_skill_lists_exactly_the_known_signal_kinds():
    from codecheck.commands.feedback import KINDS

    text = (REPO / "skills/feedback/SKILL.md").read_text()
    kinds = {k for k in re.findall(r"`([a-z]+(?:-[a-z]+)+)`", text.split("## Recording")[1]) if k in KINDS}
    assert kinds == set(KINDS) - {"user-reported"}


def test_feedback_skill_never_runs_unattended_and_only_posts_on_an_explicit_choice():
    text = (REPO / "skills/feedback/SKILL.md").read_text()
    assert "`CODE_CHECK_UNATTENDED` or `CODE_CHECK_HEADLESS`" in text and "Never post without an explicit" in text
    for choice in ("post", "decline", "snooze", "never"):
        assert f"--choice {choice}" in text
    assert '--note "' not in text and "--note -" in text  # the user's words go in on stdin, never inline in the command


def test_feedback_skill_asks_in_the_same_message_as_the_whole_draft():
    """#151: a question dialog held a summary of the draft and could hide the chat text, so consent is a typed reply to the draft."""
    text = (REPO / "skills/feedback/SKILL.md").read_text()
    assert "AskUserQuestion" not in text
    asking = text.split("## Asking about a draft")[1].split("\n## ")[0]
    assert "whole `title` and `body`" in asking and "longer than any backtick run in them" in asking
    first = text.split("## Without an argument")[1].split("\n## ")[0]
    assert first.index("nothing else is left to do") < first.index("`code-check feedback pending --interactive`")  # pending uses up the day
    assert "/loop wake-up" in first
    # The caller wrote its report before this skill's tool calls, so both ways out repeat it in the last reply.
    assert "repeat that skill's final report" in first and "even if it was already written" in first
    assert "above the draft" in first and "when `ask` is false" in first
    assert "say nothing and stop" not in first
    assert "End your turn" in asking and "no tool call after it" in asking
    assert "typed by the user" in asking and "/loop" in asking  # a loop firing or a notification is not consent
    assert "show it again the same way" in asking  # an edited draft is never posted unseen
    for flow in ("## With an argument", "## Without an argument"):
        assert "Asking about a draft" in text.split(flow)[1].split("\n## ")[0]


@pytest.mark.parametrize("path", SKILLS, ids=lambda p: p.parent.name)
def test_skill_frontmatter_is_valid(path):
    fm = frontmatter(path.read_text())
    assert fm["name"] == path.parent.name
    assert 40 <= len(fm["description"]) <= 1024


@pytest.mark.parametrize("path", WORKING, ids=lambda p: p.parent.name)
def test_skill_only_references_real_subcommands_and_agents(path):
    text = path.read_text()
    used = set(CLI_REF.findall(text))
    assert used, "a skill that never calls the CLI cannot be deterministic"
    assert used <= SUBCOMMANDS, f"unknown subcommands: {used - SUBCOMMANDS}"
    known = AGENT_NAMES | {p.parent.name for p in SKILLS}
    assert set(NAMESPACED.findall(text)) <= known
    assert "${CLAUDE_PLUGIN_ROOT}/bin/code-check" in text


def test_review_local_never_posts_and_no_skill_instructs_a_force_push():
    local = (REPO / "skills/review-local/SKILL.md").read_text()
    assert "never post" in local.lower()
    for path in SKILLS:
        text = path.read_text()
        assert "git push --force" not in text and "push -f" not in text and "--force-with-lease" not in text


def test_versions_agree_everywhere():
    version = (REPO / "VERSION").read_text().strip()
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
    plugin = json.loads((REPO / ".claude-plugin/plugin.json").read_text())
    market = json.loads((REPO / ".claude-plugin/marketplace.json").read_text())
    package = json.loads((REPO / "package.json").read_text())
    assert {version, pyproject, __version__, plugin["version"], package["version"],
            market["plugins"][0]["version"]} == {version}


def test_manifests():
    plugin = json.loads((REPO / ".claude-plugin/plugin.json").read_text())
    market = json.loads((REPO / ".claude-plugin/marketplace.json").read_text())
    assert plugin["name"] == "code-check" and plugin["description"]
    assert market["name"] == "code-check" and market["plugins"][0]["name"] == "code-check"
    assert market["plugins"][0]["source"] == "./"


def test_session_start_hook_points_at_an_executable_script():
    hooks = json.loads((REPO / "hooks/hooks.json").read_text())["hooks"]["SessionStart"]
    cmd = hooks[0]["hooks"][0]["command"]
    assert cmd == "${CLAUDE_PLUGIN_ROOT}/hooks/ensure-runtime.sh"
    assert os.access(REPO / "hooks/ensure-runtime.sh", os.X_OK) and os.access(REPO / "bin/code-check", os.X_OK)


@pytest.mark.parametrize("script", ["bin/code-check", "hooks/ensure-runtime.sh", "hooks/common.sh"])
def test_shell_scripts_parse(script):
    assert subprocess.run(["sh", "-n", str(REPO / script)], check=False).returncode == 0


def test_wrapper_runs_the_cli_with_an_overridden_python(tmp_path):
    env = {**os.environ, "CODE_CHECK_PYTHON": sys.executable, "PYTHONPATH": str(REPO / "src")}
    res = subprocess.run([str(REPO / "bin/code-check"), "--version"], env=env, capture_output=True, text=True, check=False)
    assert res.returncode == 0 and res.stdout.strip() == f"code-check {__version__}"


def test_ensure_runtime_is_a_noop_when_current(tmp_path):
    py = tmp_path / "venv/bin/python"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/sh\nexit 0\n")
    py.chmod(py.stat().st_mode | stat.S_IXUSR)
    (tmp_path / "installed-version").write_text((REPO / "VERSION").read_text().strip())
    env = {**os.environ, "CODE_CHECK_HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    res = subprocess.run([str(REPO / "hooks/ensure-runtime.sh")], env=env, capture_output=True, text=True, check=False)
    assert res.returncode == 0 and res.stdout == "" and res.stderr == ""


@pytest.mark.parametrize("path", WORKING, ids=lambda p: p.parent.name)
def test_every_invocation_in_a_skill_uses_real_flags(path):
    spans = SPAN.findall(path.read_text())
    assert spans
    errors = [e for span in spans for e in invocation_errors(span)]
    assert not errors, errors


def test_invocation_check_detects_bogus_references():
    assert invocation_errors("code-check frobnicate --x")
    assert invocation_errors("code-check precheck --mode pr --bogus")
    assert invocation_errors("code-check shadow record-verdict --nope")
    assert not invocation_errors("code-check shadow record-verdict --run <id>")
    assert not invocation_errors("code-check --cwd <WS> commit --message m --paths a")


def test_agent_names_come_from_frontmatter_and_cover_all_languages():
    from codecheck.core.panel import CORE_REVIEWERS, LANGUAGES

    assert {p.stem for p in (REPO / "agents").glob("*.md")} == AGENT_NAMES
    assert {f"lang-{n}" for n in LANGUAGES} <= AGENT_NAMES
    assert len(LANGUAGES) == 15
    assert set(CORE_REVIEWERS) <= AGENT_NAMES and "aggregator" in AGENT_NAMES


# --- bootstrap behaviour, with a stub uv on PATH (no network, no real installs) ---

def _stub_uv(bindir: Path) -> None:
    bindir.mkdir(exist_ok=True)
    uv = bindir / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        'echo "$@" >> "$STUB_LOG"\n'
        'if [ "$1" = venv ]; then\n'
        '  for a; do last="$a"; done\n'
        '  mkdir -p "$last/bin"\n'
        '  printf \'#!/bin/sh\\necho ran "$@"\\n\' > "$last/bin/python"\n'
        '  chmod +x "$last/bin/python"\n'
        'elif [ "$1" = pip ]; then\n'
        '  [ -z "${STUB_SLEEP:-}" ] || sleep "$STUB_SLEEP"\n'
        '  [ -z "${STUB_STEAL_LOCK:-}" ] || printf someone-else > "$STUB_STEAL_LOCK"\n'
        '  [ -z "${STUB_FAIL:-}" ] || exit 1\n'
        "fi\n"
    )
    uv.chmod(0o755)


def _env(tmp_path, **extra):
    env = {k: v for k, v in os.environ.items() if k not in ("CODE_CHECK_PYTHON", "CLAUDE_PLUGIN_DATA")}
    env.update(CODE_CHECK_HOME=str(tmp_path / "data"), PATH=f"{tmp_path / 'bin'}:/usr/bin:/bin",
               STUB_LOG=str(tmp_path / "log"), **extra)
    return env


def test_failed_install_leaves_no_venv_and_is_retried(tmp_path):
    _stub_uv(tmp_path / "bin")
    script = str(REPO / "hooks/ensure-runtime.sh")
    bad = subprocess.run([script], env=_env(tmp_path, STUB_FAIL="1"), capture_output=True, text=True, check=False)
    assert bad.returncode != 0
    data = tmp_path / "data"
    assert not (data / "venv").exists() and not (data / "installed-version").exists()
    assert not (data / ".lock").exists()
    good = subprocess.run([script], env=_env(tmp_path), capture_output=True, text=True, check=False)
    assert good.returncode == 0
    assert (data / "venv/bin/python").exists()
    assert (data / "installed-version").read_text() == (REPO / "VERSION").read_text().strip()


def test_wrapper_bootstraps_itself_and_rebootstraps_after_version_change(tmp_path):
    _stub_uv(tmp_path / "bin")
    env = _env(tmp_path)
    first = subprocess.run([str(REPO / "bin/code-check"), "x"], env=env, capture_output=True, text=True, check=False)
    assert first.returncode == 0 and first.stdout.strip() == "ran -m codecheck x"
    installs = (tmp_path / "log").read_text().count("pip install")
    assert installs == 1
    subprocess.run([str(REPO / "bin/code-check"), "y"], env=env, capture_output=True, text=True, check=False)
    assert (tmp_path / "log").read_text().count("pip install") == 1
    (tmp_path / "data/installed-version").write_text("0.0.0-old")
    subprocess.run([str(REPO / "bin/code-check"), "z"], env=env, capture_output=True, text=True, check=False)
    assert (tmp_path / "log").read_text().count("pip install") == 2


def _make_lock(tmp_path, owner, beat):
    lock = tmp_path / "data/.lock"
    lock.mkdir(parents=True)
    (lock / "owner").write_text(owner)
    (lock / "beat").write_text(str(beat))
    return lock


def test_stale_lock_is_broken(tmp_path):
    _stub_uv(tmp_path / "bin")
    _make_lock(tmp_path, "dead-1", 1_000_000_000)
    res = subprocess.run([str(REPO / "hooks/ensure-runtime.sh")], env=_env(tmp_path), capture_output=True, text=True, check=False)
    assert res.returncode == 0 and (tmp_path / "data/venv/bin/python").exists()


def test_simultaneous_stale_breakers_bootstrap_once(tmp_path):
    _stub_uv(tmp_path / "bin")
    _make_lock(tmp_path, "dead-1", 1_000_000_000)
    env = _env(tmp_path, STUB_SLEEP="1")
    procs = [subprocess.Popen([str(REPO / "hooks/ensure-runtime.sh")], env=env) for _ in range(5)]
    assert [p.wait(timeout=60) for p in procs] == [0] * 5
    assert (tmp_path / "log").read_text().count("pip install") == 1


def _stub_mkdir_losing_the_lock(bindir: Path, times: int) -> None:
    """A mkdir that fails for the lock directory `times` times without creating it: the lock was there when
    mkdir ran and gone by the time the script looked, the race behind the flaky simultaneous-breaker test."""
    bindir.mkdir(exist_ok=True)
    mk = bindir / "mkdir"
    mk.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        '  */.lock)\n'
        '    n=$(cat "$STUB_MKDIR_COUNT" 2>/dev/null || echo 0)\n'
        f'    if [ "$n" -lt {times} ]; then echo $((n + 1)) > "$STUB_MKDIR_COUNT"; exit 1; fi ;;\n'
        "esac\n"
        'exec /bin/mkdir "$@"\n'
    )
    mk.chmod(0o755)


def test_lock_that_vanishes_after_a_failed_mkdir_is_retried(tmp_path):
    _stub_uv(tmp_path / "bin")
    _stub_mkdir_losing_the_lock(tmp_path / "bin", times=2)
    env = _env(tmp_path, STUB_MKDIR_COUNT=str(tmp_path / "mkdir-count"))
    res = subprocess.run([str(REPO / "hooks/ensure-runtime.sh")], env=env, capture_output=True, text=True, timeout=60, check=False)
    assert res.returncode == 0, res.stderr
    assert (tmp_path / "data/venv/bin/python").exists()
    assert (tmp_path / "mkdir-count").read_text().strip() == "2"


def test_lock_that_can_never_be_created_still_fails_fast(tmp_path):
    _stub_uv(tmp_path / "bin")
    _stub_mkdir_losing_the_lock(tmp_path / "bin", times=1000)
    env = _env(tmp_path, STUB_MKDIR_COUNT=str(tmp_path / "mkdir-count"))
    res = subprocess.run([str(REPO / "hooks/ensure-runtime.sh")], env=env, capture_output=True, text=True, timeout=30, check=False)
    assert res.returncode == 1 and "cannot create lock" in res.stderr
    assert not (tmp_path / "data/venv").exists()


def test_live_holder_past_the_stale_threshold_is_not_broken(tmp_path):
    _stub_uv(tmp_path / "bin")
    # install takes ~6s, stale threshold is 3s: the heartbeat must keep the lock alive
    env = _env(tmp_path, STUB_SLEEP="6", CODE_CHECK_LOCK_STALE_SECS="3")
    procs = [subprocess.Popen([str(REPO / "hooks/ensure-runtime.sh")], env=env)]
    time.sleep(1)
    procs.append(subprocess.Popen([str(REPO / "hooks/ensure-runtime.sh")], env=env))
    assert [p.wait(timeout=60) for p in procs] == [0, 0]
    assert (tmp_path / "log").read_text().count("pip install") == 1


def test_failed_rebuild_keeps_the_previous_venv_and_marker(tmp_path):
    _stub_uv(tmp_path / "bin")
    script = str(REPO / "hooks/ensure-runtime.sh")
    assert subprocess.run([script], env=_env(tmp_path), check=False).returncode == 0
    data = tmp_path / "data"
    (data / "installed-version").write_text("0.0.0-old")
    py_before = (data / "venv/bin/python").read_text()
    bad = subprocess.run([script], env=_env(tmp_path, STUB_FAIL="1"), capture_output=True, text=True, check=False)
    assert bad.returncode != 0
    assert (data / "venv/bin/python").read_text() == py_before
    assert (data / "installed-version").read_text() == "0.0.0-old"
    assert not (data / ".lock").exists()
    assert [p.name for p in data.iterdir() if ".new." in p.name or ".old." in p.name] == []


def test_cleanup_does_not_remove_another_owners_lock(tmp_path):
    _stub_uv(tmp_path / "bin")
    # the stub steals the lock mid-install by replacing the owner token
    env = _env(tmp_path, STUB_STEAL_LOCK=str(tmp_path / "data/.lock/owner"))
    res = subprocess.run([str(REPO / "hooks/ensure-runtime.sh")], env=env, capture_output=True, text=True, check=False)
    assert res.returncode != 0 and "lost the install lock" in res.stderr
    assert (tmp_path / "data/.lock/owner").read_text() == "someone-else"
    assert not (tmp_path / "data/venv").exists()


def test_unwritable_data_dir_fails_fast(tmp_path):
    _stub_uv(tmp_path / "bin")
    data = tmp_path / "data"
    data.mkdir()
    data.chmod(0o555)
    try:
        res = subprocess.run([str(REPO / "hooks/ensure-runtime.sh")], env=_env(tmp_path), capture_output=True,
                             text=True, timeout=20, check=False)
    finally:
        data.chmod(0o755)
    assert res.returncode != 0 and "lock" in res.stderr


def test_missing_home_and_data_fails_clearly(tmp_path):
    env = {"PATH": "/usr/bin:/bin"}
    res = subprocess.run([str(REPO / "bin/code-check"), "--version"], env=env, capture_output=True, text=True, check=False)
    assert res.returncode != 0 and "HOME" in res.stderr


def test_concurrent_bootstraps_install_once(tmp_path):
    _stub_uv(tmp_path / "bin")
    env = _env(tmp_path)
    procs = [subprocess.Popen([str(REPO / "hooks/ensure-runtime.sh")], env=env) for _ in range(4)]
    assert [p.wait(timeout=60) for p in procs] == [0, 0, 0, 0]
    assert (tmp_path / "log").read_text().count("pip install") == 1


def _racy_mkdir(bindir: Path, barrier: Path, parties: int) -> None:
    # A mkdir that checks for existence and then creates, treating "already exists" as success (as a
    # create_dir_all-style implementation does). The barrier makes every party pass the check before
    # any of them creates, so the race that is rare on a real machine happens on every run.
    barrier.mkdir()
    shim = bindir / "mkdir"
    shim.write_text(
        "#!/bin/sh\n"
        'for a; do last="$a"; done\n'
        'case "$last" in *.lock|*.lock.break) ;; *) exec /bin/mkdir "$@" ;; esac\n'
        '[ ! -e "$last" ] || { echo "mkdir: $last: File exists" >&2; exit 1; }\n'
        f': > "{barrier}/$$"\n'
        f'while [ "$(ls "{barrier}" | wc -l)" -lt {parties} ]; do sleep 0.05; done\n'
        '/bin/mkdir -p "$last"\n'
    )
    shim.chmod(0o755)


def test_lock_holds_even_when_mkdir_is_not_atomic(tmp_path):
    # Regression: on CI (ubuntu-26.04) four concurrent bootstraps all got past the mkdir lock and
    # three then aborted with "lost the install lock". Ownership must not rely on mkdir being an
    # atomic test-and-set; exactly one process may install and every process must succeed.
    _stub_uv(tmp_path / "bin")
    _racy_mkdir(tmp_path / "bin", tmp_path / "barrier", 4)
    env = _env(tmp_path)
    procs = [subprocess.Popen([str(REPO / "hooks/ensure-runtime.sh")], env=env, stderr=subprocess.PIPE, text=True)
             for _ in range(4)]
    results = [(p.wait(timeout=60), p.stderr.read()) for p in procs]
    assert [rc for rc, _ in results] == [0, 0, 0, 0], results
    assert (tmp_path / "log").read_text().count("pip install") == 1
    assert (tmp_path / "data/venv/bin/python").exists() and not (tmp_path / "data/.lock").exists()


def _wait_for(pred, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.2)
    return False


def test_killed_holder_heartbeat_stops_and_next_run_recovers(tmp_path):
    _stub_uv(tmp_path / "bin")
    env = _env(tmp_path, STUB_SLEEP="40", CODE_CHECK_LOCK_STALE_SECS="3")
    data = tmp_path / "data"
    proc = subprocess.Popen([str(REPO / "hooks/ensure-runtime.sh")], env=env)
    assert _wait_for(lambda: list(data.glob("venv.new.*")) and (data / ".lock/beat").exists())
    proc.kill()
    proc.wait()
    time.sleep(3)  # heartbeat interval is 1s; it must notice the parent is gone
    beat = (data / ".lock/beat").read_text()
    time.sleep(2.5)
    assert (data / ".lock/beat").read_text() == beat, "heartbeat kept a dead holder's lock fresh"
    env2 = _env(tmp_path, CODE_CHECK_LOCK_STALE_SECS="3")
    res = subprocess.run([str(REPO / "hooks/ensure-runtime.sh")], env=env2, capture_output=True, text=True, timeout=60, check=False)
    assert res.returncode == 0 and (data / "venv/bin/python").exists()
    assert list(data.glob("venv.new.*")) == []


def test_dead_break_mutex_does_not_hang_the_waiter(tmp_path):
    _stub_uv(tmp_path / "bin")
    lock = _make_lock(tmp_path, "dead-1", 1_000_000_000)
    (tmp_path / "data/.lock.break").mkdir()  # breaker died before doing anything
    env = _env(tmp_path, CODE_CHECK_LOCK_STALE_SECS="3", CODE_CHECK_BREAK_STALE_SECS="2")
    res = subprocess.run([str(REPO / "hooks/ensure-runtime.sh")], env=env, capture_output=True, text=True, timeout=60, check=False)
    assert res.returncode == 0 and (tmp_path / "data/venv/bin/python").exists()
    assert not lock.exists() and not (tmp_path / "data/.lock.break").exists()


def test_wait_timeout_is_reachable_with_a_wedged_mutex(tmp_path):
    _stub_uv(tmp_path / "bin")
    _make_lock(tmp_path, "dead-1", 1_000_000_000)
    (tmp_path / "data/.lock.break").mkdir()
    env = _env(tmp_path, CODE_CHECK_LOCK_STALE_SECS="1", CODE_CHECK_BREAK_STALE_SECS="1000",
               CODE_CHECK_WAIT_MARGIN_SECS="4")
    res = subprocess.run([str(REPO / "hooks/ensure-runtime.sh")], env=env, capture_output=True, text=True, timeout=120, check=False)
    assert res.returncode != 0 and "timed out" in res.stderr


def test_orphaned_previous_venv_is_restored_when_live_venv_is_missing(tmp_path):
    _stub_uv(tmp_path / "bin")
    data = tmp_path / "data"
    (data / "venv.old.999/bin").mkdir(parents=True)
    (data / "venv.old.999/bin/python").write_text("#!/bin/sh\necho old\n")
    (data / "venv.old.999/bin/python").chmod(0o755)
    env = _env(tmp_path, STUB_FAIL="1")
    assert subprocess.run([str(REPO / "hooks/ensure-runtime.sh")], env=env, capture_output=True, check=False).returncode != 0
    assert "echo old" in (data / "venv/bin/python").read_text()


def test_long_running_commands_carry_bash_timeout_guidance():
    # A foreground Bash call is killed after minutes; a loop iteration or a test-gated push can take longer.
    for skill in ("review-pr", "babysit-pr"):
        text = (REPO / f"skills/{skill}/SKILL.md").read_text()
        assert "run_in_background" in text and "code-check loop --mode" in text
    text = (REPO / "skills/address-comments/SKILL.md").read_text()
    assert "600000" in text and "push --pr" in text
    assert "code-check cleanup --run" in (REPO / "skills/review-local/SKILL.md").read_text()


def test_security_argument_is_documented_and_wired():
    pinned = {"review-local": "independent keywords", "review-pr": "are bare keywords, never PR references"}
    for name, mode in (("review-local", "local"), ("review-pr", "pr")):
        text = (REPO / f"skills/{name}/SKILL.md").read_text()
        lines = [ln for ln in text.splitlines() if f"`code-check context --mode {mode}" in ln]
        assert len(lines) == 1 and "`--security`" in lines[0]
        assert all(invocation_errors(s) == [] for s in SPAN.findall(lines[0]))
        assert "security" in frontmatter(text)["argument-hint"]
        assert pinned[name] in text
        assert "`--performance`" in lines[0] and "performance" in frontmatter(text)["argument-hint"]
        assert "`--full`" in lines[0] and "full" in frontmatter(text)["argument-hint"]
        assert "skips routing" in text and "`panel.routing`" in text
    assert "guidance" in (REPO / "skills/address-comments/SKILL.md").read_text()


def test_address_comments_self_reviews_once_before_push():
    text = (REPO / "skills/address-comments/SKILL.md").read_text()
    assert text.count("`code-check:review-local`") == 1
    assert text.index("`code-check:review-local`") < text.index("7. Run `code-check --cwd <WS> push --pr")
    assert "exactly once" in text and "code-check --cwd <WS> <subcommand>" in text
    codex = (REPO / "codex/skills/address-comments/SKILL.md").read_text()
    assert "$review-local" in codex and "code-check guidance evidence" in codex
    assert "(step 8)" not in text and "(step 8)" not in codex  # review-local renumbers on Codex; name the step by its command
    assert "<pre>" in text and "git -C <WS> diff <pre> HEAD" in text  # the review covers the whole branch: limit it to the fixes


def test_wrapper_exports_the_plugin_root_on_both_paths():
    text = (REPO / "bin/code-check").read_text()
    export = 'export CODE_CHECK_PLUGIN_ROOT="$ROOT"'
    assert text.count(export) == 2
    parts = text.split("exec ")
    assert export in parts[0] and export in parts[1]  # before each exec


def test_wrapper_gives_the_cli_its_plugin_root(tmp_path):
    probe = tmp_path / "py"
    probe.write_text('#!/bin/sh\necho "$CODE_CHECK_PLUGIN_ROOT"\n')
    probe.chmod(0o755)
    env = {**os.environ, "CODE_CHECK_PYTHON": str(probe)}
    res = subprocess.run([str(REPO / "bin/code-check")], env=env, capture_output=True, text=True, check=False)
    assert res.stdout.strip() == str(REPO)


def test_codex_skills_are_generated_and_use_real_cli():
    from codecheck.skillgen import render_codex_skills

    output = REPO / "codex/skills"
    generated = render_codex_skills(REPO / "skills")
    assert {p.relative_to(output).as_posix() for p in output.glob("*/SKILL.md")} == set(generated)
    for relative, expected in generated.items():
        text = (output / relative).read_text()
        assert text == expected
        assert frontmatter(text)["name"] == Path(relative).parent.name
        assert "@CODE_CHECK_BIN@" in text
        assert not re.search(r"CLAUDE_PLUGIN_ROOT|subagent_type|code-check:|AskUserQuestion|Bash tool|run_in_background|/loop", text)
        assert set(CLI_REF.findall(text)) <= SUBCOMMANDS
        assert all(not invocation_errors(span) for span in SPAN.findall(text))
        if relative.startswith("review-"):
            assert text.count("`code-check panel run --run <run_id>`") == 1
            assert "`code-check loop " not in text
            assert "Note `run_id`. If" in text


@pytest.mark.parametrize("name", ["review-pr", "review-local"])
def test_review_skills_redispatch_members_missing_after_ingest(name):
    """#64: a reviewer that wrote no findings file is re-dispatched once, then ingest runs again."""
    text = (REPO / f"skills/{name}/SKILL.md").read_text()
    step = next(line for line in text.splitlines() if line.startswith("4. "))
    assert step.count("`code-check ingest --run <run_id>`") == 2  # once before and once after the retry
    after = step.split("`missing`", 1)[1]
    assert "dispatch each of them once more" in after and "Do not retry a second time" in after
    assert after.index("dispatch each of them once more") < after.index("`code-check ingest --run <run_id>` again")


def test_review_pr_rules_allow_the_feedback_question_they_now_ask():
    text = (REPO / "skills/review-pr/SKILL.md").read_text()
    rules = text.split("## Rules")[1].split("## Feedback")[0]
    assert "feedback" in rules.lower().split("ask no questions")[1].split("\n")[0]


def test_address_comments_merges_base_first_and_owns_ci_fixing():
    for root in ("skills", "codex/skills"):
        text = (REPO / root / "address-comments/SKILL.md").read_text()
        assert "merge --no-edit <base>" in text and "commit --no-edit" in text and "never rebase" in text
        assert text.index("merge --no-edit") < text.index("code-check threads --pr")
        assert "<pre-merge>" in text and "pull --no-rebase" in text  # a failed merge push must not strand the worktree or rebase the merge
        for cmd in ("attempt --pr", "check-log --pr", "rerun-check --pr"):
            assert cmd in text
        babysit = (REPO / root / "babysit-pr/SKILL.md").read_text()
        assert "rerun-check" not in babysit and "check-log" not in babysit


@pytest.mark.parametrize("name", ["review-pr", "review-local"])
def test_review_skills_wait_for_every_reviewer_before_ingest(name):
    """#137: the Agent calls return at once, so a skill that ingests right after dispatch reports a slow reviewer missing and runs it twice."""
    text = (REPO / f"skills/{name}/SKILL.md").read_text()
    dispatch = next(line for line in text.splitlines() if line.startswith("3. "))
    assert "wait until every reviewer you dispatched has reported back" in dispatch and "before step 4" in dispatch
    retry = next(line for line in text.splitlines() if line.startswith("4. "))
    assert retry.index("dispatch each of them once more") < retry.index("wait until they have all reported back") < retry.index("` again.")
    aggregator = next(line for line in text.splitlines() if line.startswith("5. "))
    assert "Wait until it has reported back before step 6." in aggregator
