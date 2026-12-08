"""AI code review for ngutils projects via LM Studio (OpenAI-compatible API)."""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import bytag
import db
import gitutil
import llm
from common import (
    CPP_EXTS,
    HEADER_EXTS,
    MAX_CHARS,
    OUT_ROOT,
    ROOT,
    acquire_lock,
    discover_projects,
    excluded_tag,
    gather_files,
    lang_of,
    parse_findings,
    rel_display,
    release_lock,
    renumber_findings,
    rotate_reports,
    wc_files,
)
from report import (
    add_chunk_usage,
    fmt_dur,
    format_header_md,
    measure,
    merge_usage,
    new_usage,
    usage_line,
    volume_str,
)
from sysinfo import system_info

SYSTEM_PROMPT = """\
Ты — опытный C/C++ ревьюер системных библиотек. Анализируй строго и по делу.
Ищи:
1. Ошибки логики и потенциальные баги
2. UB, утечки памяти, double-free, неинициализированные данные
3. Обработку ошибок и граничные случаи
4. Нарушения thread-safety, если применимо
5. Недоработки API, неудобные интерфейсы
6. Переносимость (Linux/macOS x86/macOS Arm)
7. Несоответствия стилю (если видно)
8. Пробелы в тестах/документации

Формат — Markdown, разделы:
## Критично
## Важно
## Мелочи
## Что хорошо

Каждый пункт замечания оформляй строго как заголовок третьего уровня `### 1. <краткий заголовок>` 
(без звёздочек вокруг номера) и в первой же строке указывай путь к файлу от корня репозитория 
(например: `Файл: log/src/log.c`).
В каждом пункте замечания ОБЯЗАТЕЛЬНО указывай путь к файлу от корня репозитория 
(например: `Файл: fs2/test/test_fs2.c`), даже если весь чанк состоит из одного файла.
Не выдумывай проблем. Если код в порядке — так и скажи.
Если тела вызываемой функции нет в контексте — НЕ выводи её семантику
из имени. Не сообщай о баге, который опирается на такое предположение;
если сомневаешься, вынеси это вопросом в "Мелочи", а не в "Критично".

The `_types.h` block contains type definitions, constructor macros, and bodies 
of functions marked with `[[core]]` or `[[constructor]]`—these are the ONLY places 
where struct invariants are established or modified. Treat them as axioms: 
if an invariant holds there, do not report a violation of it in the caller code. 
If the body of a called function is not provided in the context, 
DO NOT infer its semantics from its name. Do not report any bug that relies on such an assumption.
_types.h and _machine.json are tool-generated caches living outside the
project. Findings about them, their formatting or their contents are
invalid

"""

def load_system_prompt(lang: str) -> str:
    """Load prompt template from file, substitute section names from DB."""
    from common import AI_ROOT
    prompt_file = AI_ROOT / "prompts" / f"prompt_check.{lang}"
    if not prompt_file.is_file():
        sys.exit(f"ERROR: prompt file not found: {prompt_file}")
    template = prompt_file.read_text(encoding="utf-8")
    sections = db.get_prompt_sections(lang)
    if len(sections) < 3:
        sys.exit(f"ERROR: not enough sections for lang {lang}: {sections}")
    return template.format(
        critical=sections[0],
        important=sections[1],
        minor=sections[2],
    )

