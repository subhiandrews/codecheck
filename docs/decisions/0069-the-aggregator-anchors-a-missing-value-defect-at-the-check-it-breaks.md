# 0069 The aggregator anchors a missing-value defect at the check it breaks
Status: accepted 2026-12-03
Decision: When a missing or wrong value makes a check elsewhere misbehave, the aggregator anchors the finding at that check when it is in the diff, otherwise where the value should be set, and names the other site.
Why: Issue #162: split out by 0068, such findings kept the anchor where the value was missing and went uncredited (apilix 5 of 8; with this, 8 of 8).
Rejected: Anchoring at the visible failure: the aggregator picked the wrong line.
