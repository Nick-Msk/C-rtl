"""Chunk review engine: the original ai-check strategy, extracted 1:1.

Files are packed into budget-sized chunks; headers travel as an extracted
types digest (+ bytag block) prepended to EVERY chunk, so the model always
sees the types without paying for full headers. Prompts are byte-identical
to the pre-refactor check.py.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import bytag
import db
from common import CPP_EXTS, lang_of
from fileutils import _FORWARD_DECL_RE

from . import base

META = {"name": "chunk",
        "descr": "pack files into budget-sized chunks with a shared types digest"}

def _strip_preprocessor(text: str) -> str:
    """Drop preprocessor directives, including multi-line continuations."""
    out, cont = [], False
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
    return re.sub(r'\bextern\s+"C"\s*{', "", text)


def _split_top_level(text: str) -> list[str]:
    """Split text into top-level declarations. A declaration ends at a
    `;` at brace depth 0; a function body `{...}` at depth 0 also ends it,
    unless the declaration started with typedef/struct/union/enum — then
    the trailing `} name;` belongs to the type definition.
    """
    decls: list[str] = []
    buf_start = depth = i = 0
    is_type = False
    n = len(text)
    while i < n:
        if i == buf_start and depth == 0:
            j = i
            while j < n and text[j].isspace():
                j += 1
            k = j
            while k < n and (text[k].isalnum() or text[k] == "_"):
                k += 1
            is_type = text[j:k] in ("typedef", "struct", "union", "enum")
            if j > i:
                buf_start = i = j
                continue
        c = text[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth = max(0, depth - 1)
            if depth == 0 and not is_type:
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


def _is_type_decl(decl: str) -> bool:
    s = decl.strip()
    if not s:
        return False
    if s.startswith("typedef"):
        return True
    if not s.startswith(("struct", "union", "enum")):
        return False
    eq, brace = s.find("="), s.find("{")
    if eq != -1 and (brace == -1 or eq < brace):
        return False        # `struct X v = {...};` is a variable, not a type
    return "{" in s or bool(_FORWARD_DECL_RE.match(s))


def extract_types(text: str) -> str:
    """Top-level struct/union/enum/typedef only; comments stripped."""
    text = _strip_preprocessor(text)
    text = _strip_comments(text)
    text = _strip_extern_c(text)
    return "\n\n".join(d for d in _split_top_level(text) if _is_type_decl(d))


def build_types_digest(headers: list[Path], root: Path) -> str:
    """Combine type declarations from all headers, with provenance."""
    parts: list[str] = []
    for h in headers:
        try:
            text = h.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        digest = extract_types(text)
        if digest:
            parts.append(f"/* === from {h.relative_to(root)} === */\n{digest}")
    return "\n\n".join(parts)


class Engine(base.Engine):
    def __init__(self, ctx: base.RunContext):
        super().__init__(ctx)
        self.stat = {"units_planned": 0, "context_chars": 0,
                     "payload_chars": 0, "dropped_tags": 0}

    def _file_types(self, files: list[Path]) -> dict[Path, str]:
        """Тип файла — ДАННЫЕ инвентаря (projfiles.type), не расширение.
        Учитывает и name-правила. Файла нет в инвентаре (сгенерирован) —
        фолбэк на карту расширений, которая тоже данные (projfiletypes)."""
        
        rows = {r["name"]: r["type"] for r in db.get_project_files()}
        inc = db.file_exts("include")
        out: dict[Path, str] = {}
        for f in files:
            try:
                rel = str(f.relative_to(self.ctx.root))
            except ValueError:
                rel = str(f)
            out[f] = rows.get(rel) or ("include" if f.suffix.lower() in inc
                                       else "source")
        return out

    def _types_block(self, headers: list[Path]) -> str:
        ctx = self.ctx
        digest = build_types_digest(headers, ctx.root)
        scanned = bytag.load_headers(headers, root=ctx.root)
        tagged, st = bytag.build_block(scanned, ctx.tag_chars)
        if st["dropped"]:
            self.stat["dropped_tags"] = len(st["dropped"])
            print(f"[ai-checker] ERROR: tag context over budget "
                  f"({st['bytes']}/{ctx.tag_chars}), dropped "
                  f"{len(st['dropped'])}: {', '.join(st['dropped'][:8])}"
                  f" — raise check.tag_context_chars", file=sys.stderr)
        if tagged:
            digest = digest + "\n\n" + tagged if digest else tagged
        if digest and ctx.module:
            dump = ctx.engine_root() / "_types.h"
            dump.parent.mkdir(parents=True, exist_ok=True)
            dump.write_text(digest + "\n", encoding="utf-8")
        if not digest:
            return ""
        fence = "cpp" if any(h.suffix.lower() in CPP_EXTS
                             for h in headers) else "c"
        return ("### GENERATED CACHE: _types.h — NOT a module file\n"
                "(declarations extracted from include/*.h for type "
                "resolution only; never report or edit it)\n"
                f"```{fence}\n{digest}\n```\n")

    def _read_block(self, f: Path) -> str:
        try:
            text = f.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = f.read_text(encoding="utf-8", errors="replace")
        return (f"### File: {f.relative_to(self.ctx.root)}\n"
                f"```{lang_of(f)}\n{text}\n```\n")

    def _drop_digest(self) -> None:
        """Стейл-дайджест от прошлого digest-прогона скормит fix.py
        устаревшие заголовки: _read_context читает файл по факту
        существования, а не по режиму этого прогона."""
        p = self.ctx.engine_root() / "_types.h"
        if p.is_file():
            p.unlink()

    def units(self, files: list[Path]) -> list[base.Unit]:
        ctx = self.ctx
        blocks = [(f, self._read_block(f)) for f in files]
        kinds = self._file_types(files)
        headers = [(f, b) for f, b in blocks if kinds[f] == "include"]
        sources = [(f, b) for f, b in blocks if kinds[f] != "include"]
        hint = base.suppression_hint(
            ctx.module, enabled=ctx.carry_hint, lang=ctx.lang)

        if not sources:
            content, types_block, mode = headers, "", "headers-only"
        elif (ctx.full_headers
              or sum(len(b) for _, b in blocks) + len(hint) <= ctx.budget):
            content, types_block = headers + sources, ""
            self._drop_digest()
            mode = "raw"
        else:
            content = sources
            types_block = self._types_block([f for f, _ in headers])
            mode = "digest"
        if hint:
            types_block += hint
        print(f"[ai-checker] {ctx.module}: chunk mode={mode} "
              f"files={len(blocks)} budget={ctx.budget}", file=sys.stderr)

        packed: list[list[tuple[Path, str]]] = []
        cur: list[tuple[Path, str]] = []
        cur_size = len(types_block)
        for f, block in content:
            if cur and cur_size + len(block) > ctx.budget:
                packed.append(cur)
                cur, cur_size = [], len(types_block)
            cur.append((f, block))
            cur_size += len(block)
        if cur or not packed:
            packed.append(cur)
        units = [base.Unit(uid=f"chunk-{i}",
                           files=tuple(f for f, _ in ch),
                           context=types_block,
                           payload="\n".join(b for _, b in ch))
                 for i, ch in enumerate(packed, 1)]
        self.stat["units_planned"] = len(units)
        self.stat["context_chars"] = len(types_block)
        self.stat["payload_chars"] = sum(len(u.payload) for u in units)
        return units