def chunk_files(files: list[Path], budget: int = MAX_CHARS, *,
                project_name: str = "",
                full_headers: bool = False,
                tag_chars: int = 0,
                carry_hint: bool = True
                ) -> list[list[tuple[Path | None, str]]]:
    """Pack source files into chunks.

    By default, header files are NOT sent verbatim. Only their type
    declarations (struct/union/enum/typedef) are extracted and
    prepended to EVERY chunk, so the model always sees the types
    without paying for a full 60 KB header per chunk. The digest is
    also dumped to build/ai-checker/<project>/_types.h for inspection.

    Set full_headers=True (--full-headers) to include headers verbatim.
    """

    headers = [f for f in files if f.suffix.lower() in HEADER_EXTS]
    sources = [f for f in files if f.suffix.lower() not in HEADER_EXTS]

    if not sources:
        content_files = headers
        types_block = ""
    elif full_headers:
        content_files = headers + sources
        types_block = ""
    else:
        content_files = sources
        digest = build_types_digest(headers)
        scanned = bytag.load_headers(headers, root=ROOT)
        tagged, st = bytag.build_block(scanned, tag_chars)

        if st["dropped"]:
            print(f"[ai-checker] ERROR: tag context over budget "
                  f"({st['bytes']}/{tag_chars}), dropped "
                  f"{len(st['dropped'])}: {', '.join(st['dropped'][:8])}"
                  f" — raise check.tag_context_chars", file=sys.stderr)
        if digest or tagged:
            dump = OUT_ROOT / project_name / "_types.h"
            dump.parent.mkdir(parents=True, exist_ok=True)
            dump.write_text(digest + "\n\n" + tagged, encoding="utf-8")
        if tagged:
            digest = digest + "\n\n" + tagged if digest else tagged
        if digest and project_name:
            dump = OUT_ROOT / project_name / "_types.h"
            dump.parent.mkdir(parents=True, exist_ok=True)
            dump.write_text(digest + "\n", encoding="utf-8")
        if digest:
            any_cpp = any(h.suffix.lower() in CPP_EXTS
                                    for h in headers)
            fence = "cpp" if any_cpp else "c"
            types_block = (
                "### GENERATED CACHE: _types.h — NOT a project file\n"
                "(declarations extracted from include/*.h for type "
                "resolution only; never report or edit it)\n"
                f"```{fence}\n{digest}\n```\n"
            )
        else:
            types_block = ""

    hint = suppression_hint(project_name, enabled=carry_hint)
    if hint:
        types_block += hint

    types_size = len(types_block)

    def read_block(f: Path) -> str:
        try:
            text = f.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = f.read_text(encoding="utf-8", errors="replace")
        return (f"### File: {f.relative_to(ROOT)}\n"
                f"```{lang_of(f)}\n{text}\n```\n")

    chunks: list[list[tuple[Path, str]]] = []
    cur: list[tuple[Path, str]] = []
    cur_size = types_size

    for f in content_files:
        block = read_block(f)
        if cur and cur_size + len(block) > budget:
            chunks.append(cur)
            cur, cur_size = [], types_size
        cur.append((f, block))
        cur_size += len(block)
    if cur or not chunks:
        chunks.append(cur)

    result: list[list[tuple[Path | None, str]]] = []
    for chunk in chunks:
        result.append([(None, types_block)] + chunk if types_block else chunk)
    return result

# ── Type digest: extract struct/union/enum/typedef from headers ─────
def _strip_preprocessor(text: str) -> str:
    """Drop preprocessor directives, including multi-line continuations."""
    out = []
    cont = False
    for line in text.split("\n"):
        if cont:
            cont = line.rstrip().endswith("\\")
            continue
        if line.lstrip().startswith("#"):
            cont = line.rstrip().endswith("\\")
            continue
        out.append(line)
    return "\n".join(out)


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    return re.sub(r"//[^\n]*", "", text)


def _strip_extern_c(text: str) -> str:
    """Remove `extern "C" {` wrappers so the splitter sees flat content."""
    return re.sub(r'\bextern\s+"C"\s*\{', "", text)


