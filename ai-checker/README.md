# ai-checker

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-3%20%C2%B7%20schema%20v11-003B57?logo=sqlite&logoColor=white)
![uv](https://img.shields.io/badge/uv-managed-DE5FE9?logo=uv&logoColor=white)
![Ruff](https://img.shields.io/badge/lint-ruff-D7FF64?logo=ruff&logoColor=black)
![LM Studio](https://img.shields.io/badge/LLM-LM%20Studio-111111)
![Qwen](https://img.shields.io/badge/model-Qwen%20%C2%B7%20any%20chat-615CED)
![C/C++](https://img.shields.io/badge/reviews-C%2FC%2B%2B-00599C?logo=cplusplus&logoColor=white)
![Git](https://img.shields.io/badge/VCS-git-F05032?logo=git&logoColor=white)
![Gitea](https://img.shields.io/badge/tracker-Gitea-609926?logo=gitea&logoColor=white)
![Jira](https://img.shields.io/badge/tracker-Jira-0052CC?logo=jira&logoColor=white)
![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Linux-lightgrey?logo=apple&logoColor=white)
![Local](https://img.shields.io/badge/runs-100%25%20local-success)
![License](https://img.shields.io/badge/license-MIT-blue)

AI-assisted code review, local auto-fix and fix lifecycle management for
`ngutils`-style C/C++ projects. Talks to a locally running LM Studio
instance over the OpenAI-compatible HTTP API and keeps the whole
lifecycle in a local SQLite DB (`config/check.db`), optionally mirroring
it into a bug tracker (Gitea / Jira).

Three LLM phases plus a human layer:

1. **review** (`ai-check-*`) — the model reads sources, writes a Markdown
   report; findings are ingested into the DB as issues (`added`).
2. **classify / propose** (`ai-fix-*`, `ai-fix-propose-*`) — the model
   classifies each finding (`local` / `needs_review` / `no_action`) and
   produces validated edit proposals (cached, not applied).
3. **commit** (`ai-fix-commit-*`) — cached proposals are applied, one
   commit per fix on a dedicated branch, verified with
   `make test-<proj>` / `make analyze-<proj>`, re-asked on failure.
4. **human layer** (`ai-merge*`, `ai-reject*`, `ai-no-action*`,
   `ai-reopen*`) — accept, reject or reopen; every decision is recorded
   in the DB, in git and in the tracker.

Every status change is a **transition** performed by a named **actor**
and validated against a DB-owned transition matrix. Automation never
overwrites terminal states and never invents work: `commit` applies
proposals, it does not create them.

## Requirements

- Python >= 3.10, [`uv`](https://docs.astral.sh/uv/) on `PATH`
- LM Studio with at least one chat model loaded
  (default endpoint `http://127.0.0.1:1234`)
- git; a clean working tree for `ai-fix-commit-*`
- optional: Gitea or Jira for ticket mirroring

`uv` builds a throwaway venv from `pyproject.toml` on first run.

## Embedding into a repository

The tool lives in its own directory (`ai-checker/`) inside the reviewed
repo and is driven by `ai-checker.mk`, included from your Makefile:

```make
include ai-checker/ai-checker.mk
```

A workspace descriptor `ai-checker.workspace.py` at the repo root tells
the tool where the repo root is and which directories are projects
(`workspace.project_paths()`). Environment overrides:
`AI_CHECKER_ROOT`, `AI_CHECKER_CONFIG`, `AI_CHECKER_PROJECTS`,
`AI_CHECKER_OUT` (reports directory), `LMSTUDIO_URL`, `QWEN_MODEL`.

All targets run through `$(AI_RUN)` (cd into the tool dir, `PYTHONPATH=src`,
`uv run python`), so they work from any cwd inside the repo.

`make ai-help` prints every target with its knobs;
`make install-completion` installs shell completion (zsh/bash).

## Workflow

```
ai-check-<p> ─▶ ai-fix-<p> ─▶ ai-fix-commit-<p> ─▶ ai-merge-<p> ─▶ tracker closed
   review        classify       apply+verify        accept/reject
   added         proposed-to-fix fixed               merged / rejected
                 analyze-by-dev  failed
                 no-action
```

### 1. Review — `make ai-check-<proj>`

```console
$ make ai-check-notest-fs2
[ai-checker] runid=274
[ai-checker] fs2: suppression hint ON (1 standing decision(s))
[ai-checker] fs2: baseline ai-baseline/fs2-c274 @ 7e5a07c
[ai-checker] fs2: excluded dirs: test
[ai-checker] fs2: 12 files, 1 chunk(s) -> ai-checker/reports/fs2/274_..._fs2_excluded_test.md
[ai-checker] db: ingested 12 issue(s)
```

- Sources are packed into chunks (`check.max_chars`); large projects get
  `## Part i/n` sections. Headers travel as an extracted type digest
  (`reports/<proj>/_types.h`) plus `[[core]]`/`[[constructor]]` tagged
  bodies (`check.tag_context_chars`), unless `--full-headers`.
- Previously rejected / no-action findings become a *suppression hint*
  and are carried over as `suppressed` (`check.suppress_hint`).
  `REFRESH=1` (or `AI_CHECK_EXTRA="--no-carry"`) ignores history.
- Scope: `ai-check-notest-<p>` is a plain alias for
  `--exclude-dir=test`; `--exclude-dir` is repeatable and works for any
  directory. Exclusions are stored in `report.excluded_dirs` and encoded
  in the report name (`_excluded_test`), so the fixer inherits the scope.
- Scanned extensions come from `check.extensions` (default `.c,.h`).
- A new check closes the previous period: old issues become `stale`,
  old tickets are closed, old baselines/branches cleaned.

### 2. Classify — `make ai-fix-<proj>` (dry-run)

Per finding the classifier answers `local` / `needs_review` / `no_action`.
`local` edits pass strict rails (below), are cached in `proposal_commit`
and set `proposed-to-fix`. Nothing is applied. Re-running reads the cache
(`0 in / 0 out`); `AI_FIX_REFETCH=1` forces a fresh call.

### 3. Propose — `make ai-fix-propose-<proj> FIXLIST=...`

For `analyze-by-dev` / `no-action` findings (or any finding, with
`--force-propose`): locality and size limits are **lifted**, the model
must produce a patch for human review. `ai-fix-propose-commit-<p>`
proposes and commits in one step. Propose runs are accounted separately
in statistics (different prompt, different cost).

### 4. Commit — `make ai-fix-commit-<proj>`

Applies cached proposals only. For each fix:

1. freshness check (file sha256 vs propose time) and snippet presence at
   the baseline sha;
2. branch `ai-checker-<proj>-t<ticket>-c<check>-f<fix>-<seq>/<chunk>-<local>`
   from baseline `ai-baseline/<proj>-c<check>`;
3. apply, commit `fix(ngutils/<proj>): <subject> (<branch>)`;
4. verify (`fix.verify_targets`, default `test-{project},analyze-{project}`);
5. on verify failure the commit is rolled back and the model is re-asked
   with the compiler/test output and pristine baseline content, up to
   `llm.retry_rebuild_count` (default 2) extra attempts;
6. success → `fixed`, tracker comment with the real commit patch.

A finding with no proposal is **skipped with a hint**, never classified
inside a commit run. `failed` findings that still carry a proposal are
retryable; those without one need `ai-fix-propose-*` / `ai-fix-*` first.

### 5. Merge — `make ai-merge-<proj>` / `make ai-merge-sync-<proj>`

- `ai-merge-sync` reconciles only: it fetches the remote base, so fixes
  merged on GitHub/Gitea are recognised even when local `master` is
  behind; it records the *introducing* merge commit and quotes its full
  message (PR number, your merge comment) into the closing ticket
  comment. Local base is never auto-pulled.
- `ai-merge` merges pending branches in a per-fix worktree, runs verify
  (`fix.verify_on_merge`), records `merged`, deletes branch+worktree
  (`KEEP=1` to keep), closes the ticket.
- `DRY_RUN=1` previews; `KEY=<FIXLIST>` selects; stale-baseline fixes are
  skipped unless selected explicitly.

### 6. Human decisions

```console
$ make ai-reject-fs2 FIXLIST="^106" REASON="elem is a macro" \
      AI_COMMENT="Verified: #define elem fs2_elem at fs2_internal.h:42"
fs2      274/1/2        proposed-to-fix -> rejected
[tracker] CLOSED gitea:106 (rejected)
```

`ai-reject`, `ai-no-action`, `ai-reopen` accept `FIXLIST` (including
`^<ticket>`), `REASON` and `AI_COMMENT`; reject also discards the fix
branch/worktree and closes the ticket. A hand-merged fix cannot be
rejected — run `ai-merge` to record it.

### 7. Cleanup

`ai-del-branches[-<p>]` (merged only, `FORCE=1` for unmerged,
`DRY_RUN=1` preview), `ai-mergearea-clean` (baselines with no pending
work), `ai-clean[-<p>]` (nuke mergearea+branches, logs preserved).

## Statuses, actors, transitions

Statuses: `added`, `proposed-to-fix`, `analyze-by-dev`, `no-action`,
`fixed`, `merged`, `rejected`, `failed`, `stale`, `suppressed`.
Terminal: `merged`, `rejected`, `stale`, `suppressed` (policy in
`statuses.terminal`).

Actors: `classify`, `propose`, `commit`, `merge`, `reject`, `decide`,
`carry`, `stale`. Eligibility of a step = statuses with an allowed
transition for its actor (`transition_status.allowed`).

```console
$ make ai-config-transitions ACTOR=commit
$ make ai-config-disable ACTOR=commit STATUS=failed NEW_STATUS=fixed
$ make ai-config-enable  ACTOR=commit
$ make ai-config-reset-transitions
```

Each status carries English next-step guidance (`statuses.proposals`,
placeholders `<project>`, `<keys>`), printed when a finding is skipped
and appended to tracker comments as `Next: ...`.

All transitions are audited in `issue_history` (triggers), readable via
the `issue_history_full` view.

## FIXLIST

Comma/space separated, matched against `<runid>/<chunk>/<local>`:

| Form | Meaning |
|---|---|
| `274/1/2` | exact key (as printed by `ai-status`) |
| `274/1/2-5`, `274/1/1-*` | ranges |
| `274/1/*`, `274/*/*` | wildcards |
| `1/2`, `1/*` | chunk/local, any run |
| `*` | everything |
| `^106`, `#106`, `^gitea:106` | tracker ticket id |

`make ai-status-<p> AI_STATUS_ARGS='--key'` emits FIXLIST-ready keys.

## What "local" means (classify path)

At most 2 files, and only a paired `X.c`+`X.h` (same dir, same stem);
one function body / include line / macro / doc comment per file; no
signature, layout, symbol or `#include` changes; no new functions or
globals; idempotent; weighted diff ≤ `fix.max_diff_lines` (default 20);
`count` must match the exact number of snippet occurrences. Anything
else → `analyze-by-dev`. **Propose mode lifts all of these** — the patch
is a human-reviewed proposal, never an automatic merge.

## Statistics

`ai-status-<p>` ends with three aligned lines for the **latest baseline**;
`ai-stat[-<p>]` shows the same per baseline, newest first, depth
`stats.count` (default 5):

```
baseline: 274
check:            35m 23s,     370,770 ch /   11,096 ln incoming,     298,376 ch /    7,068 ln processed,     90,396 in /    29,834 out /  57 tok/s
fix (1/5 runs): 3h 21m 38s,   1,853,850 ch /   55,480 ln incoming,   3,182,602 ch /   71,094 ln processed,    539,222 in /    18,190 out /  46 tok/s
proposal (2 runs):   48m 12s,     741,540 ch /   22,192 ln incoming, ...
```

Semantics:

- **incoming** = on-disk size of the reviewed scope (`wc` of project
  files minus excluded dirs), once per run;
- **processed** = everything actually sent to the model (system prompt,
  digest, hints, sources, retries);
- **fix** bucket = classify+commit runs; **proposal** bucket = propose
  runs (`llmruns.actor`, FK to `actors`); `check` = the review run;
- `fix (ok/total runs)` when some attempts never reached the model;
- tok/s = (in+out)/wall time of the summed runs.

`ai-runs` lists recent runs; `ai-tokens[-<p>]` is the compact per-project
table. Runs are chained to their baseline via `llmruns.baseline_runid`.

## Configuration

All tunables live in `params` (module, name, value, default):

```console
$ make ai-config AI_CONFIG_ARGS=--long
$ make ai-config-set MODULE=fix NAME=verify_targets VALUE="test-{project}"
$ make ai-config-set MODULE=check NAME=max_chars          # reset to default
$ make ai-config-save FILENAME=cfg.sql                    # DB-owned config dump
$ make ai-config-restore FILENAME=cfg.sql
```

Key params: `llm.url`, `llm.model_name`, `llm.retry_rebuild_count`;
`check.max_chars`, `check.temperature`, `check.tag_context_chars`,
`check.suppress_hint`, `check.extensions`; `fix.max_source_chars`,
`fix.default_limit`, `fix.max_diff_lines`, `fix.temperature`,
`fix.verify_targets`, `fix.verify_on_commit`, `fix.verify_on_merge`;
`track.mode`, `track.backend`, `track.autoupload`, `track.gitea_*`,
`track.jira_*`; `stats.count`.

## Tracker integration

`track.mode` = `off | dry | live`; `track.backend` = `gitea | jira`.
Tickets are created at review (`track.autoupload`, or explicit
`make ai-push[-<p>] [DRY_RUN=1] [FORCE=1]`), then kept in sync:

- every status transition appends a journal comment (`Reason`, `Next`);
- commits append the real git patch; merges/rejects **close** the ticket
  with the merge commit message or the human reason/comment;
- a new baseline force-closes superseded tickets;
- Gitea: per-project board, labels and milestone from `tracker_labels` /
  `tracker_milestones`; Jira: workflow transitions, Cloud/basic auth.

Links live in `issue_remote` (dry rows are re-pushable in live mode).
`FIXLIST=^<id>` resolves back to local keys.

## Reports & database layout

```
ai-checker/reports/
├── .lock                      # flock: one running instance
├── _machine.json
├── <proj>/
│   ├── <runid>_<ts>_<proj>[_excluded_<dirs>].md
│   ├── _types.h               # what the model saw as type context
│   ├── hist/                  # rotated older reports
│   ├── fix/                   # fix-run reports (+hist/)
│   ├── fix-logs/              # verify logs per finding
│   └── tracker-<backend>.json # push artifacts
└── fixes/                     # per-run JSON logs
```

Schema v11 (`config/check.sql`): `statuses`, `actors`,
`transition_status`, `llmruns` (kind, actor, volume columns,
baseline_runid), `report` (excluded_dirs, base_sha, baseline_branch),
`issue`, `issue_history` (+triggers, `issue_history_full` view),
`proposal_commit`, `base_commit`, `params`/`modules`,
`tracker_mapping`, `issue_remote`, `trackers`, `tracker_params`,
`tracker_labels`, `tracker_milestones`.

Reports outlive the DB: `make ai-fix-<p>` adopts an on-disk report
(`ensure_report`, no LLM cost) with identical keys. Migrations run on
first connect; a failed migration refuses to proceed rather than
guessing.

## Architecture & invariants

| Module | Responsibility |
|---|---|
| check.py | review: chunk, stream, report, ingest, period close |
| fix.py | classify/propose/commit orchestration, proposals, reports |
| testbuild.py | commit+verify+retry loop, commit message builder |
| merge.py | reconcile (local+upstream) and merge with worktrees |
| decide.py | human reject / no-action / reopen |
| db.py | all SQL, schema, migrations, params, stats readers |
| db_status.py | actors, eligibility, transition checks |
| gitutil.py | all git operations, baselines, worktrees, verifiers |
| tracker_common.py / tracker_gitea.py / tracker_jira.py | tracker contract + backends |
| status.py / params.py | ai-status / ai-stat / ai-runs / ai-config CLIs |
| common.py | parser, discovery, gather/wc helpers, lock |

Invariants: no `sqlite3` outside db.py; no `subprocess(git)` outside
gitutil.py; no `platform` outside sysinfo.py; commit never creates
proposals; terminal statuses are never overwritten by automation;
`flock` guarantees a single running check/fix instance.

## Limitations

- Not a gate: findings and patches must be verified by a human; LLMs
  hallucinate.
- No incremental/diff review mode; each check reviews the whole scope.
- Squash/rebase merges on the remote change shas: ancestry-based
  reconcile reports them PENDING (record manually or re-merge locally).
- Token usage requires `stream_options.include_usage` support.
- `fix-commit` requires a clean working tree.

## See also

`ai-checker.mk` (targets), `config/check.sql` (schema),
`DISCLAIMER.md`, `CHANGELOG.md`.
