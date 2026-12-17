# Changelog

User-visible changes per release, newest first. Earlier releases: `git log`. The top entry must match `VERSION` (`tests/test_changelog.py`).

## [1.10.0]

### Changed
- **Recording is now off by default.** One switch, `telemetry = true` (user config or `CODE_CHECK_TELEMETRY=1`), turns on everything that was shadow mode and hand-off data; with it off nothing is recorded. `shadow.enabled` and `shadow.handoff` still work for now but are deprecated (`doctor` warns). Telemetry never makes a review blind: blind evaluation runs are the separate maintainer setting `shadow.blind`.

### Added
- `code-check shadow report [--repo] [--since] [--html]`: coverage, what became of posted findings (fixed, acknowledged, disputed, discussed, ignored), agreement rate, cost, tool errors, by version, with no finding text.
- `code-check shadow pull --repo OWNER/NAME | --dir DIR`: imports telemetry that CI uploaded as workflow artifacts (fork PRs skipped unless `--include-forks`), and `shadow export-public`: the records a public repository's artifact may carry (ids, labels and counts, no finding text).
- Each hand-off records tool-call counts as a `signals` record, and `shadow collect` records whether the PR was merged or closed.

## [1.9.12]

### Fixed
- `address-comments` reads the review threads again before it reports, handles what arrived while it worked, and says how many are still open and whether checks are still running.

## [1.9.11]

### Fixed
- On Claude Code, a review whose reviewers could not search the code (for example ripgrep went missing after a Claude Code upgrade) now says so, and is never approved.
- The installer warns when `rg` is not on `PATH`.

## [1.9.10]

### Changed
- The aggregator's attacker test for security findings now lowers an exploit claim that has no outside attacker to a suggestion instead of dropping it, and it no longer applies to bugs or to rules the project's own docs state. This restores true findings the 1.9.9 rule dropped.

## [1.9.9]

### Changed
- The aggregator no longer limits how many suggestions it keeps: it keeps every finding it confirmed in the code (or that two reviewers reported), and drops as low-value only a finding that names no concrete defect.
- A vulnerability is kept only when the attacker is someone other than the person running the code; committed secrets and personal data are always kept.

## [1.9.8]

### Changed
- When a missing or wrong value makes a check elsewhere misbehave, the aggregator anchors the finding at that check (when it is in the diff) and names where the value should be set.

## [1.9.7]

### Added
- `python -m codecheck.evals.bench aggregate` (developer tooling): runs only the aggregator again on a saved run's reviewer findings, so two aggregator prompts can be compared on the same inputs. Costs tokens.

## [1.9.6]

### Changed
- The aggregator merges findings only when one fix resolves them all, keeps every claim of a merged finding, and no longer drops a finding about the changed lines as out of scope.

## [1.9.4]

### Fixed
- A large change reviewed in several chunks no longer loses the findings of its earlier chunks; a reviewer that skipped a chunk makes the review incomplete.

## [1.9.3]

### Added
- `python -m codecheck.evals.bench` (developer tooling): runs the panel on ReviewBench and code-review-benchmark PRs and reports the judged result. Advisory; costs tokens.

### Fixed
- A PR replay no longer runs the hooks or MCP servers configured in the replayed repository: it loads only your own Claude settings.
- A PR replay no longer refuses a large repository because git abbreviated the blob ids of its diff to a different length.

## [1.9.2]

### Added
- `eval --guidance` (developer tooling): reviews small snippets several times with and without their `CODE_CHECK.md` and reports how often each rule changed the review. Advisory; it costs tokens and gates nothing.

## [1.9.1]

