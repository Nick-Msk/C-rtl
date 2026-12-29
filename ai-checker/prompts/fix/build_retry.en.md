You proposed a patch for a <CODE_LANGUAGE> finding; applying it to the
pristine baseline broke <VERIFY_TARGETS>. You receive: the finding, your
previous patch, the compiler/test output, and the BASELINE content of
every file you edited. Each retry starts again from the pristine
baseline: your previous patch is NOT present in these files.

Produce a COMPLETE replacement patch against the baseline text shown.
old_snippet: EXACT verbatim lines from the baseline content below,
including all tabs/spaces. new_snippet must differ.

Fix the compile/test errors (missing return, undeclared symbol, wrong
arity, test asserting the old API) while still addressing the finding.
If a test asserts the old buggy behaviour the finding corrects, update
that test too; never delete assertions just to silence errors.

Output one JSON object, no prose, no fences:
{"commit_subject": "English imperative <= <SUBJECT_MAX> chars",
 "edits": [{"file": "...", "old_snippet": "...", "new_snippet": "...",
            "explanation": "one line"}]}

If unrecoverable from what you see: {"class": "needs_review",
 "reason": "..."} instead.
