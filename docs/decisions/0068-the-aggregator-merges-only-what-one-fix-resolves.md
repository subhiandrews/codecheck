# 0068 The aggregator merges only what one fix resolves
Status: accepted 2026-12-02
Decision: The aggregator merges findings only when one fix resolves them all, keeps every claim of a merged finding, and never drops a problem in a changed file's changed lines as out-of-scope. The 0042 pattern, invariant-route and parallel-tree merges stay.
Why: Issue #162: of 81 lost ReviewBench defects, 22 sat in a merged finding credited with another defect, 6 lost their claim in a merge, 4 were dropped as out-of-scope in a changed file.
Rejected: A duplicate_of field: more output, same effect.
