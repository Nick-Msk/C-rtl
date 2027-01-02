"""AI code review for projects via (OpenAI-compatible API)."""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import db
import engines
import fileutils
import gitutil
import llm
from common import (
    acquire_lock,
    discover_modules,
    excluded_tag,
    gather_files,
    rel_display,
    release_lock,
    renumber_findings,
    rotate_reports,
    wc_files,
)
from db.bootstrap import load_db
from paths import MODULE_ROOT, ProjectPaths
from report import (
    add_chunk_usage,
    fmt_dur,
    format_header_md,
    measure,
    merge_usage,
    new_usage,
    tracker_summary,
    usage_line,
    volume_str,
)
from sysinfo import system_info


def format_usage_md(u: dict) -> str:
    if not u.get("requests"):
        return "_Token usage: not reported by server._"
    p = u.get("prompt_tokens", 0)
    c = u.get("completion_tokens", 0)
    t = u.get("total_tokens", 0) or (p + c)
    return (f"**Token usage:** {p:,} prompt / {c:,} completion / "
            f"{t:,} total  ({u['requests']} request(s))")

 
def _cleanup_old_branches(runid: int) -> list[tuple[str, str, str]]:
    """After a successful check: close the previous period (DB stale +
    remote tickets), then clean git leftovers of older reports."""

    events: list[tuple[str, str, str]] = []
    # 1. Promote hand-merged fixes BEFORE close_period nulls fix_branch;
    #    unmount worktree first or branch -d refuses ('+' in git br).
    try:
        by_branch, _ = gitutil.worktree_map()
        for r in db.fixed_issues():
            branch = r.get("fix_branch")
            if branch and gitutil.is_merged(branch):
                sha = gitutil.git("rev-parse", "--short", "HEAD").stdout.strip()
                if db.mark_merged(r["id"], sha):
                    wt = by_branch.get(branch)
                    if wt:
                        gitutil.remove_worktree_at(wt)  # логи + unmount
                    gitutil.delete_branch(branch)
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: merge reconcile failed: {exc}",
              file=sys.stderr)
        return events

    # 2. Period boundary in DB.
    try:
        n_stale, branches = db.close_period(runid)
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: close_period failed: {exc}",
              file=sys.stderr)
        return
    if n_stale:
        print(f"[ai-checker] closed {n_stale} stale issue(s) "
              f"from previous run(s)", file=sys.stderr)

    # 3. Period boundary in tracker: ALL old-period tickets lose meaning
    #    now. Independent of autoupload (that gates uploading NEW only).
    #    Lives HERE, not in gitutil: git layer must stay network-free.
    try:
        import tracker_common
        tracker_common.close_old_tickets(runid, events=events)
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: tracker close failed: {exc}",
              file=sys.stderr)

    # 4. git: baselines of this run's projects (covers crashed runs too).
    try:
        checked = {b["module"] for b in db.all_baselines()
                   if b["run_id"] == runid}
        for proj in checked:
            gitutil.cleanup_project_baselines(proj, keep_runid=runid)
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: baseline cleanup failed: {exc}",
              file=sys.stderr)

    if not branches:
        return events

    # 5. git: fix branches of the closed period.
    try:
        merged = set(gitutil.merged_branches("ai-checker-"))
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: cannot list branches: {exc}",
              file=sys.stderr)
        return
    to_delete = [b for b in branches if b in merged]
    not_merged = [b for b in branches if b not in merged]
    for b in to_delete:
        if gitutil.delete_branch(b, force=False):
            print(f"[ai-checker] deleted merged branch {b}", file=sys.stderr)
    if not_merged:
        print(f"\n[ai-checker] note: {len(not_merged)} unmerged "
              f"ai-checker branch(es) preserved; cleanup with:",
              file=sys.stderr)
        print("    make ai-del-branches FORCE=1", file=sys.stderr)
        for b in not_merged[:5]:
            print(f"      {b}", file=sys.stderr)
        if len(not_merged) > 5:
            print(f"      ... and {len(not_merged) - 5} more",
                  file=sys.stderr)
    return events


# ── run setup ──────────────────────────────────────────────────────

