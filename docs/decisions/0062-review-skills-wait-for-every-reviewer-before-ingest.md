# 0062 Review skills wait for every reviewer before ingest
Status: accepted 2026-11-28
Decision: The review skills wait until each dispatched reviewer has reported back before running ingest. Reviewer prompts say a hand-back without the findings file is a failed review.
Why: Issue 137: Agent calls return at once, so ingest ran while the slow security reviewer was still working and it was run twice. A skeptic that found nothing handed back without writing the empty list.
Rejected: Making ingest wait or poll for files; a longer retry loop.
