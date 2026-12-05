# 0070 The aggregator keeps every finding it confirmed
Status: superseded by 0071 (accepted 2026-12-05)
Decision: The aggregator keeps every finding it confirmed or that two reviewers reported, with no limit. It drops as low-value only a finding that names no concrete defect. A vulnerability needs an attacker other than the person running the code; committed secrets and PII are always kept.
Why: A cap on suggestions dropped true findings. On 24 ReviewBench PRs augmented F1 rose from 0.614 to 0.666 and 0.671 in two judged runs; findings per PR from 8.3 to 10.8 and 10.5.
Rejected: Cutting reviewers: each cut lost 0.04 to 0.06 F1.
