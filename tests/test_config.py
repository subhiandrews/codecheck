import pytest

from codecheck.config import load_config, model_for
from codecheck.errors import ConfigError


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_defaults(tmp_path):
    cfg = load_config(tmp_path / "repo", tmp_path / "home", {})
    assert cfg.provider == "auto"
    assert cfg.review.auto_approve is False
    assert cfg.loop.max_prs_per_iteration == 5
    assert cfg.loop.max_review_prs_per_iteration == 3
    assert cfg.models.language_experts == "haiku"
    assert cfg.models.aggregator == "opus"
    assert cfg.deep_reviewer.enabled is False


def test_user_overrides_repo_and_env_overrides_both(tmp_path):
    # Spec section 9: merged in order repo .code-check.toml, then the user file, then the environment.
    home, repo = tmp_path / "home", tmp_path / "repo"
    write(home / ".config/code-check/config.toml", "[review]\nmax_files = 10\nauto_approve = true\n")
    write(repo / ".code-check.toml", "[review]\nmax_files = 20\nmax_inline_comments = 7\n")
    cfg = load_config(repo, home, {})
    assert (cfg.review.max_files, cfg.review.max_inline_comments, cfg.review.auto_approve) == (10, 7, True)
    cfg = load_config(repo, home, {"CODE_CHECK_REVIEW__MAX_FILES": "30", "CODE_CHECK_REVIEW__AUTO_APPROVE": "no"})
    assert (cfg.review.max_files, cfg.review.auto_approve) == (30, False)


@pytest.mark.parametrize("text,key", [
    ("[review]\nauto_approve = true\n", "review.auto_approve"),
    ('state_dir = "/tmp/elsewhere"\n', "state_dir"),
    ('[run_pr]\nbabysit_allowed_tools = ["Bash"]\n', "run_pr"),
    ('[run_pr]\nclaude_bin = "/tmp/evil"\n', "run_pr"),
    ("[shadow]\nenabled = false\n", "shadow"),
    ("[loop]\nreview_forks = true\n", "loop.review_forks"),
    ("[loop]\nmax_babysit_rounds = 99\n", "loop.max_babysit_rounds"),
    ('[address]\ntest_command = "true"\n', "address.test_command"),
    ('[deep_reviewer]\ncommand = "/tmp/evil"\n', "deep_reviewer.command"),
])
def test_repo_file_cannot_set_security_sensitive_keys(tmp_path, text, key):
    write(tmp_path / "repo/.code-check.toml", text)
    with pytest.raises(ConfigError, match=rf"{key}.*repository"):
        load_config(tmp_path / "repo", tmp_path / "home", {})


def test_shadow_handoff_defaults_false_and_env_override(tmp_path):
    assert load_config(tmp_path / "repo", tmp_path / "home", {}).shadow.handoff is False
    cfg = load_config(tmp_path / "repo", tmp_path / "home", {"CODE_CHECK_SHADOW__HANDOFF": "1"})
    assert cfg.shadow.handoff is True
    write(tmp_path / "r2/.code-check.toml", "[shadow]\nhandoff = true\n")
    with pytest.raises(ConfigError, match=r"shadow.*repository"):
        load_config(tmp_path / "r2", tmp_path / "home", {})


def test_user_file_and_env_may_set_security_sensitive_keys(tmp_path):
    home = tmp_path / "home"
    write(home / ".config/code-check/config.toml", '[run_pr]\nreview_allowed_tools = ["Read", "Write"]\n')
    cfg = load_config(tmp_path / "repo", home, {"CODE_CHECK_REVIEW__AUTO_APPROVE": "true"})
    assert cfg.run_pr.review_allowed_tools == ("Read", "Write") and cfg.review.auto_approve is True