def _split_top_level(text: str) -> list[str]:
    """Split text into top-level declarations.

    A declaration ends at a `;` at brace depth 0. Additionally, a
    function body `{ ... }` at depth 0 ends the current declaration
    (functions have no trailing `;`), unless the declaration started
    with `typedef`, `struct`, `union`, or `enum` — in that case the
    trailing `} name;` is part of the type definition and must be
    kept together.

    Limitation: a function definition whose first word is
    `struct`/`union`/`enum` (e.g. `struct X *foo() { ... }`) will be
    incorrectly merged with the following declaration. Extremely
    rare in practice; add a typedef for the return type to avoid.
    """
    decls: list[str] = []
    buf_start = 0
    depth = 0
    is_type = False
    n = len(text)
    i = 0
    while i < n:
        if i == buf_start and depth == 0:
            # Peek the first word of this top-level declaration.
            j = i
            while j < n and text[j].isspace():
                j += 1
            k = j
            while k < n and (text[k].isalnum() or text[k] == "_"):
                k += 1
            is_type = text[j:k] in ("typedef", "struct", "union", "enum")
            if j > i:
                buf_start = j
                i = j
                continue

        c = text[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth = max(0, depth - 1)
            if depth == 0 and not is_type:
                # End of a top-level function body (or similar).
                decl = text[buf_start:i + 1].strip()
                if decl:
                    decls.append(decl)
                buf_start = i + 1
                is_type = False
        elif c == ";" and depth == 0:
            decl = text[buf_start:i + 1].strip()
            if decl:
                decls.append(decl)
            buf_start = i + 1
            is_type = False
        i += 1

    tail = text[buf_start:].strip()
    if tail:
        decls.append(tail)
    return decls

_FORWARD_DECL_RE = re.compile(r"^\s*(?:struct|union|enum)\s+\w+\s*;\s*$")

def _is_type_decl(decl: str) -> bool:
    s = decl.strip()
    if not s:
        return False
    if s.startswith("typedef "):
        return True
    if not s.startswith(("struct ", "union ", "enum ")):
        return False
    # `struct X v = { ... };` is a variable declaration, not a type.
    eq = s.find("=")
    brace = s.find("{")
    if eq != -1 and (brace == -1 or eq < brace):
        return False
    return "{" in s or bool(_FORWARD_DECL_RE.match(s))

def extract_types(text: str) -> str:
    """Extract top-level struct/union/enum/typedef declarations.

    Function prototypes, variable declarations, macros, and everything
    inside function bodies are dropped. Comments are stripped.
    """
    text = _strip_preprocessor(text)
    text = _strip_comments(text)
    text = _strip_extern_c(text)
    kept = [d for d in _split_top_level(text) if _is_type_decl(d)]
    return "\n\n".join(kept)

def build_types_digest(headers: list[Path]) -> str:
    """Combine type declarations from all headers, with provenance."""
    parts: list[str] = []
    for h in headers:
        try:
            text = h.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        digest = extract_types(text)
        if digest:
            parts.append(f"/* === from {h.relative_to(ROOT)} === */\n{digest}")
    return "\n\n".join(parts)


def build_user_prompt(project: str, chunk: list[tuple[Path, str]]) -> str:
    return f"Проект: `{project}`. Проведи ревью исходников ниже.\n" + \
           "\n".join(b for _, b in chunk)


def suppression_hint(project: str, *, enabled: bool) -> str:
    """Previously-rejected findings as a 'do not repeat' block.

    Two INDEPENDENT switches, both must allow it:
      enabled=False            <- --no-carry (this run ignores history)
      check.suppress_hint = 0  <- persistent config
    """
    if not enabled:
        print(f"[ai-checker] {project}: suppression hint OFF (--no-carry)",
              file=sys.stderr)
        return ""
    if not db.get_param("check", "suppress_hint", True):
        print(f"[ai-checker] {project}: suppression hint OFF "
              f"(check.suppress_hint=0)", file=sys.stderr)
        return ""
    try:
        rows = db.standing_decisions(project)
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: standing_decisions failed: {exc}",
              file=sys.stderr)
        return ""
    if not rows:
        print(f"[ai-checker] {project}: suppression hint ON, "
              f"no standing decisions", file=sys.stderr)
        return ""
    print(f"[ai-checker] {project}: suppression hint ON "
          f"({len(rows)} standing decision(s))", file=sys.stderr)
    lines = "\n".join(f"- {r['title']}" for r in rows)
    return ("\n### Ранее отклонённые замечания по этому проекту\n"
            "Не повторяй их, если соответствующий код не изменился:\n"
            f"{lines}\n")


def format_usage_md(u: dict) -> str:
    if not u.get("requests"):
        return "_Token usage: not reported by server._"
    p = u.get("prompt_tokens", 0)
    c = u.get("completion_tokens", 0)
    t = u.get("total_tokens", 0) or (p + c)
    return (f"**Token usage:** {p:,} prompt / {c:,} completion / "
            f"{t:,} total  ({u['requests']} request(s))")

 
