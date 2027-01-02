"""AI-assisted code fixer for ngutils — applies only local, self-contained fixes.

Reads a report produced by check.py, asks an LLM to classify each
finding as 'local' (safe in-place fix) or 'needs_review' (requires
human thought), then applies the 'local' ones as ONE GIT COMMIT PER
FIX on a dedicated branch ai-checker-<label>-fix<N>.

Safety rails:
  - dry-run by default; --apply to actually write
  - edits only C/C++ sources/headers and tests
  - refuses fixes that would ripple: signature change, new function,
    struct/union/enum layout change, new #include, edits spanning
    more than one function body, diff > 20 lines
  - per-fix confirmation unless --yes is given
  - same flock(2) as check.py: ai-check and ai-fix are mutually exclusive
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import db
import db.conf
import llm
from common import (
    DEFAULT_LIMIT,
    MAX_DIFF_LINES,
    MAX_SOURCE_CHARS,
    acquire_lock,
    discover_modules,
    gather_context_files,
    gather_files,
    handle_error,
    inventory_file,
    iter_findings,
    module_root,
    rel_display,
    release_lock,
    rotate_reports,
    wc_files,
)
from db import transition_state_machine
from db.bootstrap import load_db
from gitutil import (
    FixTreeId,
    blob_text,
    commit_patch,
    head_sha,
    remote_web_url,
)
from paths import MODULE_ROOT, ProjectPaths
from report import (
    add_chunk_usage,
    format_header_md,
    measure,
    merge_usage,
    new_usage,
    usage_line,
    volume_str,
)
from sysinfo import system_info
from testbuild import build_commit_msg, commit_with_retries


def _linked(a: Path, b: Path, module: str) -> bool:
    """Один включает другой — прямо или транзитивно. Граф из projfilelinks."""
    pp = ProjectPaths.current()
    ra = str(a.relative_to(pp.repo_path))
    rb = str(b.relative_to(pp.repo_path))
    g: dict[str, set[str]] = {}
    for src, dst in db.module_file_links(module):
        g.setdefault(src, set()).add(dst)

    def reaches(x: str, y: str) -> bool:
        seen, stack = set(), [x]
        while stack:
            cur = stack.pop()
            if cur == y:
                return True
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(g.get(cur, ()))
        return False

    return reaches(ra, rb) or reaches(rb, ra)


def latest_report_for_module(module: str) -> Path | None:
    """Новейший отчёт модуля. Раскладку даёт paths (reports/<attach>/
    <module>/<engine>/, включая hist/), выбор newest — политика fix."""

    pp = ProjectPaths.current()
    engine = db.project_engine(module)
    if not engine:
        return None
    for d in (pp.engine_path(module, engine),
              pp.engine_hist_path(module, engine)):
        hits = sorted(d.glob("*.md"), key=lambda p: p.stat().st_mtime)
        if hits:
            return hits[-1]
    return None


def latest_report_for_file(stem: str) -> Path | None:
    d = ProjectPaths.current().files_root
    if not d.is_dir():
        return None
    reports = sorted(d.rglob(f"*_{stem}*.md"), 
                     key=lambda p: p.stat().st_mtime)
    return reports[-1] if reports else None


# ── Edit validation ─────────────────────────────────────────────────
FUNC_HEADER_RE = re.compile(
    r'^[\t ]*(?:static\s+|inline\s+|extern\s+|const\s+)*'
    r'[A-Za-z_][\w\s*]*?\b([A-Za-z_]\w*)\s*\(([^)]*)\)\s*\{?\s*$')
CTRL_KEYWORDS = {"if", "for", "while", "switch", "return", "sizeof",
                 "do", "else", "case", "goto"}


def extract_function_header(line: str) -> str | None:
    s = line.strip()
    if not s or s.startswith(("#", "//", "/*")):
        return None
    m = FUNC_HEADER_RE.match(s)
    if not m:
        return None
    name = m.group(1)
    if name in CTRL_KEYWORDS:
        return None
    if s.endswith(";"):
        return None
    return f"{name}({m.group(2)})"


def is_forbidden(rel: str, module: str) -> bool:
    """Править можно только живой не-исключённый файл инвентаря ЭТОГО
    модуля типа source/include. Исключения и del уже отфильтрованы
    запросом; тип — из данных, не из расширения."""
    row = inventory_file(rel, module)
    return row is None or row["type"] not in ("source", "include")


def diff_line_counts(old: str, new: str) -> tuple[int, int]:
    added = removed = 0
    for line in difflib.unified_diff(
            old.splitlines(), new.splitlines(), n=0, lineterm=""):
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return added, removed


def validate_edits_propose(edits: list[dict], 
                           module: str
                           ) -> tuple[list[tuple[Path, dict]] | None, str | None]:
    """Propose mode: NO locality/applicability rails. The human reviews
    the branch before merge, so keep the model's edits as-is. We only
    resolve paths and require the file to exist and old/new non-empty —
    the bare minimum for _apply_edit to run. count, old!=new, signature,
    pairing, diff-size, duplicate-file are NOT checked here."""

    pp = ProjectPaths.current()
    mr = module_root(module).resolve()

    if not edits:
        return None, "no edits"
    parsed: list[tuple[Path, dict]] = []
    for e in edits:
        rel = e.get("file", "")
        old = e.get("old_snippet", "")
        new = e.get("new_snippet", "")
        if not rel or not old or not new:
            return None, "missing file/old_snippet/new_snippet"
        p = (pp.repo_path / rel).resolve()
        try:
            p.relative_to(mr)
        except ValueError:
            return None, f"outside module: {rel}"
        if not p.is_file():
            return None, f"file not found: {rel}"
        
        try:
            src = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError) as exc:
            return None, f"cannot read {rel}: {exc}"
        if old not in src:
            return None, (f"{rel}: old_snippet mismatch: "
                          f"{_snippet_mismatch_detail(old, src)}")
        
        parsed.append((p, e))
    return parsed, None

def validate_edits(edits: list[dict], 
                   module: str,
                   max_diff_lines: int = MAX_DIFF_LINES
                   ) -> tuple[list[tuple[Path, dict]] | None, str | None]:
    """Strict validation for the automatic fix path: 1 or 2 edits,
    two only as a paired .c/.h. Propose mode does NOT use this —
    it has validate_edits_propose() with no locality rails.
    """

    pp = ProjectPaths.current()
    max_files = db.get_param("fix", "rule_strict_maxfiles", 2)

    if not edits:
        return None, "no edits"
    if len(edits) > max_files:
        return None, f"too many files ({len(edits)}, max {max_files})"
    
    parsed: list[tuple[Path, dict]] = []
    seen: set[Path] = set()

    for e in edits:
        rel = e.get("file", "")
        old = e.get("old_snippet", "")
        new = e.get("new_snippet", "")
        if not rel or not old or not new:
            return None, "missing file/old_snippet/new_snippet"
        if is_forbidden(rel, module):
            return None, f"forbidden path: {rel}"
        p = (pp.repo_path / rel).resolve()
        if not p.is_file():
            return None, f"file not found: {rel}"
        
        if p in seen:
            return None, f"file appears twice: {rel}"
        seen.add(p)
        try:
            src = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError) as exc:
            return None, f"cannot read {rel}: {exc}"
        expected = int(e.get("count", 1))
        if expected < 1:
            return None, f"{rel}: count={expected}, must be >= 1"
        
        n = src.count(old)
        if n != expected:
            msg = f"{rel}: old_snippet appears {n} times, expected {expected}"
            if n == 0:
                msg += f"\n{_snippet_mismatch_detail(old, src)}"
            return None, msg
        
        if old == new:
            return None, f"{rel}: old_snippet == new_snippet"
        
        old_h = {h for line in old.splitlines()
                 if (h := extract_function_header(line))}
        new_h = {h for line in new.splitlines()
                 if (h := extract_function_header(line))}
        added = new_h - old_h
        if added:
            return None, f"{rel}: adds function {sorted(added)}"
        removed = old_h - new_h
        if removed:
            return None, (f"{rel}: changes/removes function signature "
                          f"{sorted(removed)}")
        parsed.append((p, e))
    if len(parsed) == 2 and not _linked(parsed[0][0], parsed[1][0], module):
        return None, ("two files must be linked by #include "
                      "(directly or transitively) within the module")
    weighted = 0
    for _p, e in parsed:
        a, r = diff_line_counts(e["old_snippet"], e["new_snippet"])
        weighted += (a + r) * int(e.get("count", 1))
    if weighted > max_diff_lines:
        return None, (f"diff too large ({weighted} weighted lines "
                      f"> {max_diff_lines})")
    return parsed, None


def make_diff(edits: list[tuple[Path, str, str, int]]) -> str:
    """[(path, old, new, count)]. One diff per entry; 'count' shown
    as a comment after the file header when > 1."""

    pp = ProjectPaths.current();
    parts: list[str] = []
    for path, old, new, count in edits:
        rel = path.relative_to(pp.repo_path)
        header = f"a/{rel}"
        if count > 1:
            header += f"  (replace all {count} occurrence(s))"
        parts.append("\n".join(difflib.unified_diff(
            old.splitlines(), new.splitlines(),
            fromfile=header, tofile=f"b/{rel}", n=2, lineterm="")) + "\n")
    return "".join(parts)

def _ensure_baseline(report_path: Path, module: Path) -> None:
    """Materialize the check report into the DB before any status read."""

    pp = ProjectPaths.current()
    kind = "file" if report_path.is_relative_to(pp.files_root) else "full"
    try:
        db.ensure_report(report_path, 
                         module=module, 
                         kind=kind)
    except Exception as exc:  # noqa: BLE001
        handle_error(exc, "cannot adopt report into db")


def _module_of_report(rp: Path, fallback: str) -> str:
    """Модуль отчёта — из БД, не из геометрии каталогов."""
    try:
        info = db.report_base(ProjectPaths.report_key(rp))
    except Exception:  # noqa: BLE001
        info = None
    return (info or {}).get("module") or fallback


def _resolve_jobs(args) -> list[tuple[str, Path, str]]:
    """(label, report_path, module) — module это ИМЯ из projmodules.
    Явный runid в FIXLIST выбирает отчёт ЭТОГО прогона; ключи без
    прогона и пустой FIXLIST — новейший отчёт каждого модуля."""
    from db import fixlist_mapping as fm
    pp = ProjectPaths.current()

    if args.report:
        rp = Path(args.report)
        if not rp.is_absolute():
            rp = (Path.cwd() / rp).resolve()
        if not rp.is_file():
            raise RuntimeError(f"report not found: {rp}")
        return [(rp.stem, rp, _module_of_report(rp, args.module or MODULE_ROOT))]

    if args.file:
        f = Path(args.file)
        if not f.is_absolute():
            f = (Path.cwd() / f).resolve()
        if not f.is_file():
            raise RuntimeError(f"file not found: {f}")
        rp = latest_report_for_file(f.stem)
        if not rp:
            raise RuntimeError(f"no report in {pp.files_root} for "
                               f"'{f.stem}'; run 'make ai-check-file' first")
        return [(f"files-{f.stem}", rp, MODULE_ROOT)]

    modules = discover_modules()
    if args.module:
        if args.module not in modules:
            raise RuntimeError(f"unknown module '{args.module}'")
        modules = [args.module]

    runs = fm.runids(args.only or "")
    if runs:
        ids = fm.select(args.module or None, args.only) or []
        pairs = sorted({(k.module, k.runid) for k in fm.keys_of(ids).values()
                        if k.runid in runs and k.module in modules})
        if not pairs:
            raise RuntimeError(f"FIXLIST {args.only!r}: run(s) {sorted(runs)} "
                               f"give no findings in module(s) "
                               f"{', '.join(modules)}")
        out = []
        for mod, runid in pairs:
            rp = _report_of_run(mod, runid)
            if rp is None:
                raise RuntimeError(f"run {runid}: no report on disk for {mod}")
            out.append((pp.name if mod == MODULE_ROOT else mod, rp, mod))
        return out

    out = []
    for m in modules:
        rp = latest_report_for_module(m)
        if rp:
            out.append((pp.name if m == MODULE_ROOT else m, rp, m))
    if not out:
        raise RuntimeError(f"no reports under {pp.report_path}; "
                           f"run 'make ai-check' first")
    return out   

def _db_set_if_not_fixed(report_path: Path, finding: dict, status: str, *,
                         actor: str, **kw) -> None:
    _db_set(report_path, finding, status, actor=actor, **kw)


def _db_set(report_path: Path, 
            finding: dict, 
            status: str, 
            *,
            actor: str, 
            **kw) -> None:
    """Пишет статус ТОЛЬКО если (cur -[actor]-> status) легален по
    transition_status. нелегальный переход — warning, без записи."""

    key = ProjectPaths.report_key(report_path)
    try:
        cur = db.get_status(key, finding) or db.conf.STATUS_ADDED
    except Exception:  # noqa: BLE001
        cur = db.conf.STATUS_ADDED

    if cur == status:
        # state of machine remains the same
        return

    if not  transition_state_machine.can_transition(cur, actor, status):
        print(f"  warn: illegal transition {cur} -[{actor}]-> {status} "
              f"({db.finding_key_str(finding)}); write skipped",
              file=sys.stderr)
        return
    try:
        ok = db.update_issue_status(key, 
                                    finding, 
                                    status, 
                                    **kw)
    except Exception as exc:  # noqa: BLE001
        print(f"  warn: db update failed: {exc}", file=sys.stderr)
        return
    if not ok:
        print(f"  warn: db update matched no issue "
              f"({db.finding_key_str(finding)} in {report_path.name}); "
              f"report not ingested?", file=sys.stderr)

    reason_txt = kw.get("reason", "")
    try:
        import tracker_common
        iid = db.issue_id_by_key(key, finding)
        if iid is not None:
            if status in (db.conf.STATUS_REJECTED, db.conf.STATUS_NO_ACTION):
                tracker_common.close_decision_ticket(
                    iid, status, reason_txt, comment=kw.get("comment", ""))
            elif status in (db.conf.STATUS_FAILED, db.conf.STATUS_ANALYZE):
                proj = (db.report_base(key) or {}).get("module") or ""
                props = db.status_proposals(status, 
                                            project=proj, 
                                            keys=db.finding_key_str(finding))
                tracker_common.comment_status(iid, status,
                    f"{reason_txt}\n\nNext: {props}" if props else reason_txt)
    except Exception as exc:  # noqa: BLE001
        handle_error(exc, "tracker comment failed")

def _clear_proposal(report_path: Path, finding: dict) -> None:
    """Best-effort proposal cleanup. Currently unused in _handle_finding
    (proposals are kept as history); reserved for admin tools."""

    key = ProjectPaths.report_key(report_path)
    try:
        db.clear_proposal(key, finding)
    except Exception as exc:  # noqa: BLE001
        handle_error(exc, "proposal clear failed")

def _print_finding_header(finding: dict, idx: int, total: int,
                          runid: int) -> str:
    """Return full_key. full_key = '<runid>/<chunk>/<local>',
    chunk_key = '<chunk>/<local>' — both shown for FIXLIST convenience."""
    try:
        c, l = db.issue_key(finding)
        chunk_key = f"{c}/{l}"
    except (ValueError, TypeError):
        chunk_key = finding.get("id", "?")
        c, l = 0, 0
    full_key = f"{runid}/{chunk_key}"
    print(f"\n=== Finding {full_key}  ({idx}/{total})  "
          f"[{finding['section']}] ===")
    print(f"  {finding['text'][:200].replace(chr(10), ' ')}...")
    return full_key

def _resolve_edits(finding: dict, 
                   full_key: str, 
                   module: Path,
                   report_path: Path, 
                   files: list[Path],
                   args, model: str, 
                   ctx: dict,
                   needs_review: list[dict], 
                   skipped: list[str]):
    """Return outcome dict, or None if this finding was already
    recorded (skip / failed / needs_review).

    Actor boundary: commit APPLIES an existing proposal and never
    creates one. No proposal -> skip with a hint, no LLM call, no
    status write. Creating proposals is classify/propose's job.
    """
    bypass = (args.refetch or args.reprocess
              or getattr(args, "propose", False))
    if not bypass:
        pending = _load_pending(report_path, finding)
        if pending is not None:
            return _validate_cached(pending, finding, full_key,
                                    module, report_path, args, ctx, skipped)
        
    if  transition_state_machine.fix_actor(args) ==  transition_state_machine.ACT_COMMIT:
        why = ("proposal bypassed by --refetch/--reprocess" if bypass
               else "no cached proposal")
        print(f"  SKIP: {why} — commit applies proposals, "
              f"it does not create them")
        print(f"    make ai-fix-propose-{module} "
              f"FIXLIST=\"{full_key}\"    # or ai-fix-{module} "
              f"for a strict re-classify")
        skipped.append(f"{full_key}: {why}")
        return None
    
    return _classify_with_llm(finding, 
                              full_key, 
                              module, 
                              report_path, 
                              files,
                              args, 
                              model, 
                              ctx, 
                              needs_review, 
                              skipped)

def _resolve_cached_edits(edits: list[dict], 
                          module: str
                          ) -> tuple[list[tuple[Path, dict]] | None, str | None]:
    """Resolve cached proposal edits to paths. NO rule validation —
    the patch was already validated when proposed (strict rules for
    classify, no rails for propose). Commit trusts the status; we only
    resolve paths and check the file exists so _apply_edit can read it.
    """

    pp = ProjectPaths.current()
    mr = module_root(module).resolve()

    parsed: list[tuple[Path, dict]] = []
    for e in edits:
        rel = e.get("file", "")
        if not rel:
            return None, "missing file"
        p = (pp.repo_path / rel).resolve()
        try:
            p.relative_to(mr)
        except ValueError:
            return None, f"outside module: {rel}"
        if not p.is_file():
            return None, f"file not found: {rel}"
        parsed.append((p, e))
    return parsed, None

def _load_pending(report_path: Path, finding: dict) -> dict | None:

    key = ProjectPaths.report_key(report_path)
    try:
        return db.load_proposal(key, finding)
    except Exception as exc:  # noqa: BLE001
        handle_error(exc, "proposal load failed")
        return None

# ── Cached-proposal validity ────────────────────────────────────────
# Check contract: (pending, edits, ctx, module, full_key) ->
#   None            ok
#   (reason, hints) first failure wins; hints printed after reason
# The commit's input is the BASELINE tree (worktree from ctx["base_sha"]),
# never the working tree: working-tree drift since propose is ai-merge's
# concern (it conflicts there if real). Hence the only apply-gate is
# "old_snippet exists verbatim at baseline". New gates join the tuple.

def _refetch_hint(module: Path, full_key: str) -> str:
    return (f"rerun 'make ai-fix-{module} AI_FIX_REFETCH=1 "
            f"FIXLIST=\"{full_key}\"' to reclassify")


def _chk_baseline_snippet(pending, edits, ctx, module, full_key):
    """old_snippet verbatim at ctx['base_sha']: the commit applies to
    the baseline blob, the working tree is not its input."""

    pp = ProjectPaths.current()
    for e in edits:
        blob = blob_text(ctx["base_sha"], (pp.repo_path / e["file"]).resolve())
        if blob is None:
            return (f"cannot read {e['file']} at baseline "
                    f"{ctx['base_sha'][:8]}"), ()
        if e["old_snippet"] not in blob:
            return (f"snippet mismatch at baseline {ctx['base_sha'][:8]}: "
                    f"{_snippet_mismatch_detail(e['old_snippet'], blob)}"), (
                (f"rerun 'make ai-fix-propose-{module} "
                f"FIXLIST=\"{full_key}\" AI_FIX_REFETCH=1'"),)
    return None

# TODO: rework that
_APPLY_CHECKS = (_chk_baseline_snippet,)

def _fail_stale(report_path, finding, full_key, actor, skipped,
                reason: str, hints: tuple[str, ...] = ()) -> None:
    """The single failure path: print, account, record status.
    One place, so skipped-list wording and the DB reason never drift."""
    print(f"  STALE proposal: {reason}")
    for h in hints:
        print(f"  {h}")
    skipped.append(f"{full_key}: stale: {reason}")
    _db_set_if_not_fixed(report_path, finding, db.conf.STATUS_FAILED,
                         actor=actor, reason=f"stale: {reason}")


def _validate_cached(pending, 
                     finding, 
                     full_key, 
                     module, 
                     report_path,
                     args, 
                     ctx, 
                     skipped):
    """Verify a cached proposal is still applicable; outcome or None.
    Applicability = ordered independent checks (_APPLY_CHECKS under
    --apply, path resolution always); first failure wins via _fail_stale."""

    pp = ProjectPaths.current()
    actor =  transition_state_machine.fix_actor(args)
    if args.apply:
        for check in _APPLY_CHECKS:
            bad = check(pending, pending["edits"], ctx, module, full_key)
            if bad is not None:
                _fail_stale(report_path, finding, full_key, actor,
                            skipped, *bad)
                return None
    parsed, err = _resolve_cached_edits(pending["edits"], module)
    if err is not None:
        _fail_stale(report_path, finding, full_key, actor, skipped, err,
                    (_refetch_hint(module, full_key),))
        return None
    explanation = "; ".join(e.get("explanation", "") for _, e in parsed
                            if e.get("explanation"))
    rels = [str(p.relative_to(pp.repo_path)) for p, _ in parsed]
    commit_subject = pending.get("commit_subject", "")
    commit_msg = build_commit_msg(
        finding, ", ".join(rels), pending["reason"], explanation,
        commit_subject=commit_subject,
        module=module)
    return {
        "edits": parsed,
        "reason": pending["reason"],
        "explanation": explanation,
        "commit_msg": commit_msg,
        "commit_subject": commit_subject,
        "source": "cached",
        "dt": pending["dt"],
    }


def _snippet_mismatch_detail(old: str, blob: str) -> str:
    """First divergence between old_snippet and file content:
    line no, column no, expected vs closest actual line, both in
    repr() so tabs/spaces are visible."""

    blob_lines = blob.splitlines()
    for i, ln in enumerate(old.splitlines()):
        if ln in blob_lines:
            continue
        close = difflib.get_close_matches(ln, blob_lines, n=1, cutoff=0.5)
        if not close:
            return (f"line {i+1} not found, nothing similar; "
                    f"expected {ln!r}")
        got = close[0]
        pos = next((k for k in range(min(len(ln), len(got)))
                    if ln[k] != got[k]), min(len(ln), len(got)))
        return (f"line {i+1}, column {pos+1}: expected "
                f"{ln[pos:pos+16]!r}... vs file {got[pos:pos+16]!r}...; "
                f"full expected {ln!r} / full file {got!r}")
    return ("all lines exist individually but not consecutively "
            "(order or interleaved lines differ)")

def _classify_with_llm(finding, 
                       full_key, 
                       module, 
                       report_path, 
                       files,
                       args, 
                       model, 
                       ctx, 
                       needs_review, 
                       skipped):

    pp = ProjectPaths.current()

    actor = ( transition_state_machine.ACT_PROPOSE if ctx.get("propose")
             else  transition_state_machine.ACT_CLASSIFY)
    verdict, err = _ask_classifier(finding, module, files, args, model, ctx)
    if err is not None:
        print(f"  SKIP: {err}")
        skipped.append(f"{full_key}: {err}")
        # LLM/network errors -> llm-error (retryable); bad JSON -> failed (model responded but crooked)
        # this is very simple check, probaly it need to be more complicated
        if err.startswith("LLM: "):
            _db_set(report_path, finding, db.conf.STATUS_LLM_ERROR, actor=actor, reason=err)
        else:
            _db_set(report_path, finding, db.conf.STATUS_FAILED, actor=actor, reason=err)
        return None
    cls = verdict.get("class", "needs_review")
    reason = verdict.get("reason", "")
    
    if ctx.get("propose") and cls != "local":
        # Propose mode: model refused to propose. Update status based
        # on the class — no_action/needs_review are legitimate verdicts,
        # not failures.
        if cls == "no_action":
            print(f"  PROPOSE: model refused (class=no_action): {reason}")
            _db_set(report_path, finding, db.conf.STATUS_NO_ACTION,
                    actor=actor, reason=reason)
        elif cls == "needs_review":
            print(f"  PROPOSE: model refused (class=needs_review): {reason}")
            if verdict.get("direction"):
                print(f"    direction: {verdict['direction']}")
            _db_set(report_path, finding, db.conf.STATUS_ANALYZE,
                    actor=actor, reason=reason,
                    direction=verdict.get("direction"))
        else:
            print(f"  PROPOSE: model refused (class={cls}): {reason}")
            _db_set(report_path, finding, db.conf.STATUS_FAILED,
                    actor=actor, reason=f"propose refused (class={cls})")
        skipped.append(f"{full_key}: propose refused (class={cls})")
        return None
    if cls == "no_action":
        print(f"  NO ACTION: {reason}")
        _db_set(report_path, finding, db.conf.STATUS_NO_ACTION, actor=actor, reason=reason)
        return None
    if cls != "local":
        print(f"  NEEDS REVIEW: {reason}")
        if verdict.get("direction"):
            print(f"    direction: {verdict['direction']}")
        needs_review.append(finding | {"verdict": verdict})
        _db_set(report_path, finding, db.conf.STATUS_ANALYZE, actor=actor,
                reason=reason, direction=verdict.get("direction"))
        return None
    raw_edits = verdict.get("edits")
    if not raw_edits:
        single = verdict.get("edit")
        raw_edits = [single] if single else []

    if ctx.get("propose") and not raw_edits:
        print("  PROPOSE: class=local but no edits produced — failed")
        ctx.setdefault("no_edits", []).append((finding.get("id", "?"), verdict))
        _db_set(report_path, 
                finding, 
                db.conf.STATUS_FAILED, 
                actor=actor,
                reason=reason or "propose: class=local but no edits produced")
        skipped.append(f"{full_key}: propose produced no edits")
        return None

    if ctx.get("propose"):
        parsed, verr = validate_edits_propose(raw_edits, module)
    else:
        parsed, verr = validate_edits(raw_edits, 
                                      module,
                                      max_diff_lines=ctx["max_diff_lines"])
        
    if verr:
        print(f"  SKIP (invalid edit): {verr}")
        skipped.append(f"{full_key}: {verr}")
        _db_set(report_path, finding, db.conf.STATUS_FAILED, actor=actor,
                reason=f"invalid edit: {verr}")
        return None

    if ctx.get("propose") and len(parsed) > 2:
        print(f"  ⚠ propose: {len(parsed)} files — non-local patch; "
              f"verify build and callers before merge")
    
    explanation = "; ".join(e.get("explanation", "") for _, e in parsed
                            if e.get("explanation"))
    commit_subject = verdict.get("commit_subject", "")
    rels = [str(p.relative_to(pp.repo_path)) for p, _ in parsed]
    commit_msg = build_commit_msg(finding, ", ".join(rels), reason, explanation,
                                   commit_subject=commit_subject,
                                   module=module)
    saved = _save_proposal(
                   report_path, 
                   finding, 
                   parsed, 
                   commit_msg, 
                   reason,
                   runid=ctx["check_runid"], 
                   fix_runid=ctx["fix_runid"],
                   commit_subject=commit_subject)

    if not saved:
        print(f"  SKIP: proposal not saved ({db.finding_key_str(finding)})")
        skipped.append(f"{full_key}: proposal save failed")
        return None
    
    _db_set(report_path, 
            finding, 
            db.conf.STATUS_PROPOSED, 
            actor=actor, 
            reason=reason)
    return {"edits": parsed, 
            "reason": reason, 
            "explanation": explanation,
            "commit_msg": commit_msg, 
            "commit_subject": commit_subject,
            "source": "llm", 
            "dt": None}


def _typical_local(engine: str, lang: str) -> str:
    rows = db.fix_patterns(engine, lang)
    return "\n".join(f"  - {r['descr']}" for r in rows) or "  - (none configured)"


def _never_edit() -> str:
    dirs, files = db.proj_excludes()
    parts = [f"{d}/" for d in sorted(dirs)] + sorted(files)
    return ", ".join(parts) or "(nothing excluded)"


def _read_context(module: str, 
                  check_engine: str,
                  files: list[Path]) -> tuple[str | None, list[tuple[str, str]]]:
    """Прочитать _types.h (если есть) и исходники. Ничего не рендерит."""
    pp = ProjectPaths.current()
    types_text = None
    tp = pp.types_digest_path(module, check_engine)
    if tp.is_file():
        try:
            types_text = tp.read_text(encoding="utf-8")
        except OSError:
            pass
    out: list[tuple[str, str]] = []
    for f in files:
        try:
            out.append((str(f.relative_to(pp.repo_path)),
                        f.read_text(encoding="utf-8")))
        except (UnicodeDecodeError, OSError):
            continue
    return types_text, out


def _dump_prompt(ctx: dict,
                 module: str,
                 finding: dict, 
                 system: str, 
                 user: str) -> None:
    d = ProjectPaths.current().fix_prompt_dump_path(module, ctx["engine"])
    key = db.finding_key_str(finding).replace("/", "-")
    try:
        d.mkdir(parents=True, exist_ok=True)
        stem = f"{ctx['fix_runid']}_{key}"
        (d / f"{stem}.system.txt").write_text(system, encoding="utf-8")
        (d / f"{stem}.user.txt").write_text(user, encoding="utf-8")
    except OSError as exc:
        print(f"  warn: prompt dump failed: {exc}", file=sys.stderr)


def _file_links(module: str) -> str:
    rows = db.module_file_links(module)
    if not rows:
        return "(none — single-file edits only)"
    lines = [f"{a} -> {b}" for a, b in rows]
    for f, n in sorted(db.outside_includers(module).items()):
        lines.append(f"{f}: included by {n} file(s) OUTSIDE this module")
    return "\n".join(lines)


def _ask_classifier(finding: dict, 
                    module: Path, 
                    files: list[Path],
                    args, model: str, 
                    ctx: dict):
    """Return (verdict_dict, None) or (None, error_string)."""

    chunk_usage: dict = {}

    subs = {**ctx["prompt_subs"]}

    # can't send MAX_DIFF, FILE_LINKS in propose mode!
    if ctx.get("propose"):
        subs.pop("MAX_DIFF", None)
        subs.pop("MAX_FILES", None)
    else:
        subs["FILE_LINKS"] = _file_links(module)

    from promptbuilder import builder
    pb = builder()
    system = pb.classify_system(propose=ctx.get("propose", False),
                                lang=ctx["lang"], 
                                data=subs,
                                strict=ctx["prompt_strict"])
    
    types_text, texts = _read_context(module, 
                                      ctx["check_engine"], 
                                      files)
    
    user_content = pb.fix_user(module=module, 
                               finding=finding, 
                               files=texts,
                               types_text=types_text,
                               budget=ctx["max_source"], 
                               lang=ctx["lang"])
    c, l = measure(system, user_content)
    ctx["usage"]["chars"] += c
    ctx["usage"]["lines"] += l

    if ctx["dump_prompt"]:
        _dump_prompt(ctx, module, finding, system, user_content)

    # volume BEFORE the network call: a failed request (400/timeout)
    # still counts what it was about to send
    try:
        db.llmrun_add_volume(ctx["fix_runid"], 0, 0, c, l)
    except Exception as exc:  # noqa: BLE001
        handle_error(exc, "volume stats write failed")

    messages = [{"role": "system", "content": system},
                {"role": "user",   "content": user_content}]
    try:
        raw = llm.chat_once(args.base_url, 
                            model, 
                            messages,
                            temperature=ctx["fix_temp"],
                            json_mode=True,
                            usage_out=chunk_usage)
    except llm.ContextOverflow as exc:
        return None, ("context overflow: "
                      + llm.overflow_hint(exc, "fix", "max_source_chars",
                                          ctx["max_source"]))
    except llm.RequestException as exc:
        return None, f"LLM: {exc}"

    add_chunk_usage(ctx["usage"], chunk_usage)
    
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL)
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        raw = raw[start:end + 1]

    try:
        return json.loads(raw, strict=False), None
    except json.JSONDecodeError as exc:
        ctx.setdefault("bad_json", []).append((finding.get("id", "?"), str(exc), raw))
        return None, f"bad JSON: {exc}"


def _save_proposal(report_path: Path, 
                   finding: dict,
                   parsed: list[tuple[Path, dict]],
                   commit_msg: str, 
                   reason: str,
                   runid: int, 
                   fix_runid: int,
                   commit_subject: str = "") -> bool:

    pp = ProjectPaths.current()
    key = ProjectPaths.report_key(report_path)
    proposal_edits = []

    for p, e in parsed:
        try:
            sha256 = hashlib.sha256(
                p.read_text(encoding="utf-8").encode()).hexdigest()
        except OSError:
            sha256 = ""
        proposal_edits.append({
            "file": str(p.relative_to(pp.repo_path)),
            "old_snippet": e["old_snippet"],
            "new_snippet": e["new_snippet"],
            "explanation": e.get("explanation", ""),
            "count": int(e.get("count", 1)),
            "file_sha256": sha256,
        })
    try:
        return db.save_proposal(
                         key, 
                         finding,
                         edits=proposal_edits,
                         commit_msg=commit_msg, 
                         reason=reason,
                         runid=runid, 
                         fix_runid=fix_runid,
                         commit_subject=commit_subject)
    except Exception as exc:  # noqa: BLE001
        handle_error(exc, "proposal save failed")
        return False


def _edits_diff(edits: list[tuple[Path, dict]]) -> str:
    return make_diff([(p, e["old_snippet"], e["new_snippet"],
                       int(e.get("count", 1))) for p, e in edits])


def _ticket_id(key: str, finding: dict) -> int | None:
    """Тикет трекера для имени ветки. Best-effort: нет ссылки — None."""
    try:
        iid = db.issue_id_by_key(key, finding)
        if iid is None:
            return None
        link = db.remote_link(iid)
        if link and not link["dry"] and link["remote_id"]:
            return int(link["remote_id"])
    except Exception as exc:  # noqa: BLE001
        handle_error(exc, "ticket id lookup")
    return None


def _commit_finding(outcome: dict, finding: dict, full_key: str,
                    report_path: Path, key: str, reason: str,
                    args, ctx: dict,
                    applied: list[dict], skipped: list[str]) -> None:
    """--apply: фикс-узел, коммит с верификацией, запись статуса.
    Провал коммита — статус failed, прогон не падает."""
    pp = ProjectPaths.current()
    ticket_id = _ticket_id(key, finding)

    ctx["seq"] += 1
    chunk_id, local_id = db.issue_key(finding)
    fix = ctx["baseline"].child(chunk_id, local_id,
                                fix_runid=ctx["fix_runid"],
                                seq=ctx["seq"], ticket_id=ticket_id)
    branch = fix.ref

    verify = None
    if ctx.get("verify_on_commit") and ctx.get("verify_targets"):
        ctx["log_dir"].mkdir(parents=True, exist_ok=True)
        verify = fix.verifier(ctx["verify_targets"], log_dir=ctx["log_dir"])

    try:
        res = commit_with_retries(fix=fix, 
                                  finding=finding, 
                                  args=args, 
                                  ctx=ctx,
                                  edits=outcome["edits"],
                                  subject=outcome.get("commit_subject", ""),
                                  reason=reason,
                                  explanation=outcome["explanation"],
                                  verify=verify)
        
    except RuntimeError as exc:
        msg = str(exc)
        print(f"  SKIP: {msg}")
        skipped.append(f"{full_key}: {msg}")
        fail_reason = f"commit/verify failed: {msg.splitlines()[0]}"
        detail = _verify_error_excerpt(msg)
        if detail:
            fail_reason += "\n" + detail
        _db_set(report_path, finding, db.conf.STATUS_FAILED,
                actor=transition_state_machine.ACT_COMMIT, reason=fail_reason)
        return

    explanation = res["explanation"]
    files = res["files"]
    print(f"  COMMITTED {res['sha']}  {branch}  {', '.join(files)}")
    applied.append({
        "id": finding.get("id", "?"),
        "section": finding["section"],
        "sha": res["sha"],
        "branch": branch,
        "file": ", ".join(files),
        "summary": finding["text"].splitlines()[0][:70],
        "edits": [{"file": str(p.relative_to(pp.repo_path)),
                   "explanation": e.get("explanation", ""),
                   "count": int(e.get("count", 1))} for p, e in res["edits"]],
    })
    _db_set(report_path, 
            finding, 
            db.conf.STATUS_FIXED,
            actor=transition_state_machine.ACT_COMMIT, 
            reason=reason,
            fix_branch=branch, 
            fix_commit=res["sha"],
            fix_subject=res["subject_line"], 
            fix_runid=ctx["fix_runid"])
    _notify_tracker_commit(report_path, 
                           finding, 
                           full_key, 
                           res["sha"], 
                           branch,
                           files, 
                           reason, 
                           explanation, 
                           _edits_diff(res["edits"]))


def _apply_or_report(outcome: dict, 
                     finding: dict, 
                     full_key: str,
                     module: Path, 
                     report_path: Path,
                     args, ctx: dict,
                     applied: list[dict], 
                     skipped: list[str]) -> None:
    """Show diff; in --apply mode: confirm, commit, record status.

    This is the ONLY place where dry-run/commit/reject logic lives,
    so cached and LLM outcomes cannot diverge.
    """

    key = ProjectPaths.report_key(report_path)
    explanation = outcome["explanation"]
    diff = _edits_diff(outcome["edits"])

    header = (f"  LOCAL (cached {outcome['dt']}): {explanation}"
              if outcome["source"] == "cached" else f"  LOCAL: {explanation}")
    print(header)
    for line in diff.splitlines():
        print(f"    {line}")

    if not args.apply:
        suffix = (f"cached proposal from {outcome['dt']}"
                  if outcome["source"] == "cached"
                  else "not applied (saved as proposal)")
        print(f"  [dry-run] {suffix}")
        _notify_tracker_proposal(report_path, finding, full_key, explanation, diff)
        ctx["ready"] += 1
        ctx["proposed"].append(full_key)
        return

    _commit_finding(outcome, finding, full_key, report_path, key,
                    outcome["reason"], args, ctx, applied, skipped)
    

def _verify_error_excerpt(msg: str, limit: int = 12) -> str:
    """Diagnostic lines only: the first line of a verify failure is
    just 'test-<proj> failed:' and carries no information."""
    keep = [ln for ln in msg.splitlines()
            if " error:" in ln or "Assertion" in ln
            or ln.startswith("FAILED")]
    return "\n".join(keep[:limit])

    
def _handle_finding(idx: int, total: int, finding: dict,
                    module: Path, report_path: Path, files: list[Path],
                    args, model: str, ctx: dict,
                    applied: list[dict], skipped: list[str],
                    needs_review: list[dict]) -> None:
    """Classify one finding and either report it or commit a fix.

    Pipeline:
      _print_finding_header  -> display
      _resolve_edits         -> cached proposal or LLM (returns outcome)
      _apply_or_report       -> dry-run print / apply commit / reject
    """

    full_key = _print_finding_header(finding, idx, total, ctx.get("check_runid", 0))
    if not files:
        print("  SKIP: no source files to work with")
        skipped.append(finding.get("id", "?") + ": no files")
        return

    outcome = _resolve_edits(finding, full_key, module, report_path, files,
                             args, model, ctx, needs_review, skipped)
    if outcome is None:
        return

    _apply_or_report(outcome, finding, full_key, module, report_path,
                     args, ctx, applied, skipped)
    

def _write_fix_report(label: str, 
                      module: str,
                      source_report: Path, 
                      started: datetime,
                      duration: float, 
                      ctx: dict, args,
                      applied: list[dict], 
                      skipped: list[str],
                      needs_review: list[dict], 
                      sysinfo: dict) -> Path:
    """Отчёт fix-прогона: reports/<attach>/fix/. Раскладку даёт paths."""

    pp = ProjectPaths.current()
    out_dir = pp.fix_path(module, ctx["engine"]);
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = started.strftime("%Y-%m-%d_%H-%M-%S")
    suffix = "_commit" if args.apply else ""
    out_path = out_dir / f"{ctx['fix_runid']}_{ts}{suffix}.md"

    header = format_header_md(
        f"AI fix report: {label}",
        model=ctx.get("model", ""),
        base_url=args.base_url,
        started=started,
        duration=duration,
        step_durs=ctx.get("finding_durs", []),
        usage=ctx["usage"],
        sysinfo=sysinfo,
    )

    mode = "apply" if args.apply else "dry-run"
    body: list[str] = [
        f"**Source report:** `{rel_display(source_report)}`\n",
        f"**Mode:** {mode}\n",
        f"**Engines:** check={ctx['check_engine']} fix={ctx['engine']}",
        f"**FIXLIST:** `{args.only or '*'}`\n\n",
        "## Summary\n\n",
        f"- applied: {len(applied)}\n",
        f"- ready (validated, not committed): {ctx.get('ready', 0)}\n",
        f"- skipped: {len(skipped)}\n",
        f"- needs review: {len(needs_review)}\n\n",
    ]

    if applied:
        body.append("## Applied\n\n")
        for c in applied:
            body.append(f"- **{c['id']}** → `{c['branch']}` "
                        f"(`{c['sha']}`): {c['summary']}\n")
            for e in c.get("edits", []):
                cnt = e.get("count", 1)
                cnt_s = f" (x{cnt})" if cnt > 1 else ""
                body.append(f"  - `{e['file']}`{cnt_s}: "
                            f"{e.get('explanation', '')}\n")
        body.append("\n")

    if ctx.get("ready", 0) and not args.apply:
        body.append("## Ready (validated, not committed)\n\n")
        body.append("These findings were classified as `local` and "
                    "validated; run `make ai-fix-commit-<proj>` "
                    "(or `AI_FIX_REFETCH=1` to reclassify) to apply.\n\n")

    if needs_review:
        body.append("## Needs human thought\n\n")
        for n in needs_review:
            v = n["verdict"]
            head = n["text"].splitlines()[0][:100]
            body.append(f"### {n.get('id', '?')}: {head}\n\n")
            if v.get("reason"):
                body.append(f"**Why:** {v['reason']}\n\n")
            if v.get("direction"):
                body.append(f"**Direction:** {v['direction']}\n\n")
            body.append(f"<details><summary>Full finding</summary>\n\n"
                        f"{n['text']}\n\n</details>\n\n")

    if skipped:
        body.append("## Skipped\n\n")
        for s in skipped:
            body.append(f"- {s}\n")
        body.append("\n")

    if ctx.get("no_edits"):
        body.append("## Verdicts without edits\n\n")
        for fid, v in ctx["no_edits"]:
            body.append(f"### {fid}\n\n```json\n"
                        f"{json.dumps(v, indent=2, ensure_ascii=False)}\n```\n\n")

    if ctx.get("bad_json"):
        body.append("## Raw invalid JSON responses\n\n")
        for fid, err_msg, raw_txt in ctx["bad_json"]:
            body.append(f"### {fid}: {err_msg}\n\n")
            body.append(f"```json\n{raw_txt}\n```\n\n")


    out_path.write_text(header + "".join(body), encoding="utf-8")

    moved = rotate_reports(out_dir)
    if moved:
        print(f"[ai-fixer] rotated {len(moved)} older fix report(s) "
              f"-> {rel_display(out_dir)}/hist/", file=sys.stderr)
    return out_path

def _prepare_run() -> dict:
    """One-time setup: machine snapshot + accumulator state.
    Каталоги fix создаются по месту: модуль/движок здесь ещё неизвестны."""
    
    base_branch = base_sha = None

    ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")

    sysinfo = system_info()
    try:
        ProjectPaths.global_machine_info_path.parent.mkdir(parents=True, exist_ok=True)
        ProjectPaths.global_machine_info_path.write_text(
            json.dumps(sysinfo, indent=2, ensure_ascii=False),
                encoding="utf-8")
    except OSError as exc:
         handle_error(exc, "[ai-fixer] warn: cannot write _machine.json")

    return {
        "base_branch": base_branch,
        "base_sha": base_sha,
        "ts": ts,
        "sysinfo": sysinfo,
        "all_usage": new_usage(),
        "created_all": [],
        "projects_done": 0
    }

def _issue_key_or_none(finding: dict) -> tuple[int, int] | None:
    try:
        return db.issue_key(finding)
    except (ValueError, TypeError):
        return None


def _confirm_selection(findings: list[dict], args) -> bool:
    """Optional human gate between selection and the first LLM call.
    Prompts only on a tty; scripts/CI pass through untouched."""
    if not getattr(args, "confirm", False):
        return True
    if not sys.stdin.isatty():
        print("  warn: --confirm requested but stdin is not a tty; "
              "proceeding without prompt", file=sys.stderr)
        return True
    try:
        ans = input(f"  proceed with {len(findings)} finding(s)? [Y/n] ")
    except EOFError:
        return True
    return ans.strip().lower() not in ("n", "no")
    

def _filter_findings(report_path: Path, args) -> list[dict]:
    """FIXLIST (адресация из fixlist_mapping) + --limit + eligibility
    из transition_status. Знание о статусах здесь не живёт."""
    
    from db import fixlist_mapping as fm

    key = ProjectPaths.report_key(report_path)
    findings = iter_findings(report_path, 0)
    module = args.module or _module_of_report(report_path, MODULE_ROOT)

    try:
        rid = db.report_runid(key) or 0
    except Exception as exc:  # noqa: BLE001
        handle_error(exc, f"resolve report.run_id for {key}")
        rid = 0

    ids = fm.select(module, args.only, report_key=key)
    if ids is not None:
        # находки из .md несут только (chunk, local) — мост через mapping
        want = {(k.chunk_id, k.local_id) for k in fm.keys_of(ids).values()}
        selected = [f for f in findings if _issue_key_or_none(f) in want]
        if not selected:
            print(f"  warn: FIXLIST matched nothing: {args.only!r}",
                  file=sys.stderr)
            all_ids = fm.select(module, "*", report_key=key) or []
            sample = list(fm.keys_of(all_ids[:5]).values())
            if sample:
                hint = ", ".join(f"{k.stable} ({k.numeric})"
                                    for k in sample)
                print(f"  keys in this report: {hint} …", file=sys.stderr)
            print("  forms: R/C/L, R/C-C/L, R/C/L-L, R/C/*, R/*/*, "
                    "C/L, C/*, graph/L, *", file=sys.stderr)
            print("  no findings match FIXLIST")
            return []
        findings = selected
    elif args.limit:
        findings = findings[:args.limit]

    if not findings:
        print("  no findings to process")
        return []

    actor = transition_state_machine.fix_actor(args)
    eligible = transition_state_machine.eligible_statuses(actor)
    if getattr(args, "force_propose", False):
        eligible = set(eligible) | {db.conf.STATUS_ANALYZE,
                                    db.conf.STATUS_NO_ACTION}

    statuses = transition_state_machine.report_statuses(key)

    kept: list[dict] = []
    skipped: list[str] = []
    skipped_keys: dict[str, list[str]] = {}
    for f in findings:
        k = _issue_key_or_none(f)
        st = statuses.get(k, db.conf.STATUS_ADDED) if k else db.conf.STATUS_ADDED
        if st in eligible:
            kept.append(f)
        else:
            skipped.append(st)
            skipped_keys.setdefault(st, []).append(
                f"{rid}/{k[0]}/{k[1]}" if k else "?")

    if skipped:
        from collections import Counter
        detail = ", ".join(f"{s}×{n}" for s, n in sorted(Counter(skipped).items()))
        print(f"  skip {len(skipped)} not eligible for '{actor}' ({detail})",
              file=sys.stderr)
        for st in sorted(skipped_keys):
            text = db.status_proposals(st, project=module,
                                       keys=",".join(skipped_keys[st]))
            if text:
                print(f"    {st}: {text}", file=sys.stderr)
    if not kept:
        print(f"  nothing eligible for '{actor}'")

    if kept:
        print(f"  selected {len(kept)} finding(s) for '{actor}':")
        for f in kept:
            k = _issue_key_or_none(f)
            fkey = f"{rid}/{k[0]}/{k[1]}" if k else "?"
            st = statuses.get(k, db.conf.STATUS_ADDED) if k else db.conf.STATUS_ADDED
            title = f["text"].splitlines()[0][:72] if f.get("text") else ""
            print(f"    {fkey:<12} {st:<14} [{f['section']}] {title}")
    return kept


def _build_ctx(args, model: 
               str, state: dict) -> dict:
    """Per-module accumulator + params from DB."""

    max_source = db.get_param("fix", "max_source_chars", MAX_SOURCE_CHARS)
    max_diff = db.get_param("fix", "max_diff_lines", MAX_DIFF_LINES)
    fix_temp = db.get_param("fix", "temperature", 0.0)
    verify_targets = [t.strip() for t in db.get_param(
        "fix", "verify_targets",
        "test-{module},analyze-{module}").split(",") if t.strip()]
    
    verify_on_commit = db.get_param("fix", "verify_on_commit", True)
    engine = db.get_param("fix", "engine", "chunk")
    lang = db.get_param("fix", "lang", "en")

    subs = {
        "MAX_DIFF":      db.get_param("fix", "max_diff_lines", MAX_DIFF_LINES),
        "MAX_FILES":     db.get_param("fix", "rule_strict_maxfiles", 2),
        "REASON_MAX":    db.get_param("fix", "reason_max_chars", 200),
        "SUBJECT_MAX":   db.get_param("fix", "subject_max_chars", 60),
        "SNIPPET_LINES": db.get_param("fix", "snippet_max_lines", 3),
        "CODE_LANGUAGE": db.get_param("fix", "code_language", "C/C++"),
        "PROJECT_KIND":  db.get_param("fix", "project_kind",
                                      "small systems library"),
        "TYPICAL_LOCAL": _typical_local(engine, lang),
        "NEVER_EDIT":    _never_edit(),
    }

    return {
        "run_id": state["fix_runid"],
        "fix_runid": state["fix_runid"],
        "check_runid": 0,  # fill in в _process_project
        "base_sha": state["base_sha"],
        "base_branch": state["base_branch"],
        "seq": 0,
        "ready": 0,
        "model": model,
        "usage": new_usage(),
        "finding_durs": [],
        "max_source": max_source,
        "max_diff_lines": max_diff,
        "fix_temp": fix_temp,
        "propose": getattr(args, "propose", False),
        "proposed": [],
        "verify_targets": verify_targets,
        "verify_on_commit": verify_on_commit,
        "engine": engine,
        "lang": db.get_param("fix", "lang", "en"),
        "prompt_subs": subs,
        "dump_prompt": db.get_param("fix", "dump_prompt", "0") == "1",
        "prompt_strict": db.get_param("fix", "prompt_strict", "1") == "1",
    }

def _process_project(label: str, 
                     report_path: Path, 
                     module: str,
                     findings: list[dict], 
                     args, model: str,
                     ctx: dict, 
                     state: dict) -> None:
    """Iterate findings, then print summary and persist outputs."""

    state["projects_done"] += 1
    merge_usage(state["all_usage"], ctx["usage"])
    applied: list[dict] = []
    skipped: list[str] = []
    needs_review: list[dict] = []

    started = datetime.now()
    t0 = time.perf_counter()
    key = ProjectPaths.report_key(report_path)

    try:
        report_runid = db.report_runid(key)
    except Exception as exc:  # noqa: BLE001
        print(f"  warn: cannot resolve report.run_id: {exc}",
              file=sys.stderr)
        report_runid = 0

    pp = ProjectPaths.current()
    ctx["check_runid"] = report_runid or 0
    ctx["check_engine"] = db.project_engine(module)
    ctx["repo_root"] = pp.repo_path
    ctx["log_dir"] = pp.fix_logs_path(module, ctx["engine"])

    info = db.report_base(key) or {}
    refresh = bool(getattr(args, "refetch", False)
                   or getattr(args, "propose", False))
    if refresh:
        base_sha = head_sha()
        db.update_report_base(key, base_sha)
    else:
        base_sha = info.get("base_sha") or head_sha()

    rid = info.get("run_id") or ctx["check_runid"]
    base = FixTreeId(pp, module, rid)
    baseline = base.pin(base_sha, reset=refresh)
    ctx["baseline"] = base

    ctx["base_sha"], ctx["base_branch"], ctx["check_runid"] = base_sha, baseline, rid

    oc, ol = wc_files(gather_files(module))

    ctx["usage"]["origin_chars"] = oc
    ctx["usage"]["origin_lines"] = ol
    try:
        db.llmrun_add_volume(ctx["fix_runid"], oc, ol, 0, 0)
    except Exception as exc:  # noqa: BLE001
        handle_error(exc, "[ai-fixer]: volume stats write failed")

    for idx, finding in enumerate(findings, 1):
        t_finding = time.perf_counter()
        files = gather_context_files(finding, module)

        _handle_finding(idx, 
                        len(findings), 
                        finding, 
                        module,
                        report_path, 
                        files, 
                        args, 
                        model, 
                        ctx,
                        applied, skipped, needs_review)
        ctx["finding_durs"].append(time.perf_counter() - t_finding)
        
    dt = time.perf_counter() - t0

    merge_usage(state["all_usage"], ctx["usage"])

    report_out = _write_fix_report(label, 
                                   module,
                                   report_path, 
                                   started, 
                                   dt,
                                   ctx, 
                                   args, 
                                   applied, 
                                   skipped,
                                   needs_review, 
                                   state["sysinfo"])
    
    _print_project_summary(label, ctx, applied, skipped, needs_review,
                           dt, report_out)

    if not args.apply and ctx.get("proposed"):
        _print_dry_run_hint(module, ctx)

    if applied:
        _print_applied_branches(applied, ctx["base_branch"], ctx["run_id"])
        log_path = _write_json_log(label, 
                                   module,
                                   state["ts"], 
                                   ctx, 
                                   dt,
                                   applied, 
                                   skipped, 
                                   needs_review)
        print(f"[ai-fixer] json log:    {rel_display(log_path)}")
        state["created_all"].append((label, ctx["run_id"], applied))

    if needs_review:
        _print_needs_review(needs_review)

def _print_project_summary(label: str, ctx: dict,
                           applied: list[dict], skipped: list[str],
                           needs_review: list[dict], dt: float,
                           report_out: Path) -> None:
    print(f"\n[ai-fixer] {label}:  "
          f"{len(applied)} applied,  "
          f"{ctx['ready']} ready (not committed),  "
          f"{len(skipped)} skipped,  "
          f"{len(needs_review)} needs review, {dt:.1f}s,  "
          f"{volume_str(ctx['usage'])},  "
          f"{ctx['usage']['prompt_tokens']:,} in / "
          f"{ctx['usage']['completion_tokens']:,} out")
    print(f"[ai-fixer] report: {rel_display(report_out)}")


def _print_dry_run_hint(module: str,
                        ctx: dict) -> None:
    ids = ",".join(ctx["proposed"])
    n = len(ctx["proposed"])
    print(f"\n[ai-fixer] {n} fix(es) ready to commit for {module}:")
    print(f"    make ai-fix-commit-{module} FIXLIST=\"{ids}\"")
    print("  or commit all proposed (no FIXLIST):")
    print(f"    make ai-fix-commit-{module}")
    print("  discard and reclassify with LLM:")
    print("    make ai-fix-log FIXLIST=\"<id>\" AI_FIX_REFETCH=1")


def _print_applied_branches(applied: list[dict], base_branch: str,
                            run_id: int) -> None:
    print(f"\n[ai-fixer] {len(applied)} fix branch(es) (fix_runid={run_id}):")

    for c in applied:
        print(f"\n  {c['branch']}")
        print(f"    id:       {c['id']}")
        print(f"    summary:  {c['summary']}")
        print(f"    inspect:  git show {c['sha']}")
        print(f"    merge:    git merge --no-ff {c['branch']}")
        print(f"    reject:   git branch -D {c['branch']}")

    shas = " ".join(c["sha"] for c in applied)
    branches = " ".join(c["branch"] for c in applied)
    merge_lines = "\n    ".join(
        f"git merge --no-ff {c['branch']}" for c in applied)
    print(f"\n[ai-fixer] from '{base_branch}', inspect all at once:")
    print(f"    git show {shas}")
    print(f"\n[ai-fixer] from '{base_branch}', merge in order:")
    print(f"    {merge_lines}")
    print("\n[ai-fixer] reject all:")
    print(f"    git branch -D {branches}")


def _print_needs_review(needs_review: list[dict]) -> None:
    print(f"\n=== Needs human thought ({len(needs_review)}) ===")
    for i, item in enumerate(needs_review, 1):
        v = item["verdict"]
        print(f"[{i}] id={item.get('id', '?')}  "
              f"{item['text'].splitlines()[0][:100]}")
        if v.get("reason"):
            print(f"    why: {v['reason']}")
        if v.get("direction"):
            print(f"    direction: {v['direction']}")


def _write_json_log(label: str, 
                    module: str,
                    ts: str, 
                    ctx: dict, 
                    dt: float,
                    applied: list[dict], 
                    skipped: list[str],
                    needs_review: list[dict]) -> Path:
    
    log_path = ProjectPaths.current().fix_log_file(
        module, ctx["engine"], ctx["fix_runid"], ts, label)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(json.dumps({
        "label": label,
        "module": module,
        "base_branch": ctx["base_branch"],
        "base_sha": ctx["base_sha"],
        "fix_runid": ctx["fix_runid"],
        "check_runid": ctx.get("check_runid", 0),
        "started": ts,
        "duration_sec": round(dt, 1),
        "fixes": applied,
        "skipped": skipped,
        "needs_review": [
            {"id": n.get("id"), "section": n["section"],
             "text": n["text"],
             "reason": n["verdict"].get("reason"),
             "direction": n["verdict"].get("direction")}
            for n in needs_review
        ],
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    return log_path

def _print_final_summary(state: dict) -> None:
    if state["created_all"]:
        print("\n[ai-fixer] all branches from this run:")
        for label, _run_id, applied in state["created_all"]:
            for c in applied:
                print(f"  {c['branch']:<32}  {label:<8}  id={c['id']}")
        print(f"[ai-fixer] return to base:  git checkout "
              f"{state['base_branch'] or 'master'}")

    # Per-module lines already carry the numbers; a run total adds
    # information only when several projects were aggregated.
    if state.get("projects_done", 0) > 1:
        print("\n" + usage_line("ai-fixer", state["all_usage"]))


def _run_job(args, jobs: list[tuple[str, Path, str]]) -> tuple[int, dict]:
    """jobs: (label, report_path, module). label — для печати/llmruns.name,
    module — ИМЯ из projmodules, ключ во всех db-вызовах и путях."""

    state = _prepare_run()
    state["model"] = None
    actor =  transition_state_machine.fix_actor(args)
    needs_llm = actor in ( transition_state_machine.ACT_CLASSIFY,  
                          transition_state_machine.ACT_PROPOSE)

    for label, report_path, module in jobs:
        key = ProjectPaths.report_key(report_path)
        print(f"\n--- {label}: {rel_display(report_path)} ---")
        _ensure_baseline(report_path, module)
        findings = _filter_findings(report_path, args)
        if not findings:
            continue                      # LLM ещё не трогали

        if not _confirm_selection(findings, args):
            raise SystemExit(130)         # как ctrl-c: до llmrun_start

        try:
            report_runid = db.report_runid(key) or 0
        except Exception as exc:  # noqa: BLE001
            handle_error(exc, "cannot resolve report.run_id")
            report_runid = 0

        runid = db.llmrun_start(
            kind="fix", 
            actor=actor, 
            url=args.base_url,
            name=label if actor !=  transition_state_machine.ACT_COMMIT
            else f"{label} (cached)")

        db.llmrun_set_baseline(runid, report_runid or None)
        state["fix_runid"] = runid
        print(f"[ai-fixer] runid={runid} ({label})", file=sys.stderr)

        if needs_llm and state["model"] is None:
            
            llm.check_health(args.base_url)
            state["model"] = llm.resolve_model(args.base_url, args.model)
            print(f"[ai-fixer] endpoint={args.base_url} "
                  f"model={state['model']}", file=sys.stderr)
        db.llmrun_set_model(runid, state["model"] or "(cached)")

        model = state["model"] or "(cached)"
        ctx = _build_ctx(args, model, state)
        status = "ok"
        try:
            _process_project(label, 
                             report_path, 
                             module, 
                             findings,
                             args, 
                             model, 
                             ctx, 
                             state)
        except BaseException:
            status = "failed"
            raise
        finally:
            db.llmrun_finish(runid, status=status,
                             in_tokens=ctx["usage"]["prompt_tokens"],
                             out_tokens=ctx["usage"]["completion_tokens"],
                             requests=ctx["usage"]["requests"])

    _print_final_summary(state)
    return 0, state["all_usage"]


def _notify_tracker_commit(report_path, 
                           finding, 
                           full_key, 
                           sha, 
                           branch,
                           files, 
                           reason, 
                           explanation, 
                           diff) -> None:
    try:
        key = ProjectPaths.report_key(report_path)

        import tracker_common
        iid = db.issue_id_by_key(key, finding)
        if iid is None:
            return
        web = remote_web_url()
        sha_md = f"[`{sha}`]({web}/commit/{sha})" if web else f"`{sha}`"
        patch = commit_patch(sha) or diff   # fallback: proposal, если git недоступен
        
        body = (f"**ai-checker: committed**  `{full_key}`\n\n"
            f"status → fixed\n"
            f"commit {sha_md} on `{branch}`\n"
            f"files: {', '.join(files)}\n\n"
            f"**Reason:** {reason}\n"
            f"**Change:** {explanation}\n\n"
            f"```diff\n{patch}\n```\n")
        tracker_common.comment_ticket(iid, body, new_status=db.conf.STATUS_FIXED)
    except Exception as exc:  # noqa: BLE001
        handle_error(exc, "tracker comment failed")

def _notify_tracker_proposal(report_path, 
                             finding, 
                             full_key,
                             explanation, 
                             diff) -> None:
    try:
        key = ProjectPaths.report_key(report_path)

        import tracker_common
        iid = db.issue_id_by_key(key, finding)
        if iid is None:
            return
        body = (f"**ai-checker: fix proposed automatically**  "
                f"`{full_key}`\n\n"
                f"status → proposed-to-fix (not committed yet)\n"
                f"**Change:** {explanation}\n\n"
                f"```diff\n{diff}\n```\n")
        tracker_common.comment_ticket(iid, body,
                                      new_status=db.STATUS_PROPOSED)
    except Exception as exc:  # noqa: BLE001
        handle_error(exc, "tracker comment failed")


def _report_of_run(module: str, runid: int) -> Path | None:
    """Отчёт КОНКРЕТНОГО прогона. rglob по каталогу модуля: движок
    этого прогона может отличаться от текущего (checker: 599 chunk,
    601 ast), а hist/ — отчёт мог быть ротирован. Коллизия с fix-отчётом
    невозможна: runid общий счётчик llmruns."""
    d = ProjectPaths.current().module_report_path(module)
    hits = sorted(d.rglob(f"{runid}_*.md")) if d.is_dir() else []
    return hits[-1] if hits else None


def _run(args) -> int:
    pp = ProjectPaths.current_or_none()
    if pp is None:
        sys.exit("ERROR: no current project; "
                 "make ai-global-attach PROJPATH=<dir> PROJNAME=<name>")
    load_db(pp.db_path)
    if args.limit is None:
        args.limit = db.get_param("fix", "default_limit", DEFAULT_LIMIT)

    args.base_url = llm.resolve_url(args.base_url)   # без сети

    jobs = _resolve_jobs(args)

    lock_fd = acquire_lock()
    try:
        rc, _usage = _run_job(args, jobs)
        for proj_name in db.known_modules():
            try:
                import tracker_common
                tracker_common.sync_statuses(proj_name)
            except Exception as exc:  # noqa: BLE001
                print(f"[ai-fixer] warn: tracker sync {proj_name}: {exc}",
                        file=sys.stderr)
        return rc
    finally:
        release_lock(lock_fd)


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Apply local-only fixes from an ai-checker report.")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--all", action="store_true",
                   help="latest report of every module (default)")
    g.add_argument("--module", help="latest report of one module")
    g.add_argument("--file", help="latest _files/ report for a source file")
    g.add_argument("--report", help="explicit report path")

    ap.add_argument("--model", default="")
    ap.add_argument("--base-url", default="")
    
    ap.add_argument("--apply", action="store_true",
                    help="write edits + commit to a fix branch "
                         "(default: dry-run)")
    ap.add_argument("--limit", type=int, default=None,
                    help="max findings when --only is not set "
                         "(default: params fix.default_limit; 0 = unlimited)")
    ap.add_argument("--only", default="",
                    help="FIXLIST: '1/1, 1/3-5, 1/1001-1011, 1/*, *'. "
                         "chunk/local; local>=1000 = Мелочи. default: all")
    ap.add_argument("--reprocess", action="store_true",
                    help="ignore cached proposals for findings already "
                         "processed; terminal statuses stay ineligible "
                         "(use ai-reopen), analyze-by-dev/no-action use "
                         "--propose")
    ap.add_argument("--propose", action="store_true",
                    help="force a patch proposal even for analyze-by-dev/"
                         "no-action findings (override classifier refusal)")
    ap.add_argument("--force-propose", action="store_true",
                    help="with --propose: also reopen analyze-by-dev and "
                         "no-action findings (failed stays manual)")
    ap.add_argument("--refetch", action="store_true",
                    help="ignore cached proposal; re-query the LLM")
    ap.add_argument("--confirm", action="store_true",
                    help="after printing the FIXLIST selection, pause "
                         "for [Y/n] on a tty before any LLM call")

    return _run(ap.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())