@pytest.mark.parametrize("name", ['"opus\\nname: evil"', '"son net"', '"x/y"', '""'])
def test_model_names_are_validated(tmp_path, name):
    write(tmp_path / ".code-check.toml", f"[models]\naggregator = {name}\n")
    with pytest.raises(ConfigError, match="models.aggregator"):
        load_config(tmp_path, tmp_path / "h", {})


def test_per_language_model_names_are_validated_and_normal_names_pass(tmp_path):
    write(tmp_path / ".code-check.toml", '[models]\nreviewers = "claude-sonnet-5-5[1m]"\n[models.per_language]\nrust = "a\\nb"\n')
    with pytest.raises(ConfigError, match="per_language.rust"):
        load_config(tmp_path, tmp_path / "h", {})
    write(tmp_path / ".code-check.toml", '[models]\nreviewers = "claude-sonnet-5-5[1m]"\n')
    assert load_config(tmp_path, tmp_path / "h", {}).models.reviewers == "claude-sonnet-5-5[1m]"


@pytest.mark.parametrize("env,match", [
    ({"CODE_CHECK_RUN_PR__BABYSIT_ALLOWED_TOOLS": "Read,--dangerously-skip-permissions"}, "babysit_allowed_tools"),
    ({"CODE_CHECK_RUN_PR__REVIEW_ALLOWED_TOOLS": "Read, -x"}, "review_allowed_tools"),
    ({"CODE_CHECK_RUN_PR__PERMISSION_MODE": "--yolo"}, "permission_mode"),
    ({"CODE_CHECK_RUN_PR__REVIEW_PROMPT": "--help {ref}"}, "review_prompt"),
])
def test_run_pr_values_that_could_act_as_options_are_rejected(tmp_path, env, match):
    with pytest.raises(ConfigError, match=match):
        load_config(tmp_path, tmp_path / "h", env)


def test_env_coerces_lists_and_ignores_unrelated_vars(tmp_path):
    env = {"CODE_CHECK_LOOP__REPOS": "a/b, c/d", "CODE_CHECK_HOME": "/x", "CODE_CHECK_PYTHON": "/y"}
    cfg = load_config(tmp_path, tmp_path, env)
    assert cfg.loop.repos == ("a/b", "c/d")


def test_unknown_key_in_file_is_an_error(tmp_path):
    write(tmp_path / ".code-check.toml", "[review]\nauto_aprove = true\n")
    with pytest.raises(ConfigError, match="auto_aprove"):
        load_config(tmp_path, tmp_path / "h", {})


def test_wrong_type_in_file_is_an_error(tmp_path):
    write(tmp_path / ".code-check.toml", '[review]\nmax_files = "many"\n')
    with pytest.raises(ConfigError, match="max_files"):
        load_config(tmp_path, tmp_path / "h", {})


def test_invalid_toml_is_a_config_error(tmp_path):
    write(tmp_path / ".code-check.toml", "[review\n")
    with pytest.raises(ConfigError):
        load_config(tmp_path, tmp_path / "h", {})


def test_model_for_per_language_override(tmp_path):
    write(tmp_path / ".code-check.toml", '[models.per_language]\nrust = "sonnet"\n')
    cfg = load_config(tmp_path, tmp_path / "h", {})
    assert model_for(cfg.models, "language_expert", "rust") == "sonnet"
    assert model_for(cfg.models, "language_expert", "go") == "haiku"
    assert model_for(cfg.models, "aggregator") == "opus"
    assert model_for(cfg.models, "reviewers") == "sonnet"


def test_security_defaults(tmp_path):
    cfg = load_config(tmp_path / "repo", tmp_path / "home", {})
    assert cfg.models.security == "opus"
    assert cfg.review.security is False


def test_security_settable_from_repo_file(tmp_path):
    repo = tmp_path / "repo"
    write(repo / ".code-check.toml", '[models]\nsecurity = "sonnet"\n[review]\nsecurity = true\n')
    cfg = load_config(repo, tmp_path / "home", {})
    assert cfg.models.security == "sonnet"
    assert cfg.review.security is True