def _cleanup_old_branches(runid: int) -> None:
    """After a successful check: close the previous period (DB stale +
    remote tickets), then clean git leftovers of older reports."""
    
    # 1. Promote hand-merged fixes BEFORE close_period nulls fix_branch;
    #    unmount worktree first or branch -d refuses ('+' in git br).
    try:
        for r in db.fixed_issues():
            if gitutil.is_merged(r["fix_branch"]):
                sha = gitutil.git("rev-parse", "--short", "HEAD").stdout.strip()
                if db.mark_merged(r["id"], sha):
                    gitutil.remove_fix_worktree(gitutil.fix_worktree_path(
                        r["project"], r["runid"], r["chunk_id"], r["local_id"]))
                    gitutil.delete_branch(r["fix_branch"])
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: merge reconcile failed: {exc}",
              file=sys.stderr)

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
        tracker_common.close_old_tickets(runid)
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: tracker close failed: {exc}",
              file=sys.stderr)

    # 4. git: baselines of this run's projects (covers crashed runs too).
    try:
        checked = {b["project"] for b in db.all_baselines()
                   if b["run_id"] == runid}
        for proj in checked:
            gitutil.cleanup_project_baselines(proj, keep_runid=runid)
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: baseline cleanup failed: {exc}",
              file=sys.stderr)

    if not branches:
        return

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
# ── run setup ──────────────────────────────────────────────────────

def _prepare_run(args) -> dict:
    """One-time setup shared by every project in this invocation."""

    lang = db.get_param("check", "prompt_lang", "ru")
    system_prompt = load_system_prompt(lang)
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    sysinfo = system_info()
    db.seed_defaults()

    try:
        (OUT_ROOT / "_machine.json").write_text(
            json.dumps(sysinfo, indent=2, ensure_ascii=False),
            encoding="utf-8")
    except OSError as exc:
        print(f"[ai-checker] warn: cannot write _machine.json: {exc}",
              file=sys.stderr)

    print(f"[ai-checker] host={sysinfo['host']}  "
          f"cpu={sysinfo['cpu']} ({sysinfo['cores']})  "
          f"ram={sysinfo['ram']}", file=sys.stderr)

    return {
        # ONE timestamp for the whole run: every project reviewed in
        # this invocation must land in the same dated report set.
        "system_prompt": system_prompt,
        "ts": datetime.now().strftime("%Y-%m-%d_%H-%M-%S"),
        "stream": not args.no_stream,
        "sysinfo": sysinfo,
        "temperature": db.get_param("check", "temperature", 0.2),
        "max_chars": db.get_param("check", "max_chars", MAX_CHARS),
        "tag_chars": db.get_param("check", "tag_context_chars", 20_000),
        "all_usage": new_usage(),
    }


def _resolve_jobs(args) -> list[tuple[str, list[Path]]]:
    """(label, files) pairs: one per project, or a single --file."""
    if args.file:
        f = Path(args.file)
        if not f.is_absolute():
            f = (Path.cwd() / f).resolve()
        if not f.is_file():
            sys.exit(f"ERROR: file not found: {f}")
        return [(f.stem, [f])]

    projects = discover_projects()
    if args.project:
        projects = [p for p in projects if p.name == args.project]
        if not projects:
            sys.exit(f"ERROR: unknown project '{args.project}'")
    return [(p.name, gather_files(p, 
                                  exclude_dirs=args.exclude_dir,
                                  exts=db.check_extensions()))
        for p in projects]


# ── per-project state ──────────────────────────────────────────────

def _build_ctx(name: str, args, model: str, state: dict) -> dict:
    """Per-project accumulator. Report paths are pure path math here —
    no directory is created until _process_project decides to write."""

    tag = excluded_tag(sorted(set(args.exclude_dir))) if not args.file else ""

    prefix = f"{state['runid']}_{state['ts']}"

    if args.file:
        sub = OUT_ROOT / "_files"
        report = sub / f"{state['ts']}_{name}{tag}.md"
    else:
        sub = OUT_ROOT / name
        report = sub / f"{prefix}_{name}{tag}.md"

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