def _prompt_subs(lang: str) -> dict[str, str]:
    """Names AND placement come from prompt_levels: the template knows
    WHERE sections go ({sections}) but not which they are or in what
    order. level_first/level_last are semantic aliases for prose
    references ('when in doubt, demote to the lowest section');
    level_<i> exists if a template ever needs one specific row."""
    secs = db.get_prompt_levels(lang)
    if not secs:
        sys.exit(f"ERROR: prompt_levels has no rows for lang {lang!r}")
    subs = {"sections": "\n".join(secs),
            "level_first": secs[0],
            "level_last": secs[-1]}
    subs.update({f"level_{i}": n for i, n in enumerate(secs, 1)})
    return subs


def _prepare_run(args) -> dict:
    """One-time setup shared by every module in this invocation."""

    pp = ProjectPaths.current()
    pp.global_reports_path.mkdir(parents=True, exist_ok=True)

    sysinfo = system_info()
    db.seed_defaults()          # BEFORE any prompt lookup: fresh DB gets rows here

    lang = str(db.get_param("check", "prompt_lang", "en"))
    system_prompt = db.load_prompt("check", lang, **_prompt_subs(lang))

    try:
        ProjectPaths.global_machine_info_path.write_text(
            json.dumps(sysinfo, indent=2, ensure_ascii=False),
            encoding="utf-8")
    except OSError as exc:
        print(f"[ai-checker] warn: cannot write _machine.json: {exc}",
              file=sys.stderr)

    print(f"[ai-checker] host={sysinfo['host']}  "
          f"cpu={sysinfo['cpu']} ({sysinfo['cores']})  "
          f"ram={sysinfo['ram']}", file=sys.stderr)

    return {
        "lang"          : lang,
        "system_prompt" : system_prompt,
        "ts"            : datetime.now().strftime("%Y-%m-%d_%H-%M-%S"),
        "stream"        : not args.no_stream,
        "sysinfo"       : sysinfo,
        "temperature"   : db.get_param("check", "temperature", 0.2),
        "max_chars"     : db.get_param("check", "max_chars", 60),
        "tag_chars"     : db.get_param("check", "tag_context_chars", 20_000),
        "all_usage"     : new_usage(),
        "engine"        : args.engine or str(db.get_param("check", "engine", "chunk")),
        "rawlog"        : bool(db.get_param("check", "rawlog", 0)),
        "push_events"   : [],
        "summaries"     : [],
    }


def _resolve_jobs(args) -> list[tuple[str, list[Path]]]:
    """(module, files). Проект аргументом НЕ выбирается: он один —
    текущее прикрепление. Без --module — все его модули."""

    if args.file:
        f = Path(args.file)
        if not f.is_absolute():
            f = (Path.cwd() / f).resolve()
        if not f.is_file():
            sys.exit(f"ERROR: file not found: {f}")
        return [(f.stem, [f])]
    mods = discover_modules()
    if args.module:
        if args.module not in mods:
            sys.exit(f"ERROR: unknown module {args.module!r}; "
                     f"available: {', '.join(mods)}")
        mods = [args.module]
    return [(m, gather_files(m)) for m in mods]


def _label(module: str) -> str:
    """Метка для человека: имя ПРИКРЕПЛЕНИЯ, не каталога. Ключ в БД
    остаётся модулем — это разные вещи."""

    pp = ProjectPaths.current_or_none()
    proj = pp.name if pp else "sandbox"
    return proj if module == MODULE_ROOT else f"{proj}:{module}"


# ── per-module state ──────────────────────────────────────────────

def _build_ctx(name: str, args, model: 
               str, state: dict) -> dict:
    """Per-module accumulator. Report paths are pure path math here —
    no directory is created until _process_project decides to write."""

    pp = ProjectPaths.current()
    engine = state["engine"]
    tag = excluded_tag(sorted(set(args.exclude_dir))) if not args.file else ""
    if args.file:
        sub = pp.files_root / engine
        stem = f"{state['ts']}_{name}{tag}"
    else:
        sub = pp.engine_path(name, engine)
        stem = f"{state['runid']}_{state['ts']}{tag}"

    report = sub / f"{stem}.md"

    return {
        "name": name,
        "model": model,
        "sub": sub,
        "report": report,
        "report_rel": rel_display(report),
        "usage": new_usage(),
        "chunk_durs": [],
        "chunk_chars": [],
        "body": [],
        "started": None,
    }


# ── one LLM request ────────────────────────────────────────────────

