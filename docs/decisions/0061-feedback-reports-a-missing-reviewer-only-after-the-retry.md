# 0061 Feedback reports a missing reviewer only after the retry
Status: accepted 2026-11-28
Decision: A findings-missing signal fires when a reviewer is still missing on the second ingest, or at once for a stray file. Signals carry context labels outside the fingerprint and a local-only evidence snapshot.
Why: Issue 137 was filed for a gap the skills' one retry may have fixed, with no skill, attempt or run data, and the run directory was gone. The snapshot outlives cleanup and is never filed.
Rejected: Signalling every first-ingest gap; putting run ids or file names in the issue.