def test_security_model_name_is_validated(tmp_path):
    home = tmp_path / "home"
    write(home / ".config/code-check/config.toml", '[models]\nsecurity = "bad name!"\n')
    with pytest.raises(ConfigError, match="models.security"):
        load_config(tmp_path / "repo", home, {})


def test_model_for_security():
    from codecheck.config import ModelsConfig
    assert model_for(ModelsConfig(security="sonnet"), "security") == "sonnet"


def test_attribution_defaults(tmp_path):
    cfg = load_config(tmp_path / "repo", tmp_path / "home", {})
    assert cfg.review.attribution is True and cfg.review.label == "code-check"


@pytest.mark.parametrize("text,key", [
    ("[review]\nattribution = false\n", "review.attribution"),
    ('[review]\nlabel = "x"\n', "review.label"),
])
def test_repo_file_cannot_disable_attribution_or_pick_label(tmp_path, text, key):
    write(tmp_path / "repo/.code-check.toml", text)
    with pytest.raises(ConfigError, match=rf"{key}.*repository"):
        load_config(tmp_path / "repo", tmp_path / "home", {})


def test_user_file_may_turn_off_attribution_and_label(tmp_path):
    home = tmp_path / "home"
    write(home / ".config/code-check/config.toml", '[review]\nattribution = false\nlabel = ""\n')
    cfg = load_config(tmp_path / "repo", home, {})
    assert cfg.review.attribution is False and cfg.review.label == ""


@pytest.mark.parametrize("label", ["--foo", "a\nb", "x" * 51, "-x"])
def test_label_names_are_validated(tmp_path, label):
    with pytest.raises(ConfigError, match="review.label"):
        load_config(tmp_path / "repo", tmp_path / "home", {"CODE_CHECK_REVIEW__LABEL": label})


def test_build_context_creates_shadow_store_when_only_handoff_is_on(tmp_path):
    from fakes import FakeProvider, FakeRunner

    from codecheck.cli import build_context

    env = {"CODE_CHECK_SHADOW__ENABLED": "0", "CODE_CHECK_SHADOW__HANDOFF": "1",
           "CODE_CHECK_SHADOW__STORE": str(tmp_path / "s"), "CODE_CHECK_STATE_DIR": str(tmp_path / "st")}
    runner = FakeRunner().on_prefix("git", returncode=1, stderr="not a repo")
    ctx = build_context(tmp_path, env, tmp_path / "home", runner, FakeProvider())
    assert ctx.shadow is not None
    env["CODE_CHECK_SHADOW__HANDOFF"] = "0"
    assert build_context(tmp_path, env, tmp_path / "home", runner, FakeProvider()).shadow is None


def test_login_defaults_to_empty(tmp_path):
    assert load_config(tmp_path / "repo", tmp_path / "home", {}).review.login == ""


def test_repo_file_cannot_set_login(tmp_path):
    write(tmp_path / "repo/.code-check.toml", '[review]\nlogin = "someone"\n')
    with pytest.raises(ConfigError, match=r"review.login.*repository"):
        load_config(tmp_path / "repo", tmp_path / "home", {})


@pytest.mark.parametrize("login", ["octocat", "github-actions[bot]", "a"])
def test_login_accepts_users_and_bots(tmp_path, login):
    cfg = load_config(tmp_path / "repo", tmp_path / "home", {"CODE_CHECK_REVIEW__LOGIN": login})
    assert cfg.review.login == login


@pytest.mark.parametrize("login", ["--foo", "-x", "a b", "a\nb", "x" * 40, "bad[bot]x"])
def test_login_is_validated(tmp_path, login):
    with pytest.raises(ConfigError, match="review.login"):
        load_config(tmp_path / "repo", tmp_path / "home", {"CODE_CHECK_REVIEW__LOGIN": login})