def _stream_unit(args, unit, i: int, 
                 n: int, 
                 ctx: dict, 
                 state: dict) -> str:
    """Send one unit, echo the stream live, record duration + usage.
    Returns the raw response text; the engine decides how it lands in
    the report body (render)."""

    # Dump raw prompt BEFORE the network call so a crash still leaves it on disk
    user = ctx["engine"].prompt(unit)
    if ctx.get("raw_dir") is not None:
        stem = unit.get_raw_stem(ctx["rawlog_prefix"], i)
        (ctx["raw_dir"] / f"{stem}.raw").write_text(user, encoding="utf-8")

    chars, lines = measure(state["system_prompt"], user)
    ctx["usage"]["chars"] += chars
    ctx["usage"]["lines"] += lines
    ctx["chunk_chars"].append(chars)
    try:
        db.llmrun_add_volume(state["runid"], 0, 0, chars, lines)
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: volume stats write failed: {exc}",
              file=sys.stderr)
    chunk_usage: dict = {}
    out: list[str] = []
    t0 = time.perf_counter()
    try:
        for piece in llm.chat(args.base_url, 
                              ctx["model"],
                              [{"role": "system", "content": state["system_prompt"]},
                               {"role": "user",   "content": user}],
                              temperature=state["temperature"],
                              stream=state["stream"],
                              usage_out=chunk_usage):
            sys.stdout.write(piece)
            sys.stdout.flush()
            out.append(piece)
    except llm.ContextOverflow as exc:
        sys.exit(llm.overflow_hint(exc, "check", "max_chars",
                                    state["max_chars"]))
    except Exception as exc:  # noqa: BLE001
        ctx["chunk_durs"].append(time.perf_counter() - t0)
        msg = f"\n\n[error: {exc}]\n"
        print(msg)
        out.append(msg)
        return "".join(out)
    dt = time.perf_counter() - t0
    ctx["chunk_durs"].append(dt)
    add_chunk_usage(ctx["usage"], chunk_usage)
    print(f"\n[ai-checker]   unit {i}/{n}: "
          f"{fmt_dur(dt)}  {chars:,} chars/{lines:,} lines  "
          f"prompt={chunk_usage.get('prompt_tokens', 0):,}  "
          f"completion={chunk_usage.get('completion_tokens', 0):,}",
          file=sys.stderr)
    return "".join(out)


# ── persistence ────────────────────────────────────────────────────
def _ingest_and_write(ctx: dict, 
                      state: dict, 
                      args, runid: int,
                      total_dur: float) -> None:
    """Parse findings -> DB, write the .md, rotate older reports."""

    body_text = renumber_findings("".join(ctx["body"]))
    header = format_header_md(ctx["name"], ctx["model"], args.base_url,
                              ctx["started"], total_dur,
                              ctx["chunk_durs"], ctx["usage"],
                              state["sysinfo"])
    
    kind = "file" if args.file else "full"

    try:
        findings = ctx["engine"].parse(body_text)
        if not findings and body_text.strip():
            raw_path = ctx["report"].with_suffix(".raw.md")
            raw_path.write_text(header + body_text, encoding="utf-8")
            print(f"[ai-checker] warn: parse_findings returned 0 findings, "
                f"but body is {len(body_text)} chars; raw saved to {raw_path.name}",
                file=sys.stderr)
        db.ingest_report(module=ctx["name"], 
                         report_key=ProjectPaths.report_key(ctx["report"]),
                         model=ctx["model"], 
                         kind=kind,
                         started=ctx["started"], 
                         duration_s=total_dur,
                         findings=findings, 
                         runid=runid,
                         baseline_branch=ctx["baseline_branch"],
                         engine=state["engine"])
        print(f"[ai-checker] db: ingested {len(findings)} issue(s)",
              file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: db ingest failed: {exc}",
              file=sys.stderr)

    if not args.no_carry:
        try:
            suppressed = db.carry_decisions(ctx["name"], 
                                            ProjectPaths.report_key(ctx["report"]))
            for s in suppressed:
                print(f"[ai-checker] {s['key']} suppressed "
                      f"(← {s['carried_from']}, score {s['score']:.2f}): "
                      f"{s['title'][:60]}", file=sys.stderr)
            if suppressed:
                print(f"[ai-checker] {len(suppressed)} finding(s) suppressed "
                      f"by earlier decisions", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"[ai-checker] warn: carry failed: {exc}", file=sys.stderr)

    ctx["report"].write_text(header + body_text, encoding="utf-8")

    moved = rotate_reports(ctx["sub"])
    if moved:
        print(f"[ai-checker] rotated {len(moved)} older report(s) "
              f"-> {rel_display(ctx['sub'])}/hist/", file=sys.stderr)

    _push_tracker(ctx["name"], state)
    try:
        import tracker_common
        tracker_common.sync_statuses(ctx["name"])
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: tracker sync failed: {exc}",
              file=sys.stderr)    


