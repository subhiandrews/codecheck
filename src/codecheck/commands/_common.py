import json
import re
import sys
from pathlib import Path

from codecheck.core.paths import check_finding_paths, contained, finding_items  # noqa: F401 - re-exported
from codecheck.core.precheck import approved_by, fetch_activity
from codecheck.errors import CodeCheckError, SyncError
from codecheck.vcs.git import Git
from codecheck.vcs.sync import sync_base

_SHA = re.compile(r"[0-9a-fA-F]{7,40}")
_BRANCH = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._-]*")


def read_json(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path: Path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def load_meta(ctx, run_id: str) -> dict:
    path = ctx.run_dir(run_id) / "context.json"
    if not path.exists():
        raise CodeCheckError(f"unknown run {run_id}; run `code-check context` first")
    return read_json(path)


def busy_checkout(ctx, clone: str) -> str | None:
    """Why unattended babysit must not start in `clone` (its process could touch uncommitted work), else None."""
    try:
        dirty = Git(ctx.runner, Path(clone)).is_dirty()
    except CodeCheckError:
        return "the checkout's state could not be read"
    return "checkout has uncommitted changes; babysit will not start in it" if dirty else None


def note_feedback(ctx, kind: str, source: str, *, context: dict | None = None, evidence: dict | None = None, **ids) -> None:
    """Record a feedback signal. It must never change what a command returns, so every failure is swallowed."""
    try:
        from codecheck.commands.feedback import record

        record(ctx, kind, source, ids, context=context, evidence=evidence)
    except Exception as e:  # noqa: BLE001 - best effort by design, like ctx.guarded
        print(f"warning: feedback recording failed: {type(e).__name__}: {e}", file=sys.stderr)


def local_key(ctx) -> str:
    return f"local:{ctx.git.toplevel()}:{ctx.git.current_branch()}"


def resolve_scope(ctx, rev: str | None, default_merge_base: str) -> tuple[str, dict | None]:
    """The merge base a local run diffs from, and the scope record when `--from <rev>` narrows it.

    A SHA, `HEAD~n` or any other expression is used as given. Only a plain branch name (letters, digits, `.`, `_`, `-`)
    goes through `sync_base`, so it means the freshly fetched remote branch and nothing refspec-shaped reaches `git fetch`.
    When that fetch fails (the remote is down, or the name exists only locally) the local ref is used if there is one, and the record carries a `warning`.
    `--from` naming the base itself narrows nothing, so it returns no scope."""
    if rev is None:
        return default_merge_base, None
    git, cfg = ctx.git, ctx.config
    if not rev or rev.startswith("-"):
        raise CodeCheckError(f"--from needs a revision, not {rev!r}")
    ref, warning = rev, None
    if _BRANCH.fullmatch(rev) and rev != "HEAD" and not _SHA.fullmatch(rev):
        try:
            synced = sync_base(git, cfg.remote, rev)
            if synced.fresh or not git.ref_exists(rev):
                ref, warning = synced.base_ref, synced.warning
            else:
                warning = f"fetch of {synced.base_ref} failed; using the local {rev}"
        except SyncError:  # not fetchable (a local-only branch or tag, or the remote is down): the local ref is all there is
            warning = f"could not fetch {cfg.remote}/{rev}; using the local {rev}"
    if not git.ref_exists(ref):
        raise CodeCheckError(f"--from {rev}: no such revision")
    merge_base = git.merge_base(ref, "HEAD")
    if merge_base == default_merge_base:
        return default_merge_base, None
    if not git.is_ancestor(default_merge_base, merge_base):
        raise CodeCheckError(f"--from {rev}: older than where this branch left the base, so it is not a narrower review; leave --from out")
    return merge_base, {"from": rev, "ref": ref, "merge_base": merge_base, "warning": warning}


def scoped_key(key: str, scope: dict | None) -> str:
    """The state key of a local run: a scoped run keeps its own, so it never makes the default review look unchanged."""
    return key if scope is None else f"{key}:from:{scope['merge_base'][:12]}"


def safe_repo(ctx) -> str:
    try:
        return ctx.current_repo()
    except CodeCheckError:
        return ctx.git.cwd.name


def first_line(root: Path, rel: str) -> str:
    target = contained(root, rel)
    if target is None:
        return ""
    try:
        with open(target, encoding="utf-8", errors="replace") as fh:
            return fh.readline().strip()
    except OSError:
        return ""


def pr_activity(ctx, ref, pr, me: str | None = None):
    """Our latest review and replies on our threads, fetched only when they could change the verdict."""
    me = me or ctx.provider.whoami()
    return fetch_activity(pr, ctx.state, me, lambda: ctx.provider.list_reviews(ref),
                          lambda: ctx.provider.list_threads(ref, reactions=False))


def approval_skip(ctx, ref, pr) -> str | None:
    """Why to skip a PR that someone already approved at its current head, else None."""
    who = approved_by(ctx.provider.list_reviews(ref), pr.head_sha)
    return f"already approved by {who}" if who else None
