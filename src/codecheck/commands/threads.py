from codecheck.core.state import actionable_threads, unanswered_threads
from codecheck.models import comment_is_ours
from codecheck.runids import check_run_id, new_run_id
from codecheck.shadow.collect import record_thread_findings
from codecheck.shadow.recorder import record_run

NAME = "threads"
HELP = "List actionable review threads (unresolved, not outdated, someone else has the last word)"


def add_arguments(p) -> None:
    p.add_argument("--pr", required=True)
    p.add_argument("--recheck", metavar="RUN_ID",
                   help="read again at the end of that run: what is still unanswered, outdated threads included")


def _reviewers(threads, me: str) -> list[str]:
    """The people to ask again: never us, and never a bot (GraphQL drops the `[bot]` suffix, so `is_bot` decides)."""
    return sorted({c.author for t in threads for c in t.comments
                   if not comment_is_ours(c, me) and not c.is_bot and not c.author.endswith("[bot]")})


def run(args, ctx) -> dict:
    ref = ctx.resolve_ref(args.pr)
    me = ctx.provider.whoami()
    pr = ctx.provider.get_pr(ref)
    all_threads = ctx.provider.list_threads(ref)
    key = f"address-skipped:{ref}"
    recheck = args.recheck is not None
    if recheck:
        threads, run_id = unanswered_threads(all_threads, me, ctx.state.get(key, {})), check_run_id(args.recheck)
    else:
        threads, run_id = actionable_threads(all_threads, me), new_run_id()
        ctx.state.set(key, {t.id: len(t.comments) for t in all_threads if t.is_outdated and not t.is_resolved})
    reviewers = _reviewers(threads, me)
    if ctx.shadow is not None:
        if not recheck:
            ctx.guarded(lambda: record_run(
                ctx.shadow, {"run_id": run_id, "skill": "address-comments", "repo": ref.repo, "pr": str(ref),
                             "head_sha": pr.head_sha, "mode": "pr", "panel": {"members": []}}, "", ctx.config))
        ctx.guarded(lambda: record_thread_findings(ctx.shadow, run_id, str(ref), all_threads, me, ctx.config.review.ci_login))
    return {
        "run_id": run_id, "pr": str(ref), "head_sha": pr.head_sha, "head_ref": pr.head_ref, "reviewers": reviewers,
        "open": sum(not t.is_resolved for t in all_threads),
        "threads": [
            {"id": t.id, "path": t.path, "line": t.line,
             "comments": [{"id": c.id, "author": c.author, "body": c.body, "created_at": c.created_at} for c in t.comments]}
            for t in threads
        ],
    }
