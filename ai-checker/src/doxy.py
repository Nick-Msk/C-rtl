"""Doxygen comment generator. Reuses ast_libclang parsing.

FORCE=false  add only MISSING Doxygen comments
FORCE=true   regenerate ALL comments
Afterwards runs the check target from params:doxy.verify_targets
(default test-<module>).
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import db
import engines
import llm
from common import (
    acquire_lock,
    discover_modules,
    gather_files,
    release_lock,
)
from db.bootstrap import load_db
from gitutil import cleanup_doxy_branches, verify_target
from paths import ProjectPaths
from report import add_chunk_usage, fmt_dur, measure, new_usage, usage_line

_DOXY_BLOCK_RE = re.compile(r"/\*\*[!]?.*?\*/", re.DOTALL)   # /** и /*!
_FORMAT_NUDGE = ("Return ONLY one /** ... */ Doxygen block for this "
                 "declaration. No prose, no code fence.")

def _load_prompt(lang: str) -> str:
    p = ProjectPaths.global_prompt_path / "doxy" / f"prompt.{lang}"
    if not p.is_file():
        sys.exit(f"ERROR: doxy prompt missing: {p}")
    return p.read_text(encoding="utf-8")


def _load_file_prompt(lang: str) -> str:
    p = ProjectPaths.global_prompt_path / "doxy" / f"file.{lang}"
    if not p.is_file():
        sys.exit(f"ERROR: doxy file prompt missing: {p}")
    return p.read_text(encoding="utf-8")


def _ask_doxy(label: str, 
              system: str, 
              user: str,
              model: str, 
              base_url: str,
              usage: dict | None = None, 
              *, 
              retries: int = 1,
              timeout: int) -> str | None:
    """Единственное место, где doxy говорит с LLM: объём, токены,
    сеть, извлечение блока, одна повторная попытка по формату."""

    messages = [{"role": "system", "content": system},
                {"role": "user", "content": user}]
    for attempt in range(retries + 1):
        c, l = measure(*(m["content"] for m in messages))
        if usage is not None:
            usage["chars"] += c
            usage["lines"] += l
        chunk_usage: dict = {}
        try:
            raw = llm.chat_once(base_url, 
                                model, 
                                messages,
                                temperature=0.2, 
                                usage_out=chunk_usage,
                                timeout = timeout)
        except llm.RequestException as exc:
            print(f"[doxy]   WARN {label}: LLM: {exc}",
                  file=sys.stderr, flush=True)
            return None                      # сеть — БЕЗ retry
        if usage is not None:
            add_chunk_usage(usage, chunk_usage)
        comment = _extract_doxy(raw)
        if comment:
            return comment
        if attempt < retries:
            messages = messages + [
                {"role": "assistant", "content": raw},
                {"role": "user", "content": _FORMAT_NUDGE}]
            continue
        print(f"[doxy]   WARN {label}: no Doxygen block in reply; "
              f"raw head: {raw[:200]!r}", file=sys.stderr, flush=True)
    return None


def _has_doxy(o) -> bool:
    rc = (o.cursor.raw_comment or "").lstrip()
    return rc.startswith(("/**", "//!"))


def _gen_comment(o, 
                 model, 
                 base_url, 
                 system, 
                 usage=None,
                 timeout: int = 0) -> str | None:
    return _ask_doxy(o.cursor.spelling or "<anon>", 
                     system, 
                     o.text,
                     model, 
                     base_url, 
                     usage,
                     timeout=timeout)


def _gen_file_comment(file, 
                      doxy_list, 
                      model, 
                      base_url, 
                      system,
                      usage=None,
                      timeout: int = 0) -> str | None:
    if not doxy_list:
        return None
    user = f"File: {file.name}\n\n" + "\n\n".join(doxy_list)
    return _ask_doxy(file.name, 
                     system, 
                     user, 
                     model, 
                     base_url, 
                     usage,
                     timeout=timeout)


def _extract_doxy(raw: str) -> str | None:
    """Блок /** … */ (или /*! … */), иначе строки ///.
    Возвращает ТЕКСТ комментария, не match-объект."""
    m = _DOXY_BLOCK_RE.search(raw)
    if m:
        return m.group(0)
    lines = [ln for ln in raw.splitlines() if ln.strip().startswith("///")]
    return "\n".join(lines) if lines else None


def _comment_span_above(lines: list[str], decl: int) -> tuple[int, int] | None:
    """[cs, ce) всех комментариев, прилегающих к объявлению сверху.
    Потребляет и стек из нескольких блоков (старый+новый через пустую
    строку), останавливается на первой строке КОДА предыдущего объявления."""

    j, cs, ce = decl - 1, None, None
    while j >= 0:
        s = lines[j].strip()
        if not s:
            j -= 1
            continue
        if s.endswith("*/"):
            k = j
            while k >= 0 and not lines[k].strip().startswith("/*"):
                k -= 1
            if k < 0:
                break
            start = lines[k].strip()
            if not start.startswith(("/**", "/*!")):
                break                      # обычный комментарий — оставить
            ce = j + 1 if ce is None else ce
            cs = k
            j = k - 1
            continue
        if s.startswith(("///", "//!")):
            k = j
            while k >= 0 and lines[k].strip().startswith(("///", "//!")):
                k -= 1
            ce = j + 1 if ce is None else ce
            cs = k + 1
            j = k
            continue
        break
    return (cs, ce) if cs is not None else None


def _insert(file: Path, o, comment: str) -> None:
    lines = file.read_text(encoding="utf-8").split("\n")
    decl = o.cursor.extent.start.line - 1
    if decl < 0 or decl >= len(lines):
        return
    indent = " " * (len(lines[decl]) - len(lines[decl].lstrip()))
    block = [indent + ln for ln in comment.splitlines()]
    span = _comment_span_above(lines, decl)
    if span:
        cs, ce = span
        lines[cs:ce] = block          # ЗАМЕНА старого(их) блока
        pos = cs
    else:
        pos = decl
        lines[pos:pos] = block
    if pos > 0 and lines[pos - 1].strip():
        lines[pos:pos] = [""]         # пустая строка ДО комментария
    file.write_text("\n".join(lines), encoding="utf-8")


def _verify(module: str, workdir: Path) -> bool:
    targets = [verify_target(t.strip(), module)
               for t in str(db.get_param("doxy", "verify_targets",
                                         "test-{module}")).split(",")
               if t.strip()]
    for t in targets:
        r = subprocess.run(["make", t], cwd=workdir, check=False,
                           capture_output=True, text=True)
        if r.returncode != 0:
            print(f"[doxy] VERIFY FAILED: make {t}\n"
                  f"{r.stdout[-2000:]}\n{r.stderr[-1000:]}", file=sys.stderr)
            return False
    return True


def _git(*args, workdir: Path) -> None:
    subprocess.run(["git", *args], cwd=workdir, check=True,
                   capture_output=True, text=True)


def _file_comment_span(lines: list[str]) -> tuple[int, int] | None:
    i, n = 0, len(lines)
    while i < n:
        if lines[i].strip().startswith(("/**", "/*!")):
            j = i
            while j < n and not lines[j].strip().endswith("*/"):
                j += 1
            if j < n:
                if re.search(r"@file\b|\\file\b", "\n".join(lines[i:j + 1])):
                    return (i, j + 1)
                i = j + 1
                continue
        i += 1
    return None


def _insert_file_header(file: Path, comment: str) -> None:
    lines = file.read_text(encoding="utf-8").split("\n")
    span = _file_comment_span(lines)
    if span:
        cs, ce = span
        lines[cs:ce] = comment.splitlines()
    else:
        block = comment.splitlines()
        if lines and lines[0].strip():
            block += [""]
        lines[0:0] = block
    file.write_text("\n".join(lines), encoding="utf-8")


def _ensure_run(state, base_url, model) -> int:
    if state["runid"] is None:
        state["runid"] = db.llmrun_start(kind="doxy", url=base_url, name=model)
        print(f"[doxy] runid={state['runid']}", file=sys.stderr)
    return state["runid"]


def print_stats(module: str, 
                processed: int, 
                created: int, 
                recreated: int,
                usage: dict | None = None, 
                total_dur: float = 0.0,
                branch: str | None = None) -> None:
    if branch:
        print(f"[doxy] {module}: ready branch -> {branch}", file=sys.stderr)

    dur_part = f" [{fmt_dur(total_dur)}]" if total_dur > 0 else ""
    print(f"[doxy] {module}: processed objects {processed}, "
          f"created doxygens {created}, recreated {recreated}{dur_part}",
          file=sys.stderr)

    if usage and usage.get("requests"):
        out_tok = usage.get("out_tokens", 0) or usage.get("completion_tokens", 0)
        in_tok = usage.get("in_tokens", 0) or usage.get("prompt_tokens", 0)
        spd = (f" · avg {out_tok / total_dur:.1f} out tok/s "
               f"({(in_tok + out_tok) / total_dur:.1f} total tok/s)"
               if total_dur > 0 else "")
        print(f"{usage_line(f'doxy:{module}', usage)}{spd}", file=sys.stderr)


def process(module: str, 
            force: bool, 
            model: str, 
            base_url: str,
            lang: str, 
            state: dict) -> None:

    pp = ProjectPaths.current()
    engine_name = str(db.get_param("doxy", "engine", "ast_libclang"))
    files = gather_files(module)
    if not files:
        print(f"[doxy] {module}: no files", file=sys.stderr)
        return
    rctx = engines.RunContext(module=module, 
                              lang=lang, 
                              root=pp.repo_path,
                              out_root=pp.report_path, 
                              budget=0, 
                              tag_chars=0,
                              runid=0, 
                              engine="ast_libclang")
    
    eng = engines.create(engine_name, rctx)
    system = _load_prompt(lang)
    file_system = _load_file_prompt(lang)
    macro_min_lines = db.get_param("doxy", "macro_min_lines", 2)
    timeout = int(db.get_param("doxy", "timeout", 120))

    workdir = eng.checkout
    processed = created = recreated = changed = 0
    usage = state["usage"]
    t_start = time.perf_counter()
    branch: str | None = None
    
    try:
        by_file, _failed, _paths = eng.objects(files)

        # ── ПЛАН: что реально требует ЛЛМ ─────────────────────────
        work: list[tuple[Path, Any]] = []
        doxy_by_file: dict[Path, list[str]] = {}
        for f, objs in by_file.items():
            for o in sorted(objs, key=lambda x: x.cursor.extent.start.line,
                            reverse=True):
                if o.kind == "macro":
                    e = o.cursor.extent
                    if (e.end.line - e.start.line + 1) < macro_min_lines:
                        continue
                processed += 1
                if _has_doxy(o) and not force:
                    doxy_by_file.setdefault(f, []).append(
                        (o.cursor.raw_comment or "").strip())
                    continue
                work.append((f, o))
        files_need = [
            f for f in by_file
            if force or not re.search(r"@file\b|\\file\b",
                                      f.read_text(encoding="utf-8"))]
        if not work and not files_need:
            print(f"[doxy] {module}: nothing to do", file=sys.stderr)
            return                      # ЛЛМ не трогали, run не создаём

        runid = _ensure_run(state, base_url, model)   # печатает runid один раз

        # ── генерация объектных комментариев ──────────────────────
        for f, o in work:
            had = _has_doxy(o)
            print(f"[doxy]   {f.name}: {o.kind} {o.cursor.spelling} ",
                  end="", file=sys.stderr, flush=True)
            comment = _gen_comment(o, 
                                   model, 
                                   base_url, 
                                   system, 
                                   usage=usage,
                                   timeout=timeout)
            if not comment:
                print("[doxy] SKIP (no doxygen block)", file=sys.stderr, flush=True)
                continue
            _insert(f, o, comment)
            doxy_by_file.setdefault(f, []).append(comment)
            created += not had
            recreated += had
            print(f"[doxy]{'regen' if had else 'new'}", file=sys.stderr)

        # ── @file: один проход, ПОСЛЕ основного цикла ─────────────
        for f in files_need:
            has_file = bool(re.search(r"@file\b|\\file\b",
                                      f.read_text(encoding="utf-8")))
            if not doxy_by_file.get(f):
                print(f"[doxy]   {f.name}: @file skipped (no doxygens)",
                      file=sys.stderr, flush=True)
                continue
            fc = _gen_file_comment(f, 
                                   doxy_by_file.get(f, []),
                                   model, 
                                   base_url, 
                                   file_system, 
                                   usage=usage,
                                   timeout=timeout)
            if fc:
                _insert_file_header(f, fc)
                changed += 1
                print(f"[doxy]   {f.name}: @file "
                      f"{'regen' if has_file else 'new'}",
                      file=sys.stderr, 
                      flush=True)

        changed += created + recreated
        if changed == 0:
            print(f"[doxy] {module}: nothing to do", file=sys.stderr)
            return

        if not _verify(module, workdir):
            print(f"[doxy] {module}: verify FAILED — inspect {workdir}",
                  file=sys.stderr)
            return

        branch = f"ai-doxy-{module}-d{runid}"
        _git("checkout", "-b", branch, workdir=workdir)
        _git("add", "-A", workdir=workdir)
        _git("commit", "-m", f"doxy: generate Doxygen comments for {module}",
             workdir=workdir)
        removed = cleanup_doxy_branches(eng.projname, module, keep=branch)
        print(f"[doxy] {module}: {branch} (+{changed}), "
              f"removed {removed} old branch(es)", file=sys.stderr)
    finally:
        eng.close()
        total_dur = time.perf_counter() - t_start
        print_stats(module, processed, created, recreated, usage,
                    total_dur=total_dur, branch=branch)
        

def _run(args) -> int:
    pp = ProjectPaths.current_or_none()
    if pp is None:
        sys.exit("ERROR: no current project; doxy needs an attachment "
                 "(make ai-global-attach …)")
    load_db(pp.db_path)

    modules = discover_modules()
    if args.module:
        if args.module not in modules:
            sys.exit(f"ERROR: unknown module {args.module!r}; "
                     f"available: {', '.join(modules)}")
        modules = [args.module]

    # --cleanup: только ветки, ни сеть ни модель не нужны
    if args.cleanup:
        projname = db.projpath_name_for(pp.repo_path)
        for m in modules:
            n = cleanup_doxy_branches(projname, m)
            print(f"[doxy] {m}: removed {n} branch(es)", file=sys.stderr)
        return 0

    args.base_url = llm.resolve_url(args.base_url)
    llm.check_health(args.base_url)
    model = llm.resolve_model(args.base_url, args.model)
    print(f"[doxy] endpoint={args.base_url} model={model} "
          f"force={args.force}", file=sys.stderr)

    lang = args.lang or str(db.get_param("doxy", "lang", "en"))
    lock = acquire_lock()
    try:
        state = {"runid": None, "usage": new_usage()}
        for m in modules:
            process(m, args.force, model, args.base_url, lang, state)
        if state["runid"] is not None:
            db.llmrun_finish(state["runid"], status="ok",
                             in_tokens=state["usage"]["prompt_tokens"],
                             out_tokens=state["usage"]["completion_tokens"],
                             requests=state["usage"]["requests"])
    finally:
        release_lock(lock)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Generate Doxygen comments.")
    ap.add_argument("--module")
    ap.add_argument("--force", action="store_true",
                    help="regenerate ALL comments (default: only missing)")
    ap.add_argument("--model", default="")
    ap.add_argument("--base-url", default="")
    ap.add_argument("--cleanup", action="store_true",
                    help="delete ai-doxy-<module>-d* branches and exit")
    ap.add_argument("--lang", default="")
    return _run(ap.parse_args())

if __name__ == "__main__":
    raise SystemExit(main())
