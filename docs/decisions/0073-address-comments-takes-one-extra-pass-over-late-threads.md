# 0073 address-comments takes one extra pass over late threads
Status: accepted 2026-12-08
Decision: Before reporting, address-comments rereads unanswered threads, outdated ones included, and handles them in one extra pass.
Why: Its own pushes start reviews that post mid-run; a fix push can outdate an unread comment.
Rejected: Looping until quiet: every push starts another review. Delaying the base-merge push: other reviews still land mid-run.