def _stream_chunk(args, 
                  chunk, 
                  i: int, 
                  n: int,
                  ctx: dict, 
                  state: dict) -> None:
    """Send one chunk, echo the stream, record duration + usage."""
  
    user = build_user_prompt(ctx["name"], chunk)
    chars, lines = measure(state["system_prompt"], user)
    ctx["usage"]["chars"] += chars
    ctx["usage"]["lines"] += lines
    ctx["chunk_chars"].append(chars)

    # processed: everything fed to the model this call (system +
    # digest/hint + sources). Written BEFORE the network call so a
    # failed or partial chunk still counts what it sent.
    try:
        db.llmrun_add_volume(state["runid"], 0, 0, chars, lines)
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: volume stats write failed: {exc}",
              file=sys.stderr)

    chunk_usage: dict = {}
    t0 = time.perf_counter()
    try:
        for piece in llm.chat(args.base_url, ctx["model"],
                          [{"role": "system", "content": state["system_prompt"]},
                           {"role": "user",   "content": user}],
                          temperature=state["temperature"],
                          stream=state["stream"],
                          usage_out=chunk_usage):
            sys.stdout.write(piece)
            sys.stdout.flush()
            ctx["body"].append(piece)
    except Exception as exc:  # noqa: BLE001
        ctx["chunk_durs"].append(time.perf_counter() - t0)
        msg = f"\n\n[error: {exc}]\n"
        print(msg)
        ctx["body"].append(msg)
        return

    dt = time.perf_counter() - t0
    ctx["chunk_durs"].append(dt)
    add_chunk_usage(ctx["usage"], chunk_usage)
    print(f"\n[ai-checker]   chunk {i}/{n}: "
          f"{fmt_dur(dt)}  {chars:,} chars/{lines:,} lines  "
          f"prompt={chunk_usage.get('prompt_tokens', 0):,}  "
          f"completion={chunk_usage.get('completion_tokens', 0):,}",
          file=sys.stderr)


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
        findings = parse_findings(body_text)
        if not findings and body_text.strip():
            raw_path = ctx["report"].with_suffix(".raw.md")
            raw_path.write_text(header + body_text, encoding="utf-8")
            print(f"[ai-checker] warn: parse_findings returned 0 findings, "
                f"but body is {len(body_text)} chars; raw saved to {raw_path.name}",
                file=sys.stderr)
        db.ingest_report(project=ctx["name"], report_path=ctx["report"],
                         model=ctx["model"], kind=kind,
                         started=ctx["started"], duration_s=total_dur,
                         findings=findings, runid=runid,
                         baseline_branch=ctx["baseline_branch"],
                         excluded_dirs=",".join(sorted(set(args.exclude_dir))))
        print(f"[ai-checker] db: ingested {len(findings)} issue(s)",
              file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: db ingest failed: {exc}",
              file=sys.stderr)

    if not args.no_carry:
        try:
            suppressed = db.carry_decisions(ctx["name"], ctx["report"])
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

    _push_tracker(ctx["name"])
    try:
        import tracker_common
        tracker_common.sync_statuses(ctx["name"])
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: tracker sync failed: {exc}",
              file=sys.stderr)    


def _print_project_summary(ctx: dict, total_dur: float) -> None:
    u = ctx["usage"]
    print(f"[ai-checker] done: {ctx['name']} -> {ctx['report_rel']}  "
          f"[{fmt_dur(total_dur)} · {volume_str(u)} · "
          f"{sum(ctx['chunk_chars']):,} chars · "
          f"{u['prompt_tokens']:,} in / {u['completion_tokens']:,} out]",
          file=sys.stderr)


def _push_tracker(project: str) -> None:
    """Auto-upload at end of ai-check, gated by track.autoupload.
    Explicit `make ai-push-<proj>` ignores this flag. When off but the
    integration is enabled, print a reminder so a forgotten push is
    visible instead of silently leaving the tracker stale."""

    mode = db.get_param("track", "mode", "off")
    if mode not in ("dry", "live"):
        return
    if not db.get_param("track", "autoupload", False):
        print(f"[ai-checker] {project}: tracker autoupload OFF — "
              f"run make ai-push-{project}", file=sys.stderr)
        return
    try:
        import tracker_common
        tracker_common.push_project(project)
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: tracker push failed: {exc}", file=sys.stderr)

        
# ── project loop ───────────────────────────────────────────────────

