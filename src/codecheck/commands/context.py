import shutil

from codecheck.commands._common import (
    first_line,
    local_key,
    resolve_scope,
    safe_repo,
    scoped_key,
    write_json,
)
from codecheck.config import blind_on, expand_path, model_for, telemetry_on
from codecheck.core.chunk import chunk_files
from codecheck.core.diffmap import parse_diff
from codecheck.core.doccheck import measure
from codecheck.core.existing import collect_existing
from codecheck.core.guidance import CONTEXT_FILE, from_base, from_worktree
from codecheck.core.panel import detect_language, filter_ignored, select_panel
from codecheck.core.precheck import cap_replies, review_activity
from codecheck.core.render import render_existing
from codecheck.core.rounds import changed_lines, count_reviews, last_review_commit
from codecheck.core.routing import route
from codecheck.core.state import ensure_private_dir, local_fingerprint
from codecheck.errors import CodeCheckError
from codecheck.runids import new_run_id
from codecheck.shadow.recorder import record_run
from codecheck.shadow.scrub import scrub_text
from codecheck.vcs.sync import sync_base

NAME = "context"
HELP = "Build the review bundle (diff, per-file patches, panel) for a run"


def add_arguments(p) -> None:
    p.add_argument("--mode", choices=("local", "pr"), required=True)
    p.add_argument("--pr")
    p.add_argument("--security", action="store_true", help="include the security reviewer")
    p.add_argument("--performance", action="store_true", help="include the performance reviewer")
    p.add_argument("--full", action="store_true", help="every reviewer, security and performance included; no routing")
    p.add_argument("--with-replies", action="store_true", help="accepted for compatibility; PR mode always writes existing-comments.md")
    p.add_argument("--from", dest="from_rev", metavar="REV", default=None,
                   help="local mode: review only the changes since REV (a ref, SHA or branch name); without it, the whole branch against the base")
    p.add_argument("--skill", default=None, help="recorded in shadow data")


def run(args, ctx) -> dict:
    run_id = new_run_id()
    ensure_private_dir(expand_path(ctx.config.state_dir))
    run_dir = ctx.run_dir(run_id)
    (run_dir / "findings").mkdir(parents=True)
    try:
        return _build(args, ctx, run_id, run_dir)
    except BaseException:
        shutil.rmtree(run_dir, ignore_errors=True)  # no half-built run without context.json
        raise


SEED_MAX_BYTES = 200_000
SCOPE_FILE = "scope.md"


def _scope_text(scope: dict) -> str:
    named = f"`{scope['from']}`" if scope["ref"] == scope["from"] else f"`{scope['from']}` (read as `{scope['ref']}`)"
    return (f"# Scoped review\n\nThis review covers only the changes since {named} (commit `{scope['merge_base'][:12]}`). "
            "`diff.patch` and the per-file patches hold just those changes; the rest of the branch was reviewed before. "
            "Read the surrounding code under `root` as usual, and report a Critical or Warning problem wherever the change causes it, "
            "including code it did not edit. Report Suggestions only on lines the patches add.\n")


def _seed_existing(run_dir, path: str) -> dict:
    """Copy the file named by `review.seed_comments` into the run as existing-comments.md, scrubbed like real comments.
    An eval uses it to hand a local review the findings of earlier rounds."""
    source = expand_path(path)
    if not source.is_file():
        raise OSError(f"{path} is not a file")
    if source.stat().st_size > SEED_MAX_BYTES:
        raise OSError(f"{path} is larger than {SEED_MAX_BYTES} bytes")
    text = scrub_text(source.read_text(encoding="utf-8"))
    (run_dir / "existing-comments.md").write_text(text, encoding="utf-8")
    return {"seeded": True, "chars": len(text)}


def _round(ctx, reviews, me, local_ref) -> dict:
    """Which review of this PR this is, and the lines changed since our last one (None, with a note, when they cannot be told)."""
    number = count_reviews(reviews, me) + 1
    last = last_review_commit(reviews, me)
    changed = None
    note = None
    if number > 1 and last:
        try:
            changed = changed_lines(ctx.git.diff(f"{last}..{local_ref}"))
        except CodeCheckError:  # a force-pushed-away commit just means no filtering
            note = "the last reviewed commit is not available, so no suggestions are held back"
    return {"number": number, "since": last[:12] or None, "changed": changed, "note": note}


