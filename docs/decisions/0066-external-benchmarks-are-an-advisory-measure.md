# 0066 External benchmarks are an advisory measure
Status: accepted 2026-12-01
Decision: codecheck.evals.bench replays a public benchmark's pull requests and hands the findings to that benchmark's own judge. The figures are advisory: no gate reads them, and no benchmark data is committed.
Why: Precision was unmeasured for lack of labels and raters. ReviewBench and code-review-benchmark bring third-party labels, including false positives, and a published judge.
Rejected: Our own judge: it failed calibration (0023, 0032). Gating on a score: public PRs can be in training data, the judge varies, and one review is noise.
Evidence: src/codecheck/evals/bench.py