def _process_project(name: str, files: list[Path], args,
                     runid: int, state: dict) -> None:

    ctx = _build_ctx(name, args, state["model"], state)
    chunks = chunk_files(files, budget=state["max_chars"],
                         project_name=name,
                         full_headers=args.full_headers,
                         tag_chars=state["tag_chars"],
                         carry_hint=not args.no_carry)

    base_sha = gitutil.head_sha()
    baseline = gitutil.ensure_baseline_branch(name, runid, base_sha)
    print(f"[ai-checker] {name}: baseline {baseline} @ {base_sha[:7]} "
            , file=sys.stderr)
    ctx["baseline_branch"] = baseline

    gitutil.cleanup_project_baselines(name, keep_runid=runid)
    
    ctx["baseline_branch"] = baseline

    # origin: what the user asked to review — real project files,
    # once each at full on-disk size. NOT chunk contents: headers
    # travel only as the extracted digest by default, so a chunk-path
    # dedup would silently drop log.h from origin.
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
              f"{', '.join(sorted(set(args.exclude_dir)))}",
              file=sys.stderr)
    print(f"[ai-checker] {name}: {len(files)} files, "
          f"{len(chunks)} chunk(s) -> {ctx['report_rel']}", file=sys.stderr)

    ctx["sub"].mkdir(parents=True, exist_ok=True)
    ctx["started"] = datetime.now()
    t_start = time.perf_counter()

    n = len(chunks)
    for i, chunk in enumerate(chunks, 1):
        if n > 1:
            hdr = f"## Part {i}/{n}\n\n"
            ctx["body"].append(hdr)
            sys.stdout.write(hdr)
        _stream_chunk(args, chunk, i, n, ctx, state)
        ctx["body"].append("\n\n")
        print()

    total_dur = time.perf_counter() - t_start
    _ingest_and_write(ctx, state, args, runid, total_dur)
    _print_project_summary(ctx, total_dur)
    merge_usage(state["all_usage"], ctx["usage"])


def _run_checks(args, model: str, runid: int) -> tuple[int, dict]:
    state = _prepare_run(args)
    state["model"] = model
    state["runid"] = runid

    jobs = _resolve_jobs(args)
    if not jobs:
        sys.exit(f"ERROR: no projects found under {ROOT}")

    done = 0
    for name, files in jobs:
        if not files:
            print(f"[ai-checker] {name}: no sources, skipped", file=sys.stderr)
            continue
        _process_project(name, files, args, runid, state)
        done += 1

    # Per-project 'done:' lines already carry the numbers; a run total
    # adds information only when several projects were aggregated.
    if done > 1:
        print(usage_line("ai-checker", state["all_usage"]), file=sys.stderr)
    return 0, state["all_usage"]


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--all", action="store_true",
                   help="review every discovered project (default)")
    g.add_argument("--project", help="review a single project by name")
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
    args = ap.parse_args()

    args.exclude_dir = list(set(args.exclude_dir))  # dedup

    args.base_url = llm.resolve_url(args.base_url)

    if args.models:
        models = llm.check_health(args.base_url)
        for m in models:
            print(m)
        return 0

    llm.check_health(args.base_url)  # exits on error
    try:
        model = llm.resolve_model(args.base_url, args.model)
    except llm.LLMError as e:
        sys.exit(f"ERROR: {e}")
    print(f"[ai-checker] endpoint={args.base_url} model={model}",
          file=sys.stderr)

    lock_fd = acquire_lock()
    try:
        runid = db.llmrun_start(kind="check", url=args.base_url,
                                name=model)
        print(f"[ai-checker] runid={runid}", file=sys.stderr)

        try:
            rc, usage = _run_checks(args, model, runid)
        except BaseException:
            db.llmrun_finish(runid, status="failed")
            raise

        db.llmrun_finish(runid, status="ok",
                         in_tokens=usage["prompt_tokens"],
                         out_tokens=usage["completion_tokens"],
                         requests=usage["requests"])

        print(usage_line("ai-checker", usage), file=sys.stderr)
        if rc == 0:
            _cleanup_old_branches(runid)

        return rc
    finally:
        release_lock(lock_fd)


if __name__ == "__main__":
    raise SystemExit(main())