### Fixed
- The feedback skill shows the whole draft in the same chat message as its question and waits for your typed reply. Before, a question dialog could ask about a summary while the draft was not on screen (#151).
- Only the outermost skill offers feedback, as its last step, so asking cannot stop a skill that called another one.

## [1.9.0]

### Added
- `review-local --from <rev>` (and `precheck`/`context --mode local --from`) reviews only the changes since `<rev>`: a ref, SHA or branch name. Without it nothing changes. Suggestions outside the changed lines are held back; `address-comments` uses it for its self-review.

## [1.8.2]

### Fixed
- `review-pr` and `review-local` wait for every dispatched reviewer (and the retry and the aggregator) to report back before the next step; the Agent calls return at once, so a slow reviewer was reported missing and run twice.
- Reviewer prompts forbid handing a report back before the findings file exists, even when nothing was found (a skeptic did exactly that, reasoning it was told to hand back directly).

## [1.8.1]

### Changed
- Feedback drafts carry context labels (skill, mode, attempt, platform) and keep a local-only evidence snapshot beside the draft, so a report can be debugged after the run directory is gone. `feedback signal` takes `--context KEY=VALUE`.
- A missing reviewer is reported to feedback only if it is still missing after the skills' one retry; a stray findings file is reported at once. `ingest` output gains `attempt`.

## [1.8.0]

### Changed
- `address-comments` first merges the PR's base branch into its worktree (never a rebase; a non-mechanical conflict stops the run) and pushes it behind the test gate.
- `address-comments` now also fixes failing CI checks, so `babysit-pr` only loops and invokes it.

## [1.7.3]

### Changed
- Guidance learning counts a `preference` verdict like an incorrect one, so a kind of suggestion (never security) you keep declining as taste can become a proposed `CODE_CHECK.md` rule. The golden export is unchanged; `dispute_rate` now counts those findings, so earlier baselines are not comparable.

## [1.7.2]

### Changed
- The skeptic reviewer now names, for each added or changed test, the line where its setup reaches the changed code and any assertion another assertion in the same test already guarantees.

## [1.7.1]

### Changed
- With `shadow.handoff` on, the hand-off lists same-file findings that look like the same concern next to each human comment it could not match.

## [1.7.0]

### Added
- The babysit loop stops after `loop.max_babysit_rounds` (default 5) pushed rounds per PR, and skips a PR that is down to a few Suggestions, leaving it to you.
- `address-comments` declines multi-line Suggestion fixes once a round has happened.

## [1.6.3]

### Fixed
- With `shadow.handoff` on, `cleanup` now writes the run's hand-off when the skill's own `handoff` step was skipped. About a quarter of `review-local` runs had lost their record that way, because `cleanup` deletes the run directory the hand-off is built from.

## [1.6.2]

### Fixed
- `shadow promote --run` on a local review now lists the findings its hand-off kept, so they can be labelled. Before, the draft had none.

## [1.6.1]

### Fixed
- `rerun-check` on GitHub no longer reruns a job that did not fail or time out (passed, cancelled or still running).

## [1.6.0]

### Added
- Consent-gated feedback: the new `feedback` skill files a GitHub issue about code-check only after you read the exact text and choose to post. It asks at most once a day and never when unattended; `/code-check:feedback <text>` reports on demand. Settings: `[feedback]` (user config only).

## [1.5.4]

### Added
- `babysit-pr` reruns a failing check it judges unrelated or flaky, once, so a PR is not left red for a merge rule that needs green CI. New command `rerun-check` (GitHub reruns that check's job, GitLab retries the job); a refused rerun is reported, not retried (#111).

## [1.5.3]

### Fixed
- An unattended `babysit-pr` run no longer stops at "worktree has local commits not in the PR head" because another clone of the repository left its address worktree behind: the worktree is now named per clone. Worktrees left under the old name (`addr-<repo>-<n>`) are not reused; remove them by hand (#106).
- A check that ran for two events (pull_request and push) is listed once in `checks` and counted once by `list-work`, so it no longer spends two of the three CI attempts (#106).
- `babysit-pr` no longer stops when `address-comments` has nothing to address, so a PR with only a failing check is still worked on (#106).
- `address-comments` now names failing checks in its report (#106).

## [1.5.2]

### Fixed
- Reviewers now write findings to their own named file, so language reviewers no longer lose findings to a misnamed file (#105).

### Added
- `ingest` lists `stray` findings files that belong to no panel member, so a misnamed file is visible.

## [1.5.1]

### Added
- `guidance evidence` prints `stats`: findings by outcome (confirmed, disputed, replied, no signal) and the dispute rate, overall and per category, as a baseline for judging a learned rule.

## [1.5.0]

### Added
- `threads` (the start of `address-comments`) records the code-check findings it sees in a PR's threads, including those a CI review posted as `review.ci_login` (new, user config only). Your verdicts on them now count as `guidance evidence` for your own repositories.

## [1.4.7]

### Changed
- `guidance evidence` now gives a `reason` when there is nothing to propose, for example when no `review-pr` run of the repository is recorded (local reviews and address-comments runs carry no evidence).

## [1.4.6]

### Changed
- `address-comments` (and `babysit-pr`) now runs `review-local` once on its fixes before pushing, fixes the valid findings in the same push and reports how many it fixed.

## [1.4.5]

### Added
- `review.seed_comments` (user config only): a file of earlier findings that a local review is shown, so an eval can replay a later round of a PR.

### Fixed
- In CI (`github-actions[bot]`), later review rounds now see their own earlier findings and replies.
- In CI, a finding already posted inline is no longer posted again.
- In CI, a PR the bot opened itself is no longer reviewed.

## [1.4.4]

### Changed
- When one rule is broken in several unlike places (a secret reaching output through a URL, a message and a header), reviewers report it once with every route, and `address-comments` fixes it at one boundary with a test through each route.
- From the third review of a PR, `review-pr` posts new Suggestions only on lines changed since its last review; Critical and Warning findings are still posted anywhere. Set `review.quiet_after_round = 0` to turn this off.
- `address-comments` declines suggestions whose fix adds its own logic or state unless the change is one line, so a fix gives the next review less to find.

### Fixed
- PR replay scoring credits a route a finding names by a short path, such as `plugin.py:41`.

## [1.4.3]

### Changed
- Reviewers report a repeatable problem once, naming every place it occurs, and `address-comments` checks that a fix covers the whole failure and adds no new gap of its own.

### Added
- Maintainer tooling to replay a real PR through the review flow and score the findings against what people and later review rounds found (`python -m codecheck.evals.replay`; see `docs/MAINTAINING.md`).

## [1.4.2]

### Fixed
- A failed `post` now shows GitHub's error message, not just "Unprocessable Entity (HTTP 422)".

## [1.4.1]

### Added
- `review-pr` can propose `CODE_CHECK.md` improvements learned from past reviews as a patch file for a separate PR. Off by default (`review.learn_guidance`, user config only).

## [1.4.0]

### Changed
- The loops find the clones at or directly under the directory you run from, so `~/opensource` works as well as `~/opensource/tokio`.
- `babysit-pr` with no argument now works on your open PRs in those clones instead of searching all your PRs on the host, and skips a clone with uncommitted changes.
- `review-pr` with no argument reviews the open PRs of the repository, newest first, three per run; a PR already reviewed waits for a new commit.
- Reviewers, `address-comments` and `babysit-pr` also read the repository's `CLAUDE.md`.

### Added
- New `review-prs` and `babysit-prs` skills: the loop forms of `review-pr` and `babysit-pr`.
- `review-local` can propose improvements to `CODE_CHECK.md` from what past reviews learned: findings you disputed in several PRs and human comments the panel missed. Off by default (`review.learn_guidance` in your user config); it writes the working tree only and never commits. New command `guidance evidence|apply`.

## [1.3.0]

### Added
- In a monorepo, a `CODE_CHECK.md` in a directory above a changed file is read as well as the root one, and applies only to files under that directory. `guidance` in the `context` and `workspace` output now lists the `files` read and any `skipped` for lack of room.
- The credit line in a posted review now names the code-check version that made it, for example `Reviewed with code-check v1.3.0 · Apache-2.0`.

## [1.2.3]

### Changed
- The performance reviewer is routed for what its prompt asks it to check: test files no longer earn a review, and blocking calls in async code, awaits in loops and list-membership tests in loops now count.
- Hand-off comparisons no longer count a human comment on a file no reviewer was given as a miss.

## [1.2.2]

### Fixed
- A reviewer that wrote no findings file is now re-dispatched once by `review-pr` and `review-local` instead of leaving the review incomplete (#64).
- A second `ingest` keeps the reviewers the first one found invalid.

## [1.2.1]

### Changed
- The aggregator prompt now says "the step 6 cap" where it said "the cap", so it no longer reads like the removed comment cap.

## [1.2.0]

### Changed
- The aggregator's severity reasoning is no longer posted in the review comment.
- Reviewers and the aggregator now lead with the claim and aim for about 400 characters.
- Codex aggregator output must include `rated_because` (null when unused).

### Removed
- The docs reviewer's built-in 3% comment cap, with `review.routing.max_comment_percent` and `docs_min_comment_lines`. Comment volume no longer routes the docs reviewer, which now runs only when a documentation file changes. It still flags comments that restate the code or narrate the change. Old config files that still set the two keys keep loading; the keys are ignored.

## [1.1.2]

### Changed
- Hand-offs: each finding now carries its scrubbed message (capped at 300 characters) and `handoff.md` shows the first 160, so a round can judge a finding without the raw run.

## [1.1.1]

### Changed
- Hand-offs: each human comment in the comparison now carries its scrubbed text, and a missed thread is listed with it in `handoff.md`.

## [1.1.0]

### Added
- Reviewer routing: `context` skips the architect for a clearly small change and adds the performance reviewer when the diff shows loops, queries in loops, unbounded reads or growth. The reasons are in `panel.routing`. Tune it with `[review.routing]`; `mode = "off"` restores the fixed panel.
- `full` argument on `review-pr` and `review-local` (`--full` on `context` and `run-pr`, `review.full`): every reviewer, security and performance included, with no routing.
- `doc-skeptic` reviewer (`models.docs`): holds added comments to 3% of added lines per PR and questions new or verbose documentation. Only an explicit rule in the base branch's `CODE_CHECK.md` overrides it.

### Changed
- The aggregator confirms the comment-cap finding against `docs-metrics.json` instead of recounting.
