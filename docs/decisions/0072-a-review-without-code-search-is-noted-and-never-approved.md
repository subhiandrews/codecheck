# 0072 A review without code search is noted and never approved
Status: accepted 2026-12-08
Decision: Reviewers mark a failed search tool on their done line; the skill passes post --search-unavailable. The review says so and is not approved, but counts as reviewed.
Why: Only the session knows whether Grep works. A silent weaker review must not approve.
Rejected: Marking it incomplete: a persistent breakage would re-review every loop iteration. A CLI rg probe: bundled ripgrep makes it wrong.