def _project_summary_line(ctx: dict, total_dur: float) -> str:
    u = ctx["usage"]
    return (f"[ai-checker] done: {ctx['name']} -> {ctx['report_rel']}  "
            f"[{fmt_dur(total_dur)} · {volume_str(u)} · "
            f"{u['prompt_tokens']:,} in / {u['completion_tokens']:,} out "
            f"({u['requests']} request(s))]")


def _push_tracker(module: str, state: dict) -> None:
    """Auto-upload at end of ai-check, gated by track.autoupload.
    Explicit `make ai-push-<proj>` ignores this flag. When off but the
    integration is enabled, print a reminder so a forgotten push is
    visible instead of silently leaving the tracker stale."""

    mode = db.get_param("track", "mode", "off")
    if mode not in ("dry", "live"):
        return
    if not db.get_param("track", "autoupload", False):
        print(f"[ai-checker] {module}: tracker autoupload OFF — "
              f"run make ai-push-{module}", file=sys.stderr)
        return
    try:
        import tracker_common
        tracker_common.push_project(module, events=state["push_events"])
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: tracker push failed: {exc}", file=sys.stderr)

        
# ── module loop ───────────────────────────────────────────────────

def _process_project(name, 
                     files, 
                     args, 
                     runid, 
                     state) -> None:
    ctx = _build_ctx(name, args, state["model"], state)
    pp = ProjectPaths.current()

    rctx = engines.RunContext(
        module=name, 
        lang=state["lang"], 
        root=pp.repo_path, 
        out_root=pp.report_path,
        budget=state["max_chars"], 
        tag_chars=state["tag_chars"],
        full_headers=args.full_headers, 
        runid=runid,
        engine=state["engine"],
        report_dir=ctx["sub"],
        carry_hint=not args.no_carry)
    
    eng = engines.create(state["engine"], rctx)
    if eng is None:
        raise RuntimeError(f"engine {state['engine']!r} not available")
    ctx["engine"] = eng

    # Rawlog setup: dump raw user prompts to reports/<proj>/rawdata/
    prefix = getattr(eng, "rawlog_prefix", state["engine"])
    ctx["rawlog_prefix"] = prefix
    ctx["raw_dir"] = (fileutils.rawlog_prepare(ctx["sub"], prefix, runid)
                    if state["rawlog"] else None)

    try:
        units = eng.units(files)
        if not units:
            raise RuntimeError(
                f"{name}: engine {state['engine']} produced 0 units — "
                f"nothing was sent to the LLM; check ast_projparams.sources "
                f"and reports/{name}/ast-error/{runid}/")
        base_sha = gitutil.head_sha()

        pp = ProjectPaths.current()
        base = gitutil.FixTreeId(pp, name, runid)
        baseline = base.pin(base_sha)

        print(f"[ai-checker] {_label(name)}: baseline {baseline} @ {base_sha[:7]}",
              file=sys.stderr)
        ctx["baseline_branch"] = baseline
        gitutil.cleanup_project_baselines(name, keep_runid=runid)
        oc, ol = wc_files(files)
        ctx["usage"]["origin_chars"] = oc
        ctx["usage"]["origin_lines"] = ol
        try:
            db.llmrun_add_volume(runid, oc, ol, 0, 0)
        except Exception as exc:  # noqa: BLE001
            print(f"[ai-checker] warn: volume stats write failed: {exc}",
                  file=sys.stderr)
        if args.exclude_dir:
            print(f"[ai-checker] {name}: excluded dirs: "
                  f"{', '.join(sorted(set(args.exclude_dir)))}", file=sys.stderr)
        st = eng.getstat()
        print(f"[ai-checker] {name}: engine={state['engine']} "
              f"context={st.get('context_chars', 0):,} "
              f"payload={st.get('payload_chars', 0):,}", file=sys.stderr)
        print(f"[ai-checker] {name}: {len(files)} files, "
              f"{len(units)} unit(s) -> {ctx['report_rel']}", file=sys.stderr)
        ctx["sub"].mkdir(parents=True, exist_ok=True)
        ctx["started"] = datetime.now()
        t_start = time.perf_counter()
        n = len(units)
        for i, unit in enumerate(units, 1):
            if n > 1:
                hdr = f"## Part {i}/{n}\n\n"
                ctx["body"].append(hdr)
                sys.stdout.write(hdr)
            text = _stream_unit(args, 
                                unit, 
                                i, 
                                n, 
                                ctx, 
                                state)
            ctx["body"].append(eng.render(unit, text))
            ctx["body"].append("\n\n")
            print()
        total_dur = time.perf_counter() - t_start
        _ingest_and_write(ctx, state, args, runid, total_dur)
        
        state["summaries"].append(_project_summary_line(ctx, total_dur))
        merge_usage(state["all_usage"], ctx["usage"])
    finally:
        eng.close()
        

