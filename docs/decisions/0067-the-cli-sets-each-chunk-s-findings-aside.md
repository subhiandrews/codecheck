# 0067 The CLI sets each chunk's findings aside
Status: accepted 2026-12-02
Decision: Every chunk's reviewers write the same findings/<member>.json. After each chunk the skill runs ingest --chunk <n>, which moves those files to findings/chunks/<n>/; the final ingest merges them and reports a reviewer with fewer chunks than it was given as incomplete.
Why: A later chunk overwrote an earlier one in 3 of 6 chunked reviews, and the review looked complete (#167).
Rejected: Reviewers writing per-chunk file names themselves: it depends on the model naming a file correctly, which has failed before (#105).
