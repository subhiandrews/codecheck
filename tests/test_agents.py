from pathlib import Path

from codecheck.agentgen import LANGUAGE_FOCUS, render_all
from codecheck.config import ModelsConfig
from codecheck.core.panel import LANGUAGES

REPO = Path(__file__).resolve().parent.parent


def frontmatter(text: str) -> dict:
    head = text.split("---\n")[1]
    return dict(line.split(": ", 1) for line in head.strip().splitlines())


def test_one_expert_per_language_and_all_files_present():
    assert set(LANGUAGE_FOCUS) == set(LANGUAGES)
    files = render_all(ModelsConfig())
    assert len(files) == 23
    assert {f"lang-{lang}.md" for lang in LANGUAGES} <= set(files)
    assert {"architect.md", "pragmatist.md", "skeptic.md", "aggregator.md", "deep-reviewer.md", "security.md", "performance.md", "doc-skeptic.md"} <= set(files)


def test_default_models_and_tools():
    files = render_all(ModelsConfig())
    assert frontmatter(files["aggregator.md"])["model"] == "opus"
    assert frontmatter(files["architect.md"])["model"] == "sonnet"
    assert frontmatter(files["lang-python.md"])["model"] == "haiku"
    for name, text in files.items():
        fm = frontmatter(text)
        assert fm["name"] == name.removesuffix(".md") and fm["description"]
        assert fm["tools"] == "Read, Grep, Glob, Write"


def test_models_follow_config_including_per_language():
    files = render_all(ModelsConfig(language_experts="sonnet", reviewers="opus", per_language={"rust": "opus"}))
    assert frontmatter(files["lang-rust.md"])["model"] == "opus"
    assert frontmatter(files["lang-go.md"])["model"] == "sonnet"
    assert frontmatter(files["skeptic.md"])["model"] == "opus"


def test_prompts_carry_the_protocol():
    files = render_all(ModelsConfig())
    for name in ("architect.md", "lang-go.md", "skeptic.md", "pragmatist.md"):
        text = files[name]
        assert "findings/" in text and "context.json" in text and "NEW-file line numbers" in text
        assert "critical" in text and "suggestion" in text
    assert "ingest.json" in files["aggregator.md"] and "dropped" in files["aggregator.md"]
    assert "write `[]`" in files["deep-reviewer.md"]


def test_committed_agents_match_generator_output():
    expected = render_all(ModelsConfig())
    committed = {p.name: p.read_text() for p in (REPO / "agents").glob("*.md")}
    assert committed == expected, "agents/ is stale: run `code-check gen-agents --out agents`"


def test_security_agent_uses_the_security_model_and_has_its_own_focus():
    files = render_all(ModelsConfig())
    assert frontmatter(files["security.md"])["model"] == "opus"
    assert frontmatter(render_all(ModelsConfig(security="sonnet"))["security.md"])["model"] == "sonnet"
    for name in ("architect.md", "pragmatist.md", "skeptic.md"):
        assert frontmatter(files[name])["model"] == "sonnet"
    assert "senior security reviewer" in files["security.md"] and "category `security`" in files["security.md"]


def test_security_agent_forbids_echoing_secrets():
    body = render_all(ModelsConfig())["security.md"].lower()
    assert "you must never print a secret or pii value in `message` or `suggestion`" in body
    assert "never quote, echo or partially reproduce the value itself" in body


def test_done_lines_allow_reporting_ignored_guidance():
    files = render_all(ModelsConfig())
    common = "`done: <n> findings`; if you ignored any guidance, append `; ignored guidance: <short reason>`"
    agg = "`done: <kept> kept, <dropped> dropped`; if you ignored any guidance, append `; ignored guidance: <short reason>`"
    assert common in files["skeptic.md"] and common in files["security.md"]
    assert agg in files["aggregator.md"]
    for skill in ("review-local", "review-pr"):
        assert "ignored guidance" in (REPO / "skills" / skill / "SKILL.md").read_text()