def _run_checks(args, model: str, runid: int) -> tuple[int, dict]:
    state = _prepare_run(args)
    state["model"] = model
    state["runid"] = runid

    jobs = _resolve_jobs(args)
    if not jobs:
        pp = ProjectPaths.current()
        sys.exit(f"ERROR: no modules found under {pp.repo_path}")

    done = 0
    for name, files in jobs:
        if not files:
            print(f"[ai-checker] {name} {_label(name)}: no sources, skipped", file=sys.stderr)
            continue
        _process_project(name, files, args, runid, state)
        done += 1

    # Per-module 'done:' lines and the run total are printed by main
    # AFTER the tracker summary: closing must precede statistics.
    return 0, state


def _run(args) -> int:
    args.exclude_dir = list(set(args.exclude_dir))
    if args.models:                       # инфраструктура: БД без прикрепления
        load_db(ProjectPaths.global_initdb_path)
        args.base_url = llm.resolve_url(args.base_url)
        for m in llm.check_health(args.base_url):
            print(m)
        return 0
    # полный прогон невозможен без текущего проекта — шаблона недостаточно
    pp = ProjectPaths.current_or_none()
    if pp is None:
        sys.exit("ERROR: no current project; "
                 "make ai-global-attach PROJPATH=<dir> PROJNAME=<name>")
    load_db(pp.db_path)
    args.base_url = llm.resolve_url(args.base_url)
    llm.check_health(args.base_url)
    try:
        model = llm.resolve_model(args.base_url, args.model)
    except llm.LLMError as e:
        sys.exit(f"ERROR: {e}")

    print(f"[ai-checker] endpoint={args.base_url} model={model}", file=sys.stderr)

    lock_fd = acquire_lock()
    try:
        runid = db.llmrun_start(kind="check", url=args.base_url, name=model)
        print(f"[ai-checker] runid={runid}", file=sys.stderr)
        try:
            rc, state = _run_checks(args, model, runid)
        except BaseException:
            db.llmrun_finish(runid, status="failed")
            raise
        usage = state["all_usage"]
        db.llmrun_finish(runid, status="ok",
                            in_tokens=usage["prompt_tokens"],
                            out_tokens=usage["completion_tokens"],
                            requests=usage["requests"])
        
        closed = _cleanup_old_branches(runid) if rc == 0 else []
        for ln in tracker_summary(closed):
            print(ln, file=sys.stderr)
        for ln in tracker_summary(state["push_events"]):
            print(ln, file=sys.stderr)
        for ln in state["summaries"]:
            print(ln, file=sys.stderr)
        print(usage_line("ai-checker", usage), file=sys.stderr)
        return rc
    finally:
        release_lock(lock_fd)


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--all", action="store_true",
                   help="review every discovered module (default)")
    g.add_argument("--module", help="one module of the current module")
    g.add_argument("--file", help="review a single source file")

    ap.add_argument("--model", default="")
    ap.add_argument("--base-url", default="")

    ap.add_argument("--exclude-dir", action="append", default=[],
                help="exclude directories from review (can be repeated); "
                     "e.g., --exclude-dir=test --exclude-dir=build")

    ap.add_argument("--no-stream", action="store_true")
    ap.add_argument("--models", action="store_true",
                    help="list models loaded in LM Studio")

    ap.add_argument("--full-headers", action="store_true",
                    help="include full header text instead of extracting "
                         "only struct/union/enum/typedef declarations")
    ap.add_argument("--no-carry", action="store_true",
                    help="ignore earlier rejected/no-action decisions: "
                         "no suppression hint, no carried statuses")
    ap.add_argument("--engine", default="",
                    help="review engine: chunk (default) | ast | ...; "
                         "see make ai-check-engines")

    return _run(ap.parse_args())
    

if __name__ == "__main__":
    raise SystemExit(main())
