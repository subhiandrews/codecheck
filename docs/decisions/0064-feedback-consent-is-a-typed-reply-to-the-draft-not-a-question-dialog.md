# 0064 Feedback consent is a typed reply to the draft, not a question dialog
Status: accepted 2026-11-30
Decision: The feedback skill puts the whole draft and the choices in one chat message, ends its turn, and acts only on a later reply the user typed.
Why: A dialog asked about a summary while the draft was never shown (#151), and an open dialog can hide earlier chat text. One message holds both. It remains a prompt rule.
Rejected: A dialog preview (untested with long drafts, a second copy); CLI printing (output may be unseen); a draft digest (proves nothing was seen).