def _build(args, ctx, run_id, run_dir) -> dict:
    cfg = ctx.config
    if args.with_replies and args.mode != "pr":
        raise CodeCheckError("--with-replies requires --mode pr")
    if args.from_rev is not None and args.mode != "local":
        raise CodeCheckError("--from requires --mode local")
    replies = None
    round_info = None
    existing_comments = None
    existing_comments_error = None
    handoff = telemetry_on(cfg)
    blind = args.mode == "pr" and blind_on(cfg)
    meta: dict = {"run_id": run_id, "runtime": "claude", "mode": args.mode, "skill": args.skill or ("review-local" if args.mode == "local" else "review-pr")}

    if args.mode == "local":
        sync = sync_base(ctx.git, cfg.remote, cfg.base_branch)
        merge_base, scope = resolve_scope(ctx, args.from_rev, ctx.git.merge_base(sync.base_ref, "HEAD"))
        diff = ctx.git.local_diff(merge_base)
        head = ctx.git.head_sha()
        root = ctx.git.toplevel()
        meta.update(root=str(root), head_sha=head, pr=None, repo=safe_repo(ctx), title=None, description=None,
                    fingerprint=local_fingerprint(merge_base, head, diff), local_key=scoped_key(local_key(ctx), scope), worktree=False,
                    scope=scope)
        if scope:
            (run_dir / SCOPE_FILE).write_text(_scope_text(scope), encoding="utf-8")
        if cfg.review.seed_comments:
            try:
                existing_comments = _seed_existing(run_dir, cfg.review.seed_comments)
            except (OSError, UnicodeDecodeError) as e:  # a review without the seed beats no review
                existing_comments_error = f"review.seed_comments: {str(e)[:300]}"
    else:
        if not args.pr:
            raise CodeCheckError("--pr is required for --mode pr")
        ref = ctx.resolve_ref(args.pr)
        if safe_repo(ctx) != ref.repo:
            raise CodeCheckError(f"run this from a clone of {ref.repo}")
        pr = ctx.provider.get_pr(ref)
        sync = sync_base(ctx.git, cfg.remote, pr.base_ref)
        refspec, local_ref = ctx.provider.fetch_refspec(ref)
        if not ctx.git.fetch(cfg.remote, refspec):
            raise CodeCheckError(f"could not fetch the head of {ref}")
        diff = ctx.git.diff(f"{sync.base_ref}...{local_ref}")
        try:
            if blind:
                raise _Blind
            threads = ctx.provider.list_threads(ref, reactions=False)
            me = ctx.provider.whoami()
            reviews = ctx.provider.list_reviews(ref)
            act = review_activity(reviews, threads, me)
            round_info = _round(ctx, reviews, me, local_ref)
            existing = collect_existing(threads, act, me=me)
            if existing:
                (run_dir / "existing-comments.md").write_text(render_existing(existing), encoding="utf-8")
                existing_comments = {"threads": len(existing), "comments": sum(len(t.comments) for t in existing),
                                     "new_replies": sum(c.is_new for t in existing for c in t.comments)}
            capped = cap_replies(act.replies)
            if capped:
                replies = {"threads": len({r.thread_id for r in capped}), "comments": len(capped)}
        except _Blind:
            pass  # hand-off runs withhold human comments so the reviewers stay independent of them
        except Exception as e:  # noqa: BLE001 - reviewing without the comments beats not reviewing, whatever the response looked like
            existing_comments_error = str(e)[:300]
        root = expand_path(cfg.state_dir) / "worktrees" / run_id
        root.parent.mkdir(parents=True, exist_ok=True)
        meta.update(root=str(root), head_sha=ctx.git.rev_parse(local_ref), pr=str(ref), repo=ref.repo,
                    title=pr.title, description=(pr.body or "")[:4000], fingerprint=None, local_key=None, worktree=True)

    parsed = parse_diff(diff)
    reviewable = filter_ignored(list(parsed), cfg.review.ignore)
    if not reviewable:
        raise CodeCheckError("no reviewable files; run `code-check precheck` first")
    # read before the worktree exists, so a failure here leaves nothing behind
    # base branch only in PR mode: a PR cannot change the rules it is judged by
    guidance = from_base(ctx.git, sync.base_ref, reviewable) if meta["worktree"] else from_worktree(root, reviewable)
    # CLAUDE.md is background on the repo (conventions, how it is built and tested), read the same way and under the same limits
    project = (from_base(ctx.git, sync.base_ref, reviewable, name=CONTEXT_FILE) if meta["worktree"]
               else from_worktree(root, reviewable, name=CONTEXT_FILE))
    if meta["worktree"]:
        ctx.git.worktree_add(root, local_ref)
    if guidance is not None:
        (run_dir / "CODE_CHECK.md").write_text(guidance.text, encoding="utf-8")
    if project is not None:
        (run_dir / CONTEXT_FILE).write_text(project.text, encoding="utf-8")
    meta["guidance"] = guidance.to_meta() if guidance else None
    meta["project_context"] = project.to_meta() if project else None
    base_warning = " ".join(w for w in (sync.warning, (meta.get("scope") or {}).get("warning")) if w) or None
    meta["run_files"] = [n for n in ("CODE_CHECK.md", CONTEXT_FILE, "existing-comments.md", SCOPE_FILE) if (run_dir / n).is_file()]
    meta["replies"] = replies
    meta["round"] = round_info
    meta["existing_comments"] = existing_comments
    meta["existing_comments_error"] = existing_comments_error
    if handoff:
        meta.update(handoff=True, blind=blind, repo_private=_repo_private(ctx, meta["repo"]) if blind else None,
                    repo_license=_repo_license(ctx, meta["repo"]) if blind else None)
    (run_dir / "diff.patch").write_text(diff, encoding="utf-8")
    files = []
    for idx, path in enumerate(reviewable):
        rel = f"files/{idx:03d}.patch"
        (run_dir / rel).parent.mkdir(exist_ok=True)
        (run_dir / rel).write_text(parsed[path].patch, encoding="utf-8")
        files.append({"path": path, "status": parsed[path].status, "language": detect_language(path, first_line(root, path)),
                      "patch_file": rel, "chars": len(parsed[path].patch)})

    first_lines = {p: first_line(root, p) for p in reviewable}
    deep_cmd = cfg.deep_reviewer.command.split()
    deep_available = bool(cfg.deep_reviewer.enabled and deep_cmd and shutil.which(deep_cmd[0]))
    languages_by_path = {f["path"]: f["language"] for f in files}
    diffs = {p: parsed[p] for p in reviewable}
    full = args.full or cfg.review.full
    if full:
        routing = None
        doc_metrics = measure(diffs, languages_by_path)
        reasons = ("full: every reviewer, routing skipped",)
    else:
        routing = route(diffs, languages_by_path, cfg.review.routing)
        doc_metrics, reasons = routing.doc_metrics, routing.reasons
    panel = select_panel(reviewable, first_lines, deep_enabled=cfg.deep_reviewer.enabled, deep_available=deep_available,
                         security=args.security or cfg.review.security,
                         performance=args.performance or cfg.review.performance or bool(routing and routing.performance),
                         architect=routing.architect if routing else True, docs=bool(routing and routing.docs), full=full)
    languages: dict[str, list[str]] = {}
    for f in files:
        if f["language"]:
            languages.setdefault(f["language"], []).append(f["path"])
    models = {m: model_for(cfg.models, "reviewers") for m in panel.core}
    models |= {f"lang-{lang}": model_for(cfg.models, "language_expert", lang) for lang in panel.languages}
    if panel.security:
        models["security"] = model_for(cfg.models, "security")
    if panel.performance:
        models["performance"] = model_for(cfg.models, "performance")
    if panel.docs:
        models["doc-skeptic"] = model_for(cfg.models, "docs")
        write_json(run_dir / "docs-metrics.json", doc_metrics.to_json())  # read by the docs reviewer, not listed in run_files
    if panel.deep:
        models["deep-reviewer"] = model_for(cfg.models, "deep")
    chunks = chunk_files({f["path"]: f["chars"] for f in files}, max_files=cfg.review.max_files,
                         max_chars=cfg.review.max_chunk_chars)
    meta.update(base_ref=sync.base_ref, base_warning=base_warning, files=files, chunks=chunks, models=models,
                panel={"members": list(panel.members), "languages": languages, "notes": list(panel.notes),
                "routing": list(reasons), "full": full})
    write_json(run_dir / "context.json", meta)
    if ctx.shadow is not None:
        ctx.guarded(record_run, ctx.shadow, meta, diff, cfg)
    out = {"run_id": run_id, "run_dir": str(run_dir), "root": meta["root"], "mode": args.mode,
            "base_ref": sync.base_ref, "base_warning": base_warning, "files": len(files), "chunks": chunks, "panel": meta["panel"],
            "guidance": meta["guidance"], "project_context": meta["project_context"], "run_files": meta["run_files"], "replies": replies, "existing_comments": existing_comments,
            "existing_comments_error": existing_comments_error}
    if handoff:
        out.update(handoff=True, blind=blind)
    return out


class _Blind(Exception):
    pass


def _repo_license(ctx, repo) -> str | None:
    try:
        return ctx.provider.repo_license(repo)
    except Exception:  # noqa: BLE001 - a failed lookup is just unknown
        return None


def _repo_private(ctx, repo) -> bool | None:
    try:
        return ctx.provider.repo_is_private(repo)
    except Exception:  # noqa: BLE001 - a failed lookup is just unknown
        return None