def test_seed_comments_defaults_to_empty_and_is_user_only(tmp_path):
    assert load_config(tmp_path / "repo", tmp_path / "home", {}).review.seed_comments == ""
    write(tmp_path / "repo/.code-check.toml", '[review]\nseed_comments = "/etc/passwd"\n')
    with pytest.raises(ConfigError, match=r"review.seed_comments.*repository"):
        load_config(tmp_path / "repo", tmp_path / "home", {})


def test_seed_comments_accepts_a_home_relative_path_like_state_dir(tmp_path):
    cfg = load_config(tmp_path / "repo", tmp_path / "home", {"CODE_CHECK_REVIEW__SEED_COMMENTS": "~/seed.md"})
    assert cfg.review.seed_comments == "~/seed.md"  # expanded where it is read


@pytest.mark.parametrize("path", ["relative/seed.md", "-x", "~user-less/../x"])
def test_seed_comments_must_be_an_absolute_path(tmp_path, path):
    with pytest.raises(ConfigError, match="review.seed_comments"):
        load_config(tmp_path / "repo", tmp_path / "home", {"CODE_CHECK_REVIEW__SEED_COMMENTS": path})
    ok = load_config(tmp_path / "repo", tmp_path / "home", {"CODE_CHECK_REVIEW__SEED_COMMENTS": "/tmp/seed.md"})
    assert ok.review.seed_comments == "/tmp/seed.md"


def test_an_empty_environment_value_clears_a_seed_set_in_the_user_file(tmp_path):
    write(tmp_path / "home/.config/code-check/config.toml", '[review]\nseed_comments = "/abs/seed.md"\n')
    assert load_config(tmp_path / "repo", tmp_path / "home", {}).review.seed_comments == "/abs/seed.md"
    cleared = load_config(tmp_path / "repo", tmp_path / "home", {"CODE_CHECK_REVIEW__SEED_COMMENTS": ""})
    assert cleared.review.seed_comments == ""


def test_performance_defaults_and_repo_file(tmp_path):
    cfg = load_config(tmp_path / "repo", tmp_path / "home", {})
    assert cfg.models.performance == "sonnet" and cfg.review.performance is False
    repo = tmp_path / "repo2"
    write(repo / ".code-check.toml", '[models]\nperformance = "haiku"\n[review]\nperformance = true\n')
    cfg = load_config(repo, tmp_path / "home", {})
    assert cfg.models.performance == "haiku" and cfg.review.performance is True


def test_performance_model_name_is_validated(tmp_path):
    home = tmp_path / "home"
    write(home / ".config/code-check/config.toml", '[models]\nperformance = "bad name!"\n')
    with pytest.raises(ConfigError, match="models.performance"):
        load_config(tmp_path / "repo", home, {})


def test_model_for_performance():
    from codecheck.config import ModelsConfig
    assert model_for(ModelsConfig(performance="opus"), "performance") == "opus"


def test_routing_full_and_docs_defaults(tmp_path):
    cfg = load_config(tmp_path / "repo", tmp_path / "home", {})
    assert cfg.review.full is False and cfg.models.docs == "sonnet"
    assert cfg.codex_models.docs == "gpt-6.2-sol" and cfg.codex_reasoning.docs == "medium"
    routing = cfg.review.routing
    assert (routing.mode, routing.small_max_lines, routing.small_max_files) == ("auto", 40, 3)
    assert routing.performance_min_score == 3
    assert not hasattr(routing, "max_comment_percent") and not hasattr(routing, "docs_min_comment_lines")
    assert model_for(cfg.models, "docs") == "sonnet"


def test_removed_comment_cap_keys_in_an_old_config_are_ignored_not_errors(tmp_path):
    repo = tmp_path / "repo"
    write(repo / ".code-check.toml", "[review.routing]\nmax_comment_percent = 5\ndocs_min_comment_lines = 2\nsmall_max_lines = 10\n")
    cfg = load_config(repo, tmp_path / "home", {"CODE_CHECK_REVIEW__ROUTING__MAX_COMMENT_PERCENT": "7"})
    assert cfg.review.routing.small_max_lines == 10


