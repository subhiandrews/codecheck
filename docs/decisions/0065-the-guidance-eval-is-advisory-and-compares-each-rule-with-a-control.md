# 0065 The guidance eval is advisory and compares each rule with a control
Status: accepted 2026-12-01
Decision: eval --guidance reviews snippets that ship a CODE_CHECK.md several times, and again without it when the snippet asks for a control. It reports a rate per arm, is never recorded and gates nothing.
Why: Whether reviewers follow a rule was unmeasured. Reviews vary between runs, and a finding the panel raises anyway says nothing about the rule.
Rejected: Rule snippets in eval --live: they lengthen the push gate and one run gives no rate. Gating on the rate: three runs are too few.
Evidence: src/codecheck/evals/guidance.py