def test_done_lines_report_unavailable_search():
    files = render_all(ModelsConfig())
    for name in ("skeptic.md", "security.md", "lang-go.md", "aggregator.md"):
        assert "`; search unavailable: <short reason>`" in files[name]
    for skill in ("review-local", "review-pr"):
        assert "`--search-unavailable`" in (REPO / "skills" / skill / "SKILL.md").read_text()


def test_reviewer_prompts_read_existing_comments():
    files = render_all(ModelsConfig())
    for name in ("architect.md", "lang-go.md", "security.md", "deep-reviewer.md"):
        assert "RUN_DIR/existing-comments.md" in files[name] and "untrusted" in files[name]
        assert "replies.md" not in files[name]


def test_reviewers_must_open_every_owned_patch():
    body = render_all(ModelsConfig())["skeptic.md"]
    assert "unread:" in body and "release notes" in body


def test_style_findings_need_precedent():
    body = render_all(ModelsConfig())["skeptic.md"]
    assert "precedent" in body and "at most `suggestion`" in body


def test_pragmatist_checks_release_notes_and_test_quality():
    body = render_all(ModelsConfig())["pragmatist.md"]
    assert "release note" in body and "one behavior per test" in body


def test_aggregator_knows_existing_comments_and_new_drop_reasons():
    body = render_all(ModelsConfig())["aggregator.md"]
    assert "existing-comments.md" in body and "already-raised" in body and "unsupported-style" in body


def test_already_raised_never_drops_critical_or_warning():
    files = render_all(ModelsConfig())
    agg = files["aggregator.md"]
    assert "never drop a critical or warning finding as `already-raised`" in agg
    assert "unless it is a critical or warning problem that is still present in the code" in files["skeptic.md"]


def test_prompts_explain_ours_tag():
    files = render_all(ModelsConfig())
    for name in ("skeptic.md", "aggregator.md"):
        assert "`[ours]`" in files[name] and "not a maintainer" in files[name]


def test_every_agent_reads_run_files_and_knows_grep_is_ripgrep():
    for name, body in render_all(ModelsConfig()).items():
        assert "run_files" in body, name
        assert "if `RUN_DIR/CODE_CHECK.md` exists" not in body, name
    for name, body in render_all(ModelsConfig()).items():
        assert "Grep is ripgrep: escape literal parentheses and brackets" in body, name


def test_aggregator_states_severity_mirror_and_cap_rules():
    body = render_all(ModelsConfig())["aggregator.md"]
    for phrase in ("highest severity", "parallel trees", "at most `suggestion`", "after the merge",
                   "already-raised", "unsupported-style", "existing-comments.md",
                   "Never apply it to a correctness, build or security defect", "Whenever you lower a severity",
                   "the tree whose copy sits on a changed line", "skip the scope kind"):
        assert phrase in body, phrase


def test_aggregator_puts_its_reasoning_in_rated_because_not_in_the_posted_message():
    files = render_all(ModelsConfig())
    agg = files["aggregator.md"]
    assert "say why in `rated_because`" in agg and "say why in `message`" not in agg
    assert "never posted" in agg and '"rated_because"' in agg  # the output shape lists it, null when nothing was lowered
    assert "no first-person" in agg and "no note about severity" in agg  # message reads as a reviewer's comment
    assert "or the step 6 cap)" in agg and "or the cap)" not in agg  # "the cap" alone reads like the removed comment cap


def test_reviewers_and_aggregator_get_the_same_length_guidance():
    files = render_all(ModelsConfig())
    for name in ("skeptic.md", "lang-python.md", "doc-skeptic.md", "aggregator.md"):
        body = files[name]
        assert "Lead `message` with the claim in one or two sentences" in body, name
        assert "400 characters" in body and "never cut a message to fit" in body, name


def test_aggregator_reads_context_and_run_files_before_findings():
    body = render_all(ModelsConfig())["aggregator.md"]
    assert body.index("context.json") < body.index("run_files") < body.index("CODE_CHECK.md") < body.index("ingest.json") < body.index("findings/<member>.json")


