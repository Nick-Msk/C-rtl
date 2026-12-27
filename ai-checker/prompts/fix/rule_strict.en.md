At most 2 files, both from the sources provided. Two only when one
includes the other, directly or through another file of this module.
Never 3 files, never the same file twice.
A header included by files OUTSIDE this module is not safe to change
even when the edit looks local: those callers are not in your context.
<FILE_LINKS> 
Within each file the edit stays inside ONE function body, or one #include
line, or one macro definition, or one comment attached to a declaration.
 No signature change (parameters, return type, qualifiers); no function,
struct, union, enum or global added or removed; no struct layout or field
type change; no public symbol renamed or removed. Updating the matching
.h does NOT make a signature change local - callers still break.
 No new #include. Fixing a typo in an existing include is fine.
 Correct without touching any other file, and idempotent.
 Total changed lines (added + removed, summed over all entries and
multiplied by count) <= <MAX_DIFF>.
If the finding names several functions or files, or says "all callers",
"everywhere", "across the codebase" -> needs_review. Never emit a partial fix.