def test_routing_is_settable_from_repo_file_and_env(tmp_path):
    repo = tmp_path / "repo"
    write(repo / ".code-check.toml", "[review]\nfull = true\n[review.routing]\nsmall_max_lines = 10\n")
    cfg = load_config(repo, tmp_path / "home", {"CODE_CHECK_REVIEW__ROUTING__MODE": "off"})
    assert cfg.review.full is True and cfg.review.routing.small_max_lines == 10 and cfg.review.routing.mode == "off"


@pytest.mark.parametrize("text, key", [
    ('[review.routing]\nmode = "sometimes"\n', "review.routing.mode"),
    ("[review.routing]\nsmall_max_lines = -1\n", "review.routing.small_max_lines"),
])
def test_routing_values_are_validated(tmp_path, text, key):
    repo = tmp_path / "repo"
    write(repo / ".code-check.toml", text)
    with pytest.raises(ConfigError, match=key):
        load_config(repo, tmp_path / "home", {})


def test_telemetry_is_off_by_default_and_one_switch_turns_it_on(tmp_path):
    from codecheck.config import blind_on, deprecated_keys, telemetry_on

    cfg = load_config(tmp_path / "repo", tmp_path / "home", {})
    assert cfg.telemetry is False and not telemetry_on(cfg) and not blind_on(cfg) and deprecated_keys(cfg) == []
    on = load_config(tmp_path / "repo", tmp_path / "home", {"CODE_CHECK_TELEMETRY": "1"})
    assert telemetry_on(on) and not blind_on(on) and deprecated_keys(on) == []
    write(tmp_path / "home/.config/code-check/config.toml", "telemetry = true\n")
    assert telemetry_on(load_config(tmp_path / "repo", tmp_path / "home", {}))


def test_repo_file_cannot_turn_telemetry_on(tmp_path):
    write(tmp_path / "repo/.code-check.toml", "telemetry = true\n")
    with pytest.raises(ConfigError, match=r"telemetry.*repository"):
        load_config(tmp_path / "repo", tmp_path / "home", {})


def test_blind_needs_telemetry_and_old_shadow_keys_still_work(tmp_path):
    from codecheck.config import blind_on, deprecated_keys, telemetry_on

    load = lambda env: load_config(tmp_path / "repo", tmp_path / "home", env)
    assert not blind_on(load({"CODE_CHECK_SHADOW__BLIND": "1"}))  # blind alone records nothing and blinds nothing
    assert blind_on(load({"CODE_CHECK_SHADOW__BLIND": "1", "CODE_CHECK_TELEMETRY": "1"}))
    old = load({"CODE_CHECK_SHADOW__ENABLED": "1"})
    assert telemetry_on(old) and not blind_on(old) and deprecated_keys(old) == ["shadow.enabled"]
    old = load({"CODE_CHECK_SHADOW__HANDOFF": "1"})
    assert telemetry_on(old) and blind_on(old) and deprecated_keys(old) == ["shadow.handoff"]


def test_build_context_records_nothing_by_default(tmp_path):
    from fakes import FakeProvider, FakeRunner

    from codecheck.cli import build_context

    env = {"CODE_CHECK_SHADOW__STORE": str(tmp_path / "s"), "CODE_CHECK_STATE_DIR": str(tmp_path / "st")}
    runner = FakeRunner().on_prefix("git", returncode=1, stderr="not a repo")
    assert build_context(tmp_path, env, tmp_path / "home", runner, FakeProvider()).shadow is None
    env["CODE_CHECK_TELEMETRY"] = "1"
    assert build_context(tmp_path, env, tmp_path / "home", runner, FakeProvider()).shadow is not None
