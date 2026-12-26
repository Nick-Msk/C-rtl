"""Inspect ai-checker/config/check.db. Read-only."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime

import db
import db.conf
import gitutil
import tracker_common
from common import rel_display
from db.bootstrap import load_db
from paths import MODULE_ROOT, ProjectPaths
from report import fmt_dur, issue_display_key


def _tokens_data(module: str | None) -> dict:
    """gather: токены по каждому модулю (пустые отбрасываются)."""
    projs = [module] if module else db.known_projects()
    return {p: t for p in projs if (t := db.project_tokens(p))}


def _tval(d: dict | None, k: str):
    """Значение из бакета; 0, если бакета нет."""
    return d[k] if d else 0


def _tokens_header() -> None:
    """printheader."""
    print(f"{'module':<10} {'check':>8} {'in':>10} {'out':>9}   "
          f"{'fix':>6} {'in':>10} {'out':>9}   "
          f"{'prop':>6} {'in':>10} {'out':>9}")


def _tokens_row(p: str, t: dict) -> None:
    """printmain: одна строка модуля."""
    c, f, pr = t.get("check"), t.get("fix"), t.get("proposal")
    runid = f"#{c['runid']}" if c and c.get("runid") else "-"
    print(f"{p:<10} "
          f"{runid:>8} "
          f"{_tval(c, 'in_tokens'):>10,} {_tval(c, 'out_tokens'):>9,}   "
          f"{_tval(f, 'runs'):>6} {_tval(f, 'in_tokens'):>10,} "
          f"{_tval(f, 'out_tokens'):>9,}   "
          f"{_tval(pr, 'runs'):>6} {_tval(pr, 'in_tokens'):>10,} "
          f"{_tval(pr, 'out_tokens'):>9,}")


def _runs_data(limit: int) -> list[dict]:
    """gather: последние прогоны."""
    return db.llmruns_list(limit=limit)


def _runs_header() -> None:
    """printheader."""
    print(f"{'runid':<6} {'kind':<6} {'status':<8}  {'started':<20} "
          f"{'dur':<8} {'in':>8} {'out':>8} {'req':>4}  "
          f"{'src_ch':>10} {'sent_ch':>12} {'x':>6}  name")


def _runs_dur(r: dict) -> str:
    """'...' — ещё идёт, '?' — битое время."""
    if not r["end_time"]:
        return "..."
    try:
        t0 = datetime.strptime(r["start_time"], "%Y-%m-%dT%H:%M:%S")
        t1 = datetime.strptime(r["end_time"], "%Y-%m-%dT%H:%M:%S")
        return f"{int((t1 - t0).total_seconds())}s"
    except (ValueError, TypeError):
        return "?"


def _runs_row(r: dict) -> None:
    """printmain: одна строка прогона."""
    started = (r["start_time"] or "")[:19]
    src = r.get("origin_chars") or 0
    sent = r.get("processed_chars") or 0
    factor = f"{sent / src:.1f}x" if src else "-"
    print(f"{r['runid']:<6} {r['kind']:<6} {r['status']:<8}  "
          f"{started:<20} {_runs_dur(r):<8} "
          f"{r['in_tokens']:>8} {r['out_tokens']:>8} {r['requests']:>4}  "
          f"{src:>10,} {sent:>12,} {factor:>6}  {r['name'] or ''}")


def _stats_data(module: str | None) -> dict:
    """gather: токены по базлайнам для каждого модуля."""
    limit = int(db.get_param("stats", "count", 5))
    projs = [module] if module else sorted(db.known_projects())
    return {p: db.project_tokens_by_baseline(p, limit) for p in projs}


def _stats_block(b: dict) -> None:
    """Один базлайн: заголовок + три строки (check / fix / proposal)."""
    lines = [_tokens_line("check", b["check"]),
             _bucket_line("fix", b.get("fix")),
             _bucket_line("proposal", b.get("proposal"))]
    print(f"baseline: {b['runid']}".center(max(map(len, lines))))
    for ln in lines:
        print(ln)
    print()

def _display_module(module: str) -> str:
    """Корневой '.' показывается меткой из params, остальное как есть."""
    if module == MODULE_ROOT:
        return db.current().root_module_label()
    return module


def _print_rows(rows: list[dict]) -> None:
    """Shared renderer for cmd_list and cmd_unmerged."""
    names = [r["fix_branch"] for r in rows
             if r.get("fix_branch") and r["status"] == db.STATUS_FIXED]
    alive = gitutil.branches_exist(names) if names else set()
    for r in rows:
        st = f"{r['status']}{tracker_common.marker(r)}"
        sha = r.get("fix_commit")
        if st in ("fixed", "merged") and sha:
            st = f"{st}({sha})"
        dkey = issue_display_key(r["chunk_id"], r["local_id"],
                                 r.get("graph_name") or "")
        print(f"{_display_module(r['module']):<14} {dkey:<28}  "
              f"{r['section']:<10} {st:<22} {r['title'][:60]}")
        
        if r["status"] == db.STATUS_FIXED and r.get("fix_branch"):
            if r["fix_branch"] in alive:
                print(f"      {r['fix_branch']}  {r['fix_commit']}")
            else:
                print(f"      {r['fix_commit']}  (branch deleted)")
            if r.get("fix_subject"):
                print(f"      {r['fix_subject']}")
        if r.get("carried_key"):
            print(f"      ← carried from {r['carried_key']} "
                  f"(score {r['carry_score']:.2f})")
    print("\n^N  pushed to tracker, N = remote issue id    "
          "~  dry-run payload only")


def _select_issues(module, status, all_runs, only) -> list[dict] | None:
    """None = FIXLIST не совпал ни с чем (предупреждение уже выведено)."""
    rows = db.list_issues(module=module, status=status,
                          latest_only=not all_runs)
    if not only:
        return rows
    matcher = db.fixlist_matcher(only, module=module)
    if matcher is None:
        sys.exit(f"ERROR: cannot parse FIXLIST {only!r}")
    rows = [r for r in rows
            if matcher((r["check_runid"], r["chunk_id"], r["local_id"]))]
    if not rows:
        print(f"warn: FIXLIST matched nothing: {only!r}", file=sys.stderr)
        return None
    return rows


def _print_no_issues(module, status) -> int:
    projname = db.get_current_project() or "<project>"
    if module:
        runid, ts = db.latest_run_info(module)
        if runid is not None:
            print(f"No issues found for project {projname} module {module} "
                  f"on baseline {runid} ({(ts or '').replace('T', ' ')})")
            return 0
    msg = "no issues in db"
    if module:
        msg += f" for module '{module}'"
    if status:
        msg += f" with status '{status}'"
    print(msg, file=sys.stderr)
    if module:
        pp = ProjectPaths.current_or_none()
        mpath = pp.module_report_path(module) if pp else None
        if mpath is not None and mpath.is_dir():
            print(f"  reports exist on disk: {rel_display(mpath)}\n"
                  f"  they are not ingested yet — run "
                  f"'make ai-fix-{module}' (adopts them, no LLM cost)\n"
                  f"  or 'make ai-check-{module}' for a fresh review",
                  file=sys.stderr)
    return 0


def _print_header(module: str) -> None:
    """Шапка детального вывода: движок, проект, runid — один кусок."""
    pp = ProjectPaths.current_or_none()

    eng = db.project_engine(module)
    if eng:
        line = f"engine: {eng}"
        if eng.startswith("ast") and pp is not None:
            cmd = db.ast_param(pp.name, "build_cmd", "", module=module)
            if cmd:
                line += f"   build: {cmd}"
        print(line)

    if pp is not None:
        print(f"project: {pp.name}")

    rid = db.latest_runid_by_project().get(module)
    if rid:
        print(f"runid: {rid}")


def _summary_data() -> tuple[dict, list[str]]:
    """gather: сводка по модулям + список колонок статусов."""
    by = db.summary_by_project_status()
    cols = [s["name"] for s in db.all_statuses()]
    return by, cols


def _summary_header(cols: list[str]) -> None:
    """printheader: шапка таблицы."""
    print(f"{'module':<14} {'status':<14}  "
          + "  ".join(f"{c:>14}" for c in cols))


def _summary_row(proj: str, counts: dict, cols: list[str]) -> None:
    """printmain: одна строка сводки."""
    agg = db.project_aggregate_status(counts)
    print(f"{_display_module(proj):<14} {agg:<14}  "
          + "  ".join(f"{counts.get(c, 0):>14}" for c in cols))


def _statuses_data() -> list[dict]:
    """gather: справочник статусов."""
    return db.all_statuses()


def _statuses_header() -> None:
    """printheader."""
    print(f"{'name':<16} {'terminal':<9} {'resolved':<9} descr")


def _statuses_row(r: dict) -> None:
    print(f"{r['name']:<16} "
          f"{'yes' if r['terminal'] else '-':<9} "
          f"{'yes' if r.get('resolved') else '-':<9} "
          f"{r['descr']}")
    if r.get("proposals"):
        _print_proposals(r["proposals"])


def _print_proposals(text: str, indent: int = 37) -> None:
    """Подсказки 'что дальше', по одной на строку; ';' разделяет
    альтернативы."""
    pad = " " * indent
    parts = [p.strip() for p in text.split(";") if p.strip()]
    for i, part in enumerate(parts):
        prefix = "-> " if i == 0 else "   "
        print(f"{pad}{prefix}{part}")


def cmd_stats(module: str | None, as_json: bool) -> int:
    data = _stats_data(module)
    if as_json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    if not any(data.values()):
        print("no token data yet (llmruns.baseline_runid empty?)",
              file=sys.stderr)
        return 0
    multi = sum(1 for v in data.values() if v) > 1
    for p, baselines in data.items():
        if not baselines:
            continue
        if multi:
            print(f"== {p} ==")
        for b in baselines:
            _stats_block(b)
    return 0


def cmd_summary(as_json: bool) -> int:
    by, cols = _summary_data()
    if as_json:
        runids = db.latest_runid_by_project()
        out = {}
        for proj, counts in by.items():
            counts["_runid"] = runids.get(proj)
            counts["_status"] = db.project_aggregate_status(counts)
            out[proj] = counts
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    if not by:
        print("no reports in db", file=sys.stderr)
        return 0
    _summary_header(cols)                     # header
    for proj, counts in by.items():           # main
        _summary_row(proj, counts, cols)
    return 0


def cmd_list_statuses(as_json: bool) -> int:
    rows = _statuses_data()
    if as_json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    _statuses_header()
    for r in rows:
        _statuses_row(r)
    return 0


def cmd_runs(limit: int, as_json: bool) -> int:
    rows = _runs_data(limit)
    if as_json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    _runs_header()
    for r in rows:
        _runs_row(r)
    return 0


def _unmerged_rows(module: str | None) -> list[dict]:
    """The merge queue, exactly as --unmerged promises: status='fixed'
    and the fix commit not in HEAD yet. added/failed/proposed-to-fix
    are 'not committed yet', not 'unmerged' — the regular status view
    owns them. A fixed row whose commit already landed (hand merge)
    is skipped. Oldest first: merge in commit order."""

    rows = [r for r in db.list_issues(module=module,
                                      status=db.conf.STATUS_FIXED,
                                      latest_only=False)
            if not (r.get("fix_commit")
                    and gitutil.commit_exists(r["fix_commit"])
                    and gitutil.is_ancestor(r["fix_commit"]))]
    rows.sort(key=lambda r: (r["module"], r["check_runid"],
                             r["chunk_id"], r["local_id"]))
    return rows


def _tokens_line(tag: str, d: dict | None) -> str:
    label = f"{tag}:"
    if not d or not d.get("runs"):
        return f"{label:<24} -"
    secs = d.get("secs") or 0
    i, o = d["in_tokens"], d["out_tokens"]
    t = fmt_dur(secs) if secs else "-"
    rate = f"{(i + o) / secs:,.0f} tok/s" if secs else "-"
    return (f"{label:<24} {t:>10}, "
            f"{d['origin_chars']:>11,} ch / {d['origin_lines']:>8,} ln incoming, "
            f"{d['processed_chars']:>11,} ch / {d['processed_lines']:>8,} ln processed, "
            f"{i:>10,} in / {o:>9,} out / {rate:>9}")


def _bucket_line(tag: str, d: dict | None) -> str:
    """fix/proposal: 'N runs', or 'active/total runs' when some
    attempts never reached the model."""
    if not d:
        return _tokens_line(tag, None)
    ok, total = d.get("successful_runs", d["runs"]), d["runs"]
    label = (f"{tag} ({ok}/{total} runs)" if ok < total
             else f"{tag} ({ok} runs)")
    return _tokens_line(label, d)


def _print_tokens(module: str) -> None:
    t = db.project_tokens(module)
    if not t:
        return
    print()
    print(_tokens_line("check", t["check"]))
    print(_bucket_line("fix", t.get("fix")))
    print(_bucket_line("proposal", t.get("proposal")))


def _unmerged_split(module: str | None) -> tuple[list[dict], list[dict]]:
    """(queue, lost) among status='fixed' across ALL reports.
    queue — fix branch still alive and commit not in HEAD: mergeable
            right now; this is exactly what ai-merge can process.
    lost  — branch deleted AND commit not in HEAD: the fix is gone
            (abandoned, or landed via squash/rebase so the sha is not
            an ancestor). Not mergeable, not merged: needs a human
            decision, must NOT pollute the merge queue or its FIXLIST
            hint.
    Fixed rows whose commit IS in HEAD are skipped: ai-merge's
    'recorded' path owns them.
    """

    rows = db.list_issues(module=module, status=db.conf.STATUS_FIXED,
                          latest_only=False)
    names = [r["fix_branch"] for r in rows if r.get("fix_branch")]
    alive = gitutil.branches_exist(names) if names else set()
    queue, lost = [], []
    for r in rows:
        sha = r.get("fix_commit")
        if sha and gitutil.commit_exists(sha) and gitutil.is_ancestor(sha):
            continue                      # already in HEAD
        if r.get("fix_branch") in alive:
            queue.append(r)
        else:
            lost.append(r)
    key = lambda r: (r["module"], r["check_runid"],
                     r["chunk_id"], r["local_id"])
    queue.sort(key=key)
    lost.sort(key=key)
    return queue, lost


def cmd_unmerged(module: str | None, as_json: bool) -> int:
    queue, lost = _unmerged_split(module)
    if as_json:
        print(json.dumps({"queue": queue, "lost": lost},
                         indent=2, ensure_ascii=False))
        return 0
    if lost:
        print("lost fixes (branch deleted, commit not in HEAD):")
        byp: dict[str, list[str]] = {}
        for r in lost:
            byp.setdefault(r["module"], []).append(r["key"])
        for proj, ks in sorted(byp.items()):
            print(f"  {proj}: {', '.join(ks)}")
            print(f"    decide: make ai-reopen-{proj} FIXLIST=\"{','.join(ks)}\" "
                  f"(re-fix)  or  make ai-reject-{proj} FIXLIST=\"{','.join(ks)}\"")
    if not queue:
        print("nothing unmerged")
        return 0
    _print_rows(queue)
    by_proj: dict[str, list[str]] = {}
    for r in queue:
        by_proj.setdefault(r["module"], []).append(r["key"])
    print()
    for proj, ks in sorted(by_proj.items()):
        print(f"merge:   make ai-merge-{proj}  FIXLIST=\"{','.join(ks)}\"")
    latest = db.latest_runid_by_project()
    stale = [r["key"] for r in queue
             if latest.get(r["module"]) != r["check_runid"]]
    if stale:
        print(f"stale (conflict likely): {', '.join(stale)}")
    return 0


def cmd_tokens(module: str | None, as_json: bool) -> int:
    data = _tokens_data(module)
    if as_json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    if not data:
        print("no token data (llmruns.baseline_runid missing or empty)",
              file=sys.stderr)
        return 0
    _tokens_header()
    for p, t in sorted(data.items()):
        _tokens_row(p, t)
    return 0


def cmd_list(module, status, as_json, keys_only, all_runs, only="") -> int:
    rows = _select_issues(module, status, all_runs, only)
    if rows is None:
        return 0                              # предупреждение уже напечатано
    if not rows:
        return _print_no_issues(module, status)
    if keys_only:
        print("\n".join(r["key"] for r in rows))
        return 0
    if as_json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    if module:
        _print_header(module)                 # header
    _print_rows(rows)                          # main
    if module:
        _print_tokens(module)                  # footer
    return 0


def _run(args) -> int:
    # БД процесса: текущий проект, без него — шаблон.
    # Статус-доска может вызываться и без прикреплённого проекта.
    pp = ProjectPaths.current_or_none()
    load_db(pp.db_path if pp else ProjectPaths.global_initdb_path)

    if args.list_statuses:
        return cmd_list_statuses(args.json)
    if not db.has_any_report():
        rel = rel_display(db.current().path)
        print(f"No data in {rel}.", file=sys.stderr)
        print("Run 'make ai-check' (or 'make ai-check-<module>') first.",
              file=sys.stderr)
        return 1

    if args.runs:
        return cmd_runs(args.limit, args.json)
    if args.stats:
        return cmd_stats(args.module, args.json)
    if args.unmerged:
        return cmd_unmerged(args.module, args.json)
    if args.list or args.module or args.status or args.key:
        return cmd_list(args.module, args.status, args.json,
                        args.key, args.all_runs, args.only)
    if args.tokens:
        return cmd_tokens(args.module, args.json)
    return cmd_summary(args.json)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--module")
    ap.add_argument("--status", choices=sorted(db.STATUSES))
    ap.add_argument("--list-statuses", action="store_true",
                    help="show status dictionary (name, terminal, "
                         "resolved, descr, proposals)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--list", action="store_true",
                    help="list individual issues (default: summary)")
    ap.add_argument("--key", action="store_true",
                    help="print one finding key per line "
                         "(directly usable as FIXLIST)")
    ap.add_argument("--unmerged", action="store_true",
                    help="only fixed findings whose fix commit is not in HEAD")
    ap.add_argument("--all-runs", action="store_true",
                    help="include issues from previous (stale) reports")
    ap.add_argument("--runs", action="store_true",
                    help="show recent LLM runs (from llmruns)")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--only", default="",
                    help="FIXLIST: '221/1/6', '221/1/1-3', '1/*', '^70' "
                         "(tracker ticket ref); default: everything")
    ap.add_argument("--tokens", action="store_true")
    ap.add_argument("--stats", action="store_true",
                    help="per-baseline volume/token stats, newest first "
                         "(stats.count baselines)")
    return _run(ap.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())


