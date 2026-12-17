# 0074 Telemetry is one opt-in switch and stays local
Status: accepted 2026-12-17
Decision: One user-only key, telemetry, off by default, turns on all recording (shadow records, hand-offs, outcomes); off records nothing. It never blinds a review: shadow.blind does. CI uploads the store as a workflow artifact, for public repositories only ids, labels and counts (shadow export-public); shadow pull imports it, skipping fork PRs.
Why: Organisations need agreement, cost and tool-failure numbers without cloud storage, and recording must be explicit and easy to turn off.
Rejected: OpenTelemetry export and cloud buckets (infrastructure the project cannot assume); separate switches per record type.