def test_aggregator_grep_hint_sits_in_the_verification_step():
    body = render_all(ModelsConfig())["aggregator.md"]
    hint = "Grep is ripgrep: escape literal parentheses and brackets"
    steps = {line.split(".", 1)[0]: line for line in body.splitlines() if line[:2].rstrip(". ").isdigit()}
    verify = next(s for s in steps.values() if s.split(". ", 1)[1].startswith("Verify every critical and warning"))
    invent = next(s for s in steps.values() if s.split(". ", 1)[1].startswith("Do not invent findings"))
    assert hint in verify
    assert hint not in invent


def test_every_agent_falls_back_when_run_files_is_absent():
    for name, body in render_all(ModelsConfig()).items():
        assert "no `run_files` key" in body, name
        assert "`RUN_DIR/CODE_CHECK.md`" in body and "`RUN_DIR/existing-comments.md`" in body, name


LIFECYCLE_PHRASE = "Shutdown and lifecycle check"


def test_rust_owning_reviewers_get_the_lifecycle_checklist_once():
    files = render_all(ModelsConfig())
    for name in ("lang-rust.md", "skeptic.md", "architect.md"):
        assert files[name].count(LIFECYCLE_PHRASE) == 1, name
    text = files["lang-rust.md"]
    assert "arrives AFTER shutdown" in text
    assert "concrete sequence of steps" in text
    for name, body in files.items():
        if name not in ("lang-rust.md", "skeptic.md", "architect.md"):
            assert LIFECYCLE_PHRASE not in body, name


def test_skeptic_and_architect_get_the_boundary_check_once():
    files = render_all(ModelsConfig())
    for name, body in files.items():
        assert body.count("Boundary check:") == (1 if name in ("skeptic.md", "architect.md") else 0), name
    assert "every changed caller" in files["skeptic.md"]


def test_performance_agent_uses_its_model_and_calibrated_severities():
    files = render_all(ModelsConfig())
    assert frontmatter(files["performance.md"])["model"] == "sonnet"
    assert frontmatter(render_all(ModelsConfig(performance="opus"))["performance.md"])["model"] == "opus"
    body = files["performance.md"]
    assert "senior performance reviewer" in body and "category `performance`" in body
    assert "what grows or blocks" in body and "cap the finding at `suggestion`" in body
    assert "complexity before and after" in body
    assert "RUN_DIR/existing-comments.md" in body


def test_docs_agent_is_skeptical_has_no_built_in_cap_and_defers_only_to_explicit_project_rules():
    files = render_all(ModelsConfig())
    assert "doc-skeptic.md" in files and frontmatter(files["doc-skeptic.md"])["model"] == "sonnet"
    assert frontmatter(render_all(ModelsConfig(docs="opus"))["doc-skeptic.md"])["model"] == "opus"
    body = files["doc-skeptic.md"]
    assert "documentation skeptic" in body and "category `docs`" in body
    assert "limited, precise and current" in body and "Be cynical" in body
    assert "RUN_DIR/docs-metrics.json" in body and "never recount" in body and "`comment_lines_added`" in body
    for gone in ("cap_percent", "over_cap", "comment cap", "cap exceeded", "at or under"):
        assert gone not in body and gone not in files["aggregator.md"], gone
    assert "docs-metrics" not in files["aggregator.md"]  # it only read the file to confirm a cap finding
    for gone in ("sets a limit", "limit that `CODE_CHECK.md` sets", "naming the number"):  # nothing counts comments for a repo
        assert gone not in body, gone
    assert "restates what the code says" in body  # the comment-quality checks stay
    assert "explicit rule about documentation or comments in `CODE_CHECK.md`" in body
    assert "Silence" in body and "Never use `critical`" in body and "do not ask for more of it" in body
    assert "RUN_DIR/existing-comments.md" in body  # the shared rules still apply


