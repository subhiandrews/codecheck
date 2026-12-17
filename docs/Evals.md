# Evals

code-check reviews pull requests with a panel of LLM reviewers, and a model's output changes from run to run. The evals exist to answer one question: **did a change make the reviews better or worse?** There are four of them. Each answers a different part of that question, and none of them answers all of it, so this page explains what each one measures, how they connect, and how far to trust each number.

The README is the reference for flags and output shapes. The records in `docs/decisions/` say why each piece was built. This page is the map between them.

## The picture

```mermaid
flowchart TD
    reviews["Real reviews<br/>review-pr, review-local<br/>with telemetry = true"] --> handoff["Hand-off folder<br/>findings, raw outputs,<br/>comparison with human comments"]
    handoff -->|"shadow promote<br/>+ a person checks every label"| golden[("Golden cases<br/>tests/golden")]
    handoff --> rounds["Hand-off rounds<br/>an unattended Claude session<br/>fixes what one hand-off exposed"]
    rounds -->|"adds tests, snippets,<br/>golden cases"| golden
    rounds --> snippets[("Snippets<br/>tests/snippets")]

    golden --> replay["eval --replay<br/>stored outputs through the<br/>deterministic pipeline"]
    golden --> calibrate["eval --calibrate<br/>LLM judge vs human labels"]
    snippets --> live["eval --live<br/>the real panel on small<br/>changes, through claude -p"]

    replay --> gates["Gates<br/>pre-commit, CI,<br/>the hand-off merge guard"]
    live --> gates
    live --> history[("docs/eval-history.md<br/>the trend")]
    calibrate --> history

    classDef llm fill:#fff3d6,stroke:#b7791f,color:#000
    classDef cli fill:#e3f2fd,stroke:#1565c0,color:#000
    class live,calibrate,rounds llm
    class replay,gates,handoff cli
```

Orange steps call a model and cost tokens. Blue steps are deterministic and free.

## The four evals

| | `eval --replay` | `eval --live` | `eval --calibrate` | `eval --history` |
|---|---|---|---|---|
| Question | Does the pipeline still turn the same reviewer output into the same posted review? | Does the real panel still find the bugs it should, and stay quiet when it should? | Does the judge model agree with the humans who reviewed real findings? | How are the scores trending? |
| Uses a model | No | Yes | Yes | No |
| Input | `tests/golden` | `tests/snippets` | `tests/golden` labels | `docs/eval-history.jsonl` |
| Cost | Free, seconds | Real tokens, minutes | Real tokens | Free |
| Runs | Every commit, CI, merge guard | New-branch push when review behaviour changed; by hand | By hand | By hand |
| Blocks anything | Yes | Yes, when a model is reachable | Never | Never |
| Follows | The CLI code | The skills and agents | The judge | n/a |

The last row is the one to remember. Only the live eval moves when a reviewer prompt gets better or worse. Replay never calls a model, and calibration measures the judge, not the reviewers.

### Replay: the deterministic half

A golden case freezes one review run: the diff, each reviewer's stored findings, the aggregator's raw output, and what the pipeline posted for it once a person confirmed it. Replay feeds the stored outputs through the same steps as `ingest` and `post`: validation, duplicate merging, anchoring to the diff, the inline cap, the approval policy and rendering. It then compares file, line, category, severity, inline or summary, and the decision, in order.

Because no reviewer runs, replay is exact. It catches a change to the CLI that alters what gets posted. It cannot tell you whether a reviewer prompt is any good. That is why it can run on every commit and in CI without secrets or network.

The repository ships **10 golden cases**. Nine come from real pull requests (Guava, Tokio, Prometheus and Angular) and one, `seed-pipeline`, is hand-built.

### Live: the part that follows the prompts

A snippet is a folder with a `base` and a `change` and a list of the findings a review should produce (`expected`) and should not produce (`must_not_report`). `eval --live` builds a throwaway git repository for each one, runs the real `review-local` flow through `claude -p`, and reads the aggregator's output back.

