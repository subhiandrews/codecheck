# 0063 Scoped local review is opt-in
Status: accepted 2026-11-30
Decision: review-local --from <rev> diffs from merge_base(rev, HEAD); no flag keeps the whole-branch default and scope is never inferred.
Why: Re-reviewing the whole branch after each fix costs tokens and finds old issues; an explicit scope keeps default behaviour exact.
Rejected: --since (git reads a date), inferring scope from the last review.