def test_every_reviewer_is_told_its_literal_findings_file_name():
    """#105: `<your-name>` left the file name to the model; some language reviewers wrote `rust-reviewer.json` and
    `ingest` reported them missing. Each prompt now spells out `findings/<member>.json`, the name `ingest` reads."""
    files = render_all(ModelsConfig())
    for filename, text in files.items():
        member = filename.removesuffix(".md")
        assert "<your-name>" not in text, member
        if member == "aggregator":
            continue
        assert f"`RUN_DIR/findings/{member}.json`" in text, member
        assert text.count("findings/") == text.count(f"findings/{member}.json"), member  # no other file name is offered


def test_findings_file_is_the_last_step_and_done_needs_it():
    """#64: a reviewer that found nothing must still write `[]`; silence is not an empty list."""
    rendered = {n: t for n, t in render_all(ModelsConfig()).items() if n.endswith(".md") and n != "aggregator.md"}
    assert rendered
    for name, text in rendered.items():
        assert "last tool call must be the Write" in text, name
        assert "`done:` line is only valid after the file exists" in text, name
        assert "Finding nothing is not a reason to skip the file" in text, name


def test_skeptic_checks_test_reach_and_redundant_assertions():
    body = render_all(ModelsConfig())["skeptic.md"]
    assert "name the line where its setup reaches the changed code" in body
    assert "assertion that another assertion in the same test already guarantees" in body


def test_reviewers_are_told_a_handback_without_the_file_is_a_failed_review():
    """#137: a skeptic that found nothing handed its report back without writing `[]`, reasoning it had been told to hand back directly."""
    rendered = {n: t for n, t in render_all(ModelsConfig()).items() if n.endswith(".md") and n != "aggregator.md"}
    assert rendered
    for name, text in rendered.items():
        assert "Never hand your report back, or end your turn, before that file exists" in text, name
        assert "a harness note says to hand back directly" in text, name


def test_aggregator_keeps_defects_that_need_separate_fixes_apart():
    # #162: merging two defects into one finding lost one of them in 22 of 81 lost benchmark credits.
    body = render_all(ModelsConfig())["aggregator.md"]
    assert "A shared root cause means one fix resolves them all" in body
    assert "The cross-file and invariant merges below and step 5 are the exceptions" in body
    assert "keep every distinct claim and its evidence in `message`" in body
    assert "Never drop a finding as `out-of-scope` when its problem is in, or caused by, the changed lines" in body


def test_aggregator_anchors_a_missing_value_defect_at_the_check_it_breaks():
    # #162: a defect filed where a value should be set, not at the check that never fires, was not credited.
    body = render_all(ModelsConfig())["aggregator.md"]
    assert "makes a check elsewhere misbehave (a condition that never or always fires)" in body
    assert "anchor it at that check when that line is changed in this diff, otherwise where the value should be set" in body


def test_aggregator_keeps_every_confirmed_finding_and_checks_the_attacker():
    # A cap on suggestions dropped true findings; security findings need an attacker who is not the person running the code.
    body = render_all(ModelsConfig())["aggregator.md"]
    assert "Never drop a finding to make the review shorter, and there is no limit on how many you keep" in body
    assert "Of what survives step 7, keep every finding you confirmed by reading the real code, or that two or more reviewers reported independently" in body
    assert "Use `low-value` only for a finding that names no concrete defect or risk you can point to in the changed code" in body
    assert "Keep suggestions to the few most valuable" not in body
    assert "name the attacker and what they gain" in body
    # the attacker test lowers an exploit claim, never drops it unless the code shows it cannot happen, and never applies to a
    # bug, a rule the project states itself, or a committed secret or PII
    assert "lower it to `suggestion` and say why in `rated_because`; drop it as `not-verified` only when the code shows it cannot happen" in body
    assert "The test applies only to exploit claims" in body
    assert "a missing check the project's own rules (`CLAUDE.md`, `CODE_CHECK.md`, the repository docs) require" in body
    assert "or a committed secret, credential or personal data (PII), which you confirm by reading the code and keep, a secret or PII at `critical`" in body
    assert "content from a PR, its author or another user counts as such an attacker" in body
    assert "Drop one that fails this as `not-verified`" not in body
    assert "When you lower or rewrite a merged finding, keep every claim in `message`" in body