Reviews vary from run to run, so the matching is tolerant on purpose. A reported finding matches an expected one when the file is equal, the category is one of the accepted names, and the line is within 2 (`TOLERANCE` in `src/codecheck/evals/match.py`). The severity must then be equal. A snippet passes when at least 80% of its expected findings match (`RECALL_BAR`), nothing forbidden is reported, and no Critical appears that matches nothing expected. A run that fails to produce output fails its snippet, so a broken run is never read as a clean review.

Each run is isolated. State, the shadow store and review bookkeeping point into a temporary directory through `CODE_CHECK_` variables, and git's repository-selecting variables are unset, so an eval started from a git hook cannot touch your own repository.

The repository ships **5 snippets**: `clean-code` (which should produce nothing), `docs-only-api`, `off-by-one`, `weaker-access-override` and `rust-shutdown-race`. Four are marked `"calibrated": true`, meaning they were run by hand against a real model and passed every time. The race snippet is not calibrated yet. Each snippet is worth a fifth of the score, so one flaky run moves the headline by 20 points.

### Guidance: does a project rule change the review

`eval --guidance` sits beside the four, like the PR replay below. It reviews the snippets in `tests/guidance-snippets`, each of which ships a `CODE_CHECK.md` rule, several times with the rule and, for a snippet with a control, several times without it. The two rates side by side say whether the rule changed the review. It costs real tokens, is advisory and is never recorded; the "Guidance eval" section of `docs/MAINTAINING.md` has the commands and the snippet format.

### PR replay: does one review find what later rounds found

`python -m codecheck.evals.replay` rebuilds a saved PR, runs one review and scores it against the findings and comments later rounds made; no gate runs it. The commands, scoring and label files are described in the "PR replay" section of `docs/MAINTAINING.md`.

### External benchmarks: how the panel does on other people's labels

`python -m codecheck.evals.bench` turns a public benchmark's pull requests (ReviewBench, code-review-benchmark) into PR replay cases and writes a run's findings in the format the benchmark's own judge reads, then breaks the judged result down by severity and by reviewer role. No gate runs it and its figures are advisory; the "External benchmarks" section of `docs/MAINTAINING.md` has the commands.

### Calibrate: measuring the measuring stick

Matching findings by file, category and line is deterministic but blunt. It misses the right problem reported under another category, and it cannot express a concern about a pattern. A judge model could answer "is this the same issue?" in plain language. A judge is also a model, so it has to be measured before anything relies on it.

`eval --calibrate` asks the judge (`models.judge`, default `opus`) whether each human-labelled finding in the golden set is worth raising for its diff, then compares the answer with what the humans did. `expected` means a person resolved or agreed with it, and `not_expected` means a person disputed it. It reports agreement and Cohen's kappa, and it passes at 80% agreement (`AGREEMENT_BAR` in `src/codecheck/evals/judge.py`) with no unusable answer.

The first real run, on 2026-11-15, **failed**: 14 findings judged, 7 agreed, kappa -0.32. The judge sees only the diff, so it under-credits findings that depend on surrounding code, and it is stricter than the humans in some places and more lenient in others. A human label also reflects what a maintainer chose to do, which is not always the same as whether the finding was right. The conclusion in the design record is that nothing should depend on the judge yet. This is why it is advisory: it never runs in CI, in the gates or in the merge guard.

### History: the trend

Every full `eval --live` or `eval --calibrate` run appends one line to `docs/eval-history.jsonl` (time, commit, branch, models, score, cost) and regenerates `docs/eval-history.md`, which charts each mode with a rolling average. The record is append-only and merges by union, so two branches that each ran an eval keep both lines. Nothing is committed for you: the developer commits both files with their change.

Gates and hand-off rounds pass `--no-record`, because a gate runs after the commit and recording it would only leave the tree dirty. So the chart moves only when someone chooses to measure and commit.

## Where the data comes from

The golden cases are not written by hand. They come from real reviews:

1. With `telemetry = true` (and `shadow.blind = true` for a PR review compared blind with the humans), a review writes a hand-off folder after it posts: the run, every reviewer's findings, what the aggregator dropped, deterministic signals from the session transcript, and the raw outputs needed to replay it.
2. With `shadow.blind = true` a PR-mode run is blind. The reviewers never see the PR's existing comments, so their findings can be compared with what humans said independently. That comparison produces matched findings, findings no human raised, and human comments the review missed.
3. `shadow promote` turns a hand-off into a draft case with automatic labels. A person checks every label and marks the case confirmed, and only then does `--finalize` write it into `tests/golden`. Cases from private or unknown-visibility repositories are refused unless you opt in, because golden cases are committed.

