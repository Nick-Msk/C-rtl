"""libclang AST engine: per-function units with a PRECISE declaration
slice (only what the unit references), real C text as payload, and a
loud chunk fallback for files libclang cannot parse."""
from __future__ import annotations

import re
from pathlib import Path

import db
from common import HEADER_EXTS
from . import base, chunk

META = {"descr": "libclang AST: per-function units with a precise "
                 "declaration slice; chunk fallback on unparsable files",
        "langs": ("c", "cpp")}


class Engine:
    def __init__(self, ctx: base.RunContext):
        try:
            from clang import cindex
        except ImportError as exc:
            raise ImportError("libclang missing: uv add libclang") from exc
        self.cx = cindex
        self.ctx = ctx
        self.idx = cindex.Index.create()
        self._src: dict[Path, str] = {}
        self._names: set[str] = set()
        self.stat = {"units_planned": 0, "files_parsed": 0,
                     "files_fallback": 0, "diag_errors": 0,
                     "context_chars": 0, "payload_chars": 0}

    # ── indexing ────────────────────────────────────────────────────
    def _flags(self, files: list[Path]) -> list[str]:
        inc = {self.ctx.root}
        for f in files:
            inc.add(f.parent)
            inc.add(f.parent.parent / "include")
        for m in db.proj_modules():
            inc.add(self.ctx.root / m["relativepath"] / "include")
        flags = [f"-I{p}" for p in sorted(inc) if p.is_dir()]
        flags.append("-std=" + str(db.get_param("ast", "std", "c11")))
        flags += str(db.get_param("ast", "extra_flags", "")).split()
        return flags

    def _text(self, c) -> str:
        e = c.extent
        p = Path(e.start.file.name).resolve()
        if p not in self._src:
            self._src[p] = p.read_text(encoding="utf-8", errors="replace")
        return self._src[p][e.start.offset:e.end.offset]

    def _parse(self, path: Path, flags: list[str]):
        tu = self.idx.parse(str(path), args=flags,
                            options=self.cx.TranslationUnit
                            .PARSE_DETAILED_PROCESSING_RECORD
                            | self.cx.TranslationUnit.PARSE_INCOMPLETE)
        diags = list(tu.diagnostics)
        self.stat["diag_errors"] += sum(
            1 for d in diags if d.severity >= self.cx.Diagnostic.Error)
        if any(d.severity >= self.cx.Diagnostic.Fatal for d in diags):
            return None
        return tu

    def _here(self, c, path: Path) -> bool:
        return bool(c.location.file) and \
            Path(c.location.file.name).resolve() == path

    def _functions(self, tu, path: Path) -> list:
        out = []
        for c in tu.cursor.walk_preorder():
            if (c.kind == self.cx.CursorKind.FUNCTION_DECL
                    and c.is_definition() and self._here(c, path)):
                out.append(c)
                self._names.add(c.spelling)
        return out

    def _decls(self, tu, path: Path, into: dict[str, str]) -> None:
        kinds = (self.cx.CursorKind.STRUCT_DECL, self.cx.CursorKind.UNION_DECL,
                 self.cx.CursorKind.ENUM_DECL, self.cx.CursorKind.TYPEDEF_DECL,
                 self.cx.CursorKind.VAR_DECL, self.cx.CursorKind.FUNCTION_DECL,
                 self.cx.CursorKind.MACRO_DEFINITION)
        for c in tu.cursor.get_children():
            if self._here(c, path) and c.kind in kinds:
                into[c.get_usr()] = self._text(c)

    def _refs(self, fn) -> set[str]:
        refs = set()
        kinds = (self.cx.CursorKind.TYPE_REF, self.cx.CursorKind.DECL_REF_EXPR,
                 self.cx.CursorKind.MEMBER_REF_EXPR, self.cx.CursorKind.CALL_EXPR)
        for c in fn.walk_preorder():
            if c.kind in kinds and c.referenced is not None:
                refs.add(c.referenced.get_usr())
        return refs

    # ── planning ────────────────────────────────────────────────────
    def units(self, files: list[Path]) -> list[base.Unit]:
        ctx = self.ctx
        flags = self._flags(files)
        decls: dict[str, str] = {}
        per_file: dict[Path, list] = {}
        fallback: list[Path] = []
        for f in files:
            tu = self._parse(f, flags)
            if tu is None:
                fallback.append(f)
                continue
            self._decls(tu, f, decls)
            fns = self._functions(tu, f)
            if not fns and f.suffix.lower() not in HEADER_EXTS:
                fallback.append(f)
                continue
            per_file[f] = fns
            self.stat["files_parsed"] += 1

        hint = base.suppression_hint(ctx.project, enabled=ctx.carry_hint,
                                     lang=ctx.lang)
        units: list[base.Unit] = []
        for f, fns in per_file.items():
            payload_parts: list[str] = []
            refs: set[str] = set()
            size = len(hint)

            def flush() -> None:
                nonlocal payload_parts, refs, size
                if not payload_parts:
                    return
                context = hint + "\n\n".join(
                    decls[u] for u in sorted(refs) if u in decls)
                payload = "\n\n".join(payload_parts)
                units.append(base.Unit(uid=f"{f.name}#{len(units) + 1}",
                                       files=(f,), context=context,
                                       payload=payload))
                self.stat["context_chars"] += len(context)
                self.stat["payload_chars"] += len(payload)
                payload_parts, refs, size = [], set(), len(hint)

            for fn in fns:
                txt, r = self._text(fn), self._refs(fn)
                add = len(txt) + sum(len(decls.get(u, "")) for u in r - refs)
                if payload_parts and size + add > ctx.budget:
                    flush()
                payload_parts.append(txt)
                refs |= r
                size += add
            flush()
            # file-scope: macros / globals / types defined in this .c
            scope = [t for u, t in decls.items()
                     if u.startswith("c:") and False]  # placeholder, see below
        # file-scope units: non-function top-level decls of each source file
        for f in per_file:
            if f.suffix.lower() in HEADER_EXTS:
                continue
            tu = self._parse(f, flags)
            if tu is None:
                continue
            parts = [self._text(c) for c in tu.cursor.get_children()
                     if self._here(c, f)
                     and c.kind in (self.cx.CursorKind.VAR_DECL,
                                    self.cx.CursorKind.MACRO_DEFINITION)]
            if parts:
                payload = "\n\n".join(parts)
                units.append(base.Unit(uid=f"{f.name}:file-scope",
                                       files=(f,), context=hint,
                                       payload=payload))
                self.stat["context_chars"] += len(hint)
                self.stat["payload_chars"] += len(payload)

        if fallback:
            self.stat["files_fallback"] = len(fallback)
            if db.get_param("ast", "fallback", True):
                print(f"[ast] {ctx.project}: {len(fallback)} file(s) not "
                      f"parsable by libclang -> chunk fallback: "
                      f"{', '.join(p.name for p in fallback)}",
                      file=__import__("sys").stderr)
                units += chunk.Engine(ctx).units(fallback)
            else:
                print(f"[ast] ERROR: {len(fallback)} file(s) skipped "
                      f"(ast.fallback=0)", file=__import__("sys").stderr)
        self.stat["units_planned"] = len(units)
        return units

    def prompt(self, unit: base.Unit) -> str:
        body = (unit.context + "\n" + unit.payload) if unit.context else unit.payload
        return (f"Проект: `{self.ctx.project}`. "
                f"Проведи ревью исходников ниже.\n" + body)

    def render(self, unit: base.Unit, response: str) -> str:
        return response

    def parse(self, body: str) -> list[dict]:
        fs = base.parse_markdown(body)
        for f in fs:
            m = re.search(r"`([A-Za-z_]\w*)`", f["text"].splitlines()[0])
            if m and m.group(1) in self._names:
                f["symbol"] = m.group(1)
        return fs

    def getstat(self) -> dict:
        return dict(self.stat)

    def close(self) -> None:
        self.idx = None
        self._src.clear()
        