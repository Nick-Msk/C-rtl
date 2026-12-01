# Changelog — ai-checker

All notable changes to the `ai-checker` tool. Format:
[Keep a Changelog](https://keepachangelog.com/). Versioning of this
file is independent of `ngutils`. No tagged releases yet; everything
below lives under `[Unreleased]`.

## [Unreleased] — last updated 2026-12-02

### Added

**Review (`check.py`)**
- AI code review over a local LM Studio instance (OpenAI-compatible
  API): streams the answer, writes Markdown reports, ingests findings
  into `config/check.db` as issues (`added`). Large projects are split
  into `## Part i/n` chunks (`check.max_chars`).
- Type context: a `_types.h` digest of `struct/union/enum/typedef`
  declarations plus `[[core]]`/`[[constructor]]` tagged bodies
  (`bytag`, budget `check.tag_context_chars`) is prepended to every
  chunk and dumped to `reports/<proj>/_types.h` for inspection.
  `--full-headers` sends headers verbatim instead.
- Scope control: `--exclude-dir` (repeatable) excludes any directory;
  `ai-check-notest-<p>` is a plain alias for `--exclude-dir=test`.
  Exclusions are stored in `report.excluded_dirs` and encoded in the
  report name (`_excluded_<dirs>`), so the fixer inherits the scope.
  Scanned extensions come from `check.extensions` (default `.c,.h`).
- History awareness: previously rejected / no-action findings become a
  suppression hint and are carried over as `suppressed`
  (`check.suppress_hint`); `REFRESH=1` / `--no-carry` ignores history.
- Period close: a new check marks older issues `stale`, closes their
  tickets, and cleans old baselines / merged branches.
- Per-run volume accounting (see Statistics) and a machine snapshot
  (`_machine.json`) in every report header.

**Fix (`fix.py`, `testbuild.py`)**
- Three LLM actors: `classify` (strict rails), `propose`
  (`--propose` / `--force-propose`, locality and size limits lifted,
  human-reviewed patch), `commit` (applies cached proposals only).
- Strict local-fix validation: ≤2 files (paired `X.c`+`X.h` only), one
  function body / include / macro / doc comment per file, no signature
  / layout / symbol / `#include` changes, idempotent, weighted diff ≤
  `fix.max_diff_lines`, exact `count` of snippet occurrences.
- Proposals cached in `proposal_commit`; dry-run by default,
  `--apply` commits one fix per branch. `AI_FIX_REFETCH=1` forces a
  fresh call; `AI_FIX_REPROCESS=1` bypasses the cache only.
- Verify + retry on commit: `make test-<proj>` / `make analyze-<proj>`
  (`fix.verify_targets`); on failure the commit is rolled back and the
  model re-asked with compiler output and pristine baseline content,
  up to `llm.retry_rebuild_count` (default 2) extra attempts.
- Actor boundary: `commit` never creates a proposal — a finding without
  one is skipped with a hint pointing at `ai-fix-propose-*` / `ai-fix-*`.
- Snippet-mismatch diagnostics (line/column, expected vs closest actual
  line, `repr()` so whitespace is visible) on every validation path.

**State machine (`db_status.py`, schema)**
- `actors` and `transition_status` tables: every status change is a
  named-actor transition validated against a DB-owned matrix
  (`allowed` flag). Step eligibility = allowed source statuses.
- `statuses.proposals`: English next-step guidance per status
  (`<project>`, `<keys>` placeholders), printed on skip and appended to
  tracker comments as `Next: …`.
- `issue_history` audit (insert/update triggers) + `issue_history_full`
  view for litecli.

**Human decisions (`decide.py`)**
- `ai-reject`, `ai-no-action`, `ai-reopen` with `FIXLIST`, `REASON` and
  `AI_COMMENT`; reject discards the fix branch + worktree and closes
  the ticket; a hand-merged fix cannot be rejected (record via merge).

**Merge (`merge.py`)**
- `ai-merge` / `ai-merge-sync`: reconcile first (local base **and** its
  upstream after a fetch), then merge in a per-fix worktree with verify
  (`fix.verify_on_merge`). Records the *introducing* merge commit and
  quotes its full message (PR number, human merge comment) into the
  closing ticket comment. `DRY_RUN=1`, `KEEP=1`, `KEY=<FIXLIST>`.

**Tracker (`tracker_common.py`, `tracker_gitea.py`, `tracker_jira.py`)**
- Backend contract + Gitea / Jira implementations; `track.mode`
  off/dry/live, `track.backend`, `track.autoupload`.
- Tickets created at review (or explicit `ai-push[-<p>]`), then kept in
  sync: status-transition journal comments, real git patch on commit,
  close on merge/reject, force-close of superseded tickets on a new
  baseline. Gitea boards/labels/milestones; Jira workflow transitions.
- `issue_remote` links (dry rows re-pushable in live mode);
  `FIXLIST=^<id>` / `#<id>` / `^<backend>:<id>` resolve to local keys.

**Statistics & inspection (`status.py`)**
- `llmruns` volume columns (`origin_*`, `processed_*`), `baseline_runid`
  chaining and `actor` (FK to `actors`).
- `ai-status-<p>` footer and `ai-stat[-<p>]` (per baseline, newest
  first, depth `stats.count`) show three aligned buckets:
  `check`, `fix` (classify+commit), `proposal` (propose runs).
  `incoming` = on-disk reviewed scope; `processed` = everything sent to
  the model; `fix (ok/total runs)` when some attempts never reached the
  model; tok/s = (in+out)/wall time.
- `ai-runs`, `ai-tokens[-<p>]`, `--key`, `--json`, `--status`,
  `--unmerged`.

**Configuration (`params.py`)**
- `params`/`modules` registry; `ai-config`, `ai-config-set MODULE=…`.
- Transition policy CLI: `ai-config-transitions`, `ai-config-disable`,
  `ai-config-enable`, `ai-config-reset-transitions`.
- `ai-config-save` / `ai-config-restore` (DB-owned config as SQL).

**Cleanup & infra**
- `ai-del-branches[-<p>]` (merged only, `FORCE=1`, `DRY_RUN=1`,
  `--check-run N`), `ai-mergearea-clean`, `ai-clean[-<p>]`.
- Baselines `ai-baseline/<proj>-c<runid>`; per-fix worktrees.
- `llm.py` single HTTP client; `resolve_url`/`resolve_model` precedence
  CLI → DB params → env → default.
- Single-instance `flock(2)` on `reports/.lock`.
- Module invariants: all SQL in `db.py`, all git in `gitutil.py`, all
  sysinfo in `sysinfo.py`, tracker I/O in `tracker_*`.
- `ensure_report` adopts on-disk reports with no LLM cost; reports
  rotate into `hist/` and outlive the DB.
- Schema v11: `statuses`, `actors`, `transition_status`, `llmruns`,
  `report`, `issue`, `issue_history`(+view), `proposal_commit`,
  `base_commit`, `params`/`modules`, `tracker_mapping`, `issue_remote`,
  `trackers`, `tracker_params`, `tracker_labels`, `tracker_milestones`.
  Incremental guarded migrations on first connect.
- Repo: GitHub Actions ruff workflow for `ai-checker/`; README rewrite
  with static badges.

### Changed

- Reports moved from `build/ai-checker/` to `ai-checker/reports/`
  (`AI_CHECKER_OUT` override); still preserved by `make clean`.
- Branch name: `ai-checker-<proj>-t<ticket>-c<check>-f<fix>-<seq>/<chunk>-<local>`
  (real `llmruns.runid` values, ticket id when linked).
- FIXLIST: full `<runid>/<chunk>/<local>` keys, ranges, wildcards,
  `R/*/*`, `C/L`, `*`, plus tracker-ticket selectors.
- `params.category` → `params.module` (FK to `modules`); knob renamed
  `CATEGORY=` → `MODULE=`.
- `AI_FIX_REPROCESS` no longer reopens terminal statuses — it only
  bypasses the proposal cache; terminals go through `ai-reopen`.
- `gather_files` scans the whole project tree by extension (no
  hardcoded subdirs); `wc_files` is the single volume-measurement helper.
- Statistics semantics: footer describes the **latest baseline only**;
  `ai-stat` carries history; propose runs accounted separately from
  classify/commit via `llmruns.actor` (not a third `kind`).
- Terminal statuses (`merged`, `rejected`, `stale`, `suppressed`) are
  never overwritten by automation; policy lives in `statuses.terminal`.

### Fixed

- Merge reconcile now fetches the remote base, so fixes merged on
  GitHub/Gitea are recognised while local `master` is behind; the
  closing comment quotes the real merge-commit message (PR + human
  comment) instead of a template.
- `ai-reject` closes the tracker ticket with reason + comment.
- Mass `ai-fix-commit` no longer re-classifies `failed` findings that
  carry no proposal (previously burned tokens inside a "commit" run).
- `ai-status` footer no longer crashes when the latest baseline has no
  fix runs; empty attempts render as `fix (0/N runs)`.
- `ensure_report`/`ingest_report` plumb `excluded_dirs` end to end.
- Strict `validate_edits` reports snippet-mismatch detail on 0 matches.
- Stats column alignment (fixed-width labels, right-aligned numbers,
  centered `baseline:` header, blank line between baselines).
- CI workflow paths follow the tool's move to the repo root.

### Removed

- `gitutil.make_run_id` (local counter) — replaced by `db.llmrun_start`.
- `fix.include_tests` param and the `include_tests` context flag —
  replaced by `report.excluded_dirs` / `ctx["exclude_dirs"]`.
- The `--no-tests` magic flag — `ai-check-notest-*` is now a plain
  `--exclude-dir=test` alias in the Makefile.
- Hardcoded `("src","test","include")` fallback scan in
  `gather_context_files` — now goes through `gather_files`.
- `_origin_delta` per-finding origin accounting — origin is measured
  once per run over the reviewed scope.