All of it is local and scrubbed of secrets before it is written. The scrub is pattern matching and best effort, so the shadow directory is treated as sensitive.

## How they fit into the workflow

- **On every commit**, `scripts/gates.sh` runs replay. CI runs it too, and so does `handoff-queue check`, the merge guard for unattended rounds, which refuses to pass when replay fails.
- **On the push that creates a new remote branch**, the gate runs replay again and then the live eval, but only when the branch changed a path listed in `scripts/gate-paths.txt` (the agent prompts, the skills, default models and the review pipeline). It skips and never blocks when no model is reachable.
- **In a hand-off round**, an unattended session picks one pending hand-off, writes failing tests first, fixes the cause, may add a snippet and a golden case (labelled `labelled_by: "handoff-round"`), runs replay and the live eval, opens a PR, and merges it when CI is green and the guard says `ok`. The guard runs from the installed plugin, not from the branch under test, so a round cannot change the code that judges it, and it blocks edits to existing golden cases and deleted tests or snippets.

| If you changed | Run |
|---|---|
| `ingest`, `post`, diff anchoring, severity policy, rendering | `eval --replay` (the commit gate does it) |
| Reviewer or aggregator prompts, skills, default models | `eval --live`, then commit the history |
| The judge prompts or the judge model | `eval --calibrate`, then commit the history |
| A golden case | `eval --replay`; `eval --calibrate` if you changed labels |

## Design decisions

- **A deterministic CLI and a thin LLM layer.** Anything that must be exact (parsing, anchoring, dedupe, policy) is Python, and only reviewing is LLM work. That split is what makes replay possible: the exact half can be tested exactly.
- **No live eval in CI.** Runners may have no model access, fork PRs have no secrets, and a flaky required check trains people to bypass checks. The live eval is gated locally on the paths that can change review behaviour, and CI keeps the deterministic backstop.
- **Tolerant matching and a recall bar.** A model that is right 4 times out of 5 is not broken, and an exact-match bar would make the gate noisy enough to be ignored.
- **A judge must be measured first.** The calibration eval was built before anything depended on a judge, and its failing result is why nothing does.
- **Humans label, never the tool.** Automatic labels are drafts, and a golden case needs a person to confirm each one.
- **Isolation by environment.** Evals never touch your own state, shadow store or repository.

## Reading the numbers

- A single live score is noisy. Read the rolling line in `docs/eval-history.md`, and check the models column before crediting a prompt change, since a model swap moves the score too.
- Rerun a failing snippet once before changing it. The README says the same.
- Replay passing says nothing about review quality. It says the pipeline still behaves as it did.
- The calibration score does not follow the reviewers. A flat line there is expected.

## Known limits

- The sets are small: 10 golden cases and 5 snippets. The live score is coarse and the calibration estimate is weak.
- The evals cover the review panel. The `address-comments` flow records its verdicts in shadow mode, but nothing evaluates them.
- No eval scores the reviewers with a judge yet. The pair question ("is this the same issue as that concern?") is the better basis for one, and it needs snippets that carry explicit concerns. See `docs/decisions/0023-the-llm-judge-is-advisory-only.md`.
- The live eval is local, so a contributor who never installs the git hooks never runs it. CI does not backstop that.

## Where to read more

- `README.md`: the "Shadow mode", "Golden cases and replay", "Live snippet eval", "Judge calibration" and "Eval score history" sections, for flags and output.
- `docs/decisions/0007-hand-offs-are-read-from-the-session-transcript.md`, `0009-golden-cases-need-human-confirmed-labels.md` and `0010-replay-gates-every-commit-live-eval-is-manual.md`: hand-off data, the golden set, replay, the live eval and the gates.
- `docs/decisions/0023-the-llm-judge-is-advisory-only.md`: the judge and its first calibration.
- `docs/eval-history.md`: the scores over time.
