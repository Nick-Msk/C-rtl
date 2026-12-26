Pick exactly one class and answer with JSON only.

CLASSES
local        - a real defect, fixable by a self-contained edit (rules below).
needs_review - a real defect, but the fix ripples: a human must design it.
no_action    - NOT a defect: the premise is factually wrong, the concern is
already handled in the code or docs, or the finding itself
says the code is fine. Verify against the sources first and
name what you checked in "reason". Never use needs_review
for these.

