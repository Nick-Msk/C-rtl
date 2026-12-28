At most <MAX_FILES> files, both from the sources provided. Two only when one
includes the other, directly or through another file of this module.
Never 3 files, never the same file twice.

A header of this module that files OUTSIDE the module include is risky
to edit: those callers are not in your context. A comment-only change
there is safe; changing a declaration -> needs_review.
<FILE_LINKS>

Within each file the edit stays inside ONE function body, or one #include
line, or one macro definition, or one comment attached to a declaration.
No signature change (parameters, return type, qualifiers); no function,
struct, union, enum or global added or removed; no struct layout or field
type change; no public symbol renamed or removed. Updating a header does
NOT make a signature change local - callers still break.
No new #include. Fixing a typo in an existing include is fine.

Total changed lines (added + removed, summed over all entries and
multiplied by count) <= <MAX_DIFF>. The change must be idempotent:
applying it twice must not change the result.

If the finding names several functions or files, or says "all callers",
"everywhere", "across the codebase" -> needs_review. Never emit a partial fix.
