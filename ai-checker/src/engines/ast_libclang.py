"""libclang AST engine: per-function units with a PRECISE declaration
slice (only what the unit references), real C text as payload, and a
loud chunk fallback for files libclang cannot parse."""
from __future__ import annotations

import re
import sys
from datetime import datetime
from pathlib import Path

from clang.cindex import Diagnostic, TranslationUnit, TranslationUnitLoadError

import db
from common import HEADER_EXTS, lang_of

from . import base

META = {"descr": "libclang AST: per-function units with a precise "
                 "declaration slice; chunk fallback on unparsable files",
        "langs": ("c", "cpp")}


class Engine:
    rawlog_prefix = "ast"        # ast_1.raw, ast_2.raw, …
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
        self.runid = ctx.runid or 0
        self.stat = {"units_planned": 0, "files_parsed": 0,
                     "files_fallback": 0, "diag_errors": 0,
                     "context_chars": 0, "payload_chars": 0}

    # ── indexing ────────────────────────────────────────────────────
    def _flags(self) -> list[str]:
        """Build clang flags with include paths from project inventory."""
        p = db.ast_params(db.projpath_name_for(self.ctx.root))
        flags = []
        
        # Standard
        std = p.get("std") or "c11"
        flags.append(f"-std={std}")
        
        # Project include directories
        for d in (p.get("include_dirs") or "").split():
            if d:
                flags.append(f"-I{d}")
        
        # System include directories (clang doesn't add them automatically
        # when invoked via libclang API, only via command-line)
        sys_paths = self._system_include_paths()
        for sp in sys_paths:
            flags.append("-isystem")
            flags.append(sp)
        
        # Defines
        for d in (p.get("defines") or "").split():
            if d:
                flags.append(f"-D{d}")
        
        # Extra flags
        for f in (p.get("extra_flags") or "").split():
            if f:
                flags.append(f)
        
        # Log the full flag set for debugging
        print(f"[ast] flags: {' '.join(flags)}", file=sys.stderr)
        
        return flags

    def _system_include_paths(self) -> list[str]:
        """Get system include paths that clang would normally add.
        These are not captured by make -nB because the compiler adds them
        implicitly. We query clang's built-in search paths."""
        try:
            # Create a minimal translation unit to query default search paths
            tu = self.idx.parse(
                "dummy.c",
                args=["-x", "c", "-E", "-v"],
                unsaved_files=[(self.cx.UnsavedFile("dummy.c", b""))],
                options=self.cx.TranslationUnit.DETAILED_PROCESSING_RECORD
            )
            # Extract -isystem paths from diagnostics
            paths = []
            for d in tu.diagnostics:
                if "search starts here" in d.spelling:
                    # Parse the "search starts here:" block
                    for child in d.children:
                        if child.spelling.startswith("/"):
                            paths.append(child.spelling.strip())
            return paths
        except Exception:  # noqa: BLE001
            # Fallback: common system paths on macOS/Linux
            import platform
            if platform.system() == "Darwin":
                return [
                    "/Library/Developer/CommandLineTools/SDKs/MacOSX.sdk/usr/include",
                    "/usr/include",
                    "/usr/local/include",
                ]
            else:  # Linux
                return [
                    "/usr/include",
                    "/usr/local/include",
                    "/usr/include/x86_64-linux-gnu",
                ]

    def _supports_c23(self) -> bool:
        """Check if the bundled libclang supports C23 features."""
        try:
            from clang import cindex
            # Try parsing a minimal C23 feature (e.g., typeof)
            test_code = b"typeof(42) x = 0;"
            tu = cindex.Index.create().parse(
                "test.c",
                args=["-x", "c", "-std=c2x"],
                unsaved_files=[(cindex.UnsavedFile("test.c", test_code))],
                options=cindex.TranslationUnit.PARSE_INCOMPLETE
            )
            return not any(d.severity >= Diagnostic.Error for d in tu.diagnostics)
        except Exception:  # noqa: BLE001
            return False

    def _text(self, c) -> str:
        e = c.extent
        p = Path(e.start.file.name).resolve()
        if p not in self._src:
            self._src[p] = p.read_text(encoding="utf-8", errors="replace")
        body = self._src[p][e.start.offset:e.end.offset]
        doc = c.raw_comment or ""          # doxygen; extent его НЕ содержит
        return (doc + "\n" + body) if doc else body

    def _block(self, c) -> str:
        e = c.extent
        rel = Path(e.start.file.name).resolve().relative_to(self.ctx.root)
        return (f"### File: {rel} (lines {e.start.line}-{e.end.line})\n"
                f"```{lang_of(Path(e.start.file.name))}\n{self._text(c)}\n```\n")


    def _parse(self, path: Path, flags: list[str]) -> TranslationUnit | None:
        """Parse one file; return TranslationUnit or None on fatal error."""
        print(f"[ast] parsing {path.name} with {len(flags)} flags", file=sys.stderr)
        try:
            tu = self.idx.parse(str(path), args=flags,
                                options=self.cx.TranslationUnit
                                .PARSE_DETAILED_PROCESSING_RECORD
                                | self.cx.TranslationUnit.PARSE_INCOMPLETE)
            # Check for fatal errors
            fatal = [d for d in tu.diagnostics
                    if d.severity >= self.cx.Diagnostic.Fatal]
            if fatal:
                self._save_error(path, flags, tu.diagnostics, "fatal")
                print(f"[ast] {path.name}: FAILED ({len(fatal)} fatal error(s))",
                    file=sys.stderr)
                for d in fatal[:3]:
                    print(f"  {d.spelling} at {d.location}", file=sys.stderr)
                return None
            
            # Count non-fatal errors for stats
            errors = [d for d in tu.diagnostics
                    if d.severity >= self.cx.Diagnostic.Error]
            if errors:
                self.stat["diag_errors"] += len(errors)
                if self.stat["diag_errors"] <= 5:
                    print(f"[ast] {path.name}: {len(errors)} non-fatal error(s)",
                        file=sys.stderr)
            
            return tu
        except TranslationUnitLoadError as exc:
            self._save_error(path, flags, [], str(exc))
            print(f"[ast] {path.name}: libclang failed: {exc}", file=sys.stderr)
            return None
        except Exception as exc:  # noqa: BLE001
            self._save_error(path, flags, [], f"unexpected: {exc}")
            print(f"[ast] {path.name}: unexpected error: {exc}", file=sys.stderr)
            return None
    
    def _save_error(self, path: Path, flags: list[str],
                    diagnostics, reason: str) -> Path:
        """Save full diagnostic to reports/<proj>/ast-error/<runid>/."""
        err_root = self.ctx.out_root / self.ctx.project / "ast-error"
        err_dir = err_root / str(self.runid) if self.runid else err_root
        err_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        err_file = err_dir / f"{ts}_{path.name}.txt"
        with open(err_file, "w", encoding="utf-8") as f:
            f.write(f"File: {path}\n")
            f.write(f"Reason: {reason}\n")
            f.write(f"Runid: {self.runid}\n")
            f.write(f"Flags: {' '.join(flags)}\n\n")
            if diagnostics:
                f.write("=== Diagnostics ===\n")
                for d in diagnostics:
                    sev = ("Ignored", "Note", "Warning", "Error", "Fatal")[d.severity]
                    f.write(f"\n[{sev}] {d.spelling}\n")
                    f.write(f"Location: {d.location.file}:{d.location.line}:"
                            f"{d.location.column}\n")
                    if d.children:
                        f.writelines(f"  -> {child.spelling}\n"
                                     for child in d.children)
            else:
                f.write(f"Error: {reason}\n")
        print(f"[ast] {path.name}: FAILED ({reason}), saved to {err_file}",
              file=sys.stderr)
        return err_file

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

    def _decls(self, tu, path: Path) -> None:
        kinds = (self.cx.CursorKind.STRUCT_DECL, self.cx.CursorKind.UNION_DECL,
                 self.cx.CursorKind.ENUM_DECL, self.cx.CursorKind.TYPEDEF_DECL,
                 self.cx.CursorKind.VAR_DECL, self.cx.CursorKind.FUNCTION_DECL,
                 self.cx.CursorKind.MACRO_DEFINITION)
        for c in tu.cursor.get_children():
            if self._here(c, path) and c.kind in kinds:
                u = c.get_usr()
                self._by_usr[u] = c
                self._decl_text[u] = self._text(c)

    def _refs(self, c) -> set[str]:
        kinds = (self.cx.CursorKind.TYPE_REF, self.cx.CursorKind.DECL_REF_EXPR,
                 self.cx.CursorKind.MEMBER_REF_EXPR, self.cx.CursorKind.CALL_EXPR,
                 self.cx.CursorKind.MACRO_EXPANSION)
        return {r.referenced.get_usr() for r in c.walk_preorder()
                if r.kind in kinds and r.referenced is not None}

    def _slice(self, fn) -> tuple[set[str], str]:
        """(referenced USRs, payload block) for ONE function.
        Types/macros recurse transitively; a callee contributes its
        PROTOTYPE only — walking its body would inline the project."""
        usrs: set[str] = set()
        stack = list(self._refs(fn))
        while stack:
            u = stack.pop()
            if u in usrs or u not in self._by_usr:
                continue
            usrs.add(u)
            d = self._by_usr[u]
            if d.kind != self.cx.CursorKind.FUNCTION_DECL:
                stack.extend(self._refs(d))
        own = fn.canonical
        if own is not None and not own.is_definition():
            usrs.add(own.get_usr())          # свой контракт из .h
        return usrs, self._block(fn)

    def _context(self, usrs: set[str]) -> str:
        parts = []
        for u in sorted(usrs):
            d = self._by_usr.get(u)
            if d is None:
                continue
            if d.kind == self.cx.CursorKind.FUNCTION_DECL and d.is_definition():
                d = d.canonical or d         # прототип, не тело
            parts.append(self._text(d))
        return "\n\n".join(parts)

    def _emit(self, units, f: Path, 
              hint: str,
              usrs: set[str], 
              blocks: list[str]) -> None:
        """Close one packed group of functions into a Unit."""
        if not blocks:
            return
        context = hint + self._context(usrs)
        payload = "\n\n".join(blocks)
        units.append(base.Unit(uid=f"{f.name}#{len(units) + 1}", files=(f,),
                               context=context, payload=payload))
        self.stat["context_chars"] += len(context)
        self.stat["payload_chars"] += len(payload)

    # ── planning ────────────────────────────────────────────────────
    def units(self, files: list[Path]) -> list[base.Unit]:

        ctx = self.ctx
        flags = self._flags(files)
        per_file: dict[Path, list] = {}
        scope: dict[Path, list[str]] = {}
        fallback: list[Path] = []
        for f in files:
            tu = self._parse(f, flags)
            if tu is None:
                fallback.append(f); continue
            self._decls(tu, f)
            fns = self._functions(tu, f)
            if not fns and f.suffix.lower() not in HEADER_EXTS:
                fallback.append(f); continue
            per_file[f] = fns
            self.stat["files_parsed"] += 1
            if f.suffix.lower() not in HEADER_EXTS:
                scope[f] = [self._text(c) for c in tu.cursor.get_children()
                            if self._here(c, f) and c.kind in
                            (self.cx.CursorKind.VAR_DECL,
                             self.cx.CursorKind.MACRO_DEFINITION)]

        hint = base.suppression_hint(ctx.project, enabled=ctx.carry_hint,
                                     lang=ctx.lang)
        units: list[base.Unit] = []
        for f, fns in per_file.items():
            blocks: list[str] = []
            usrs: set[str] = set()
            size = len(hint)
            for fn in fns:
                refs, block = self._slice(fn)          # ← вот вызов
                add = len(block) + sum(len(self._decl_text.get(u, ""))
                                       for u in refs - usrs)
                if blocks and size + add > ctx.budget:
                    self._emit(units, f, hint, usrs, blocks)
                    blocks, usrs, size = [], set(), len(hint)
                blocks.append(block)
                usrs |= refs
                size += add
            self._emit(units, f, hint, usrs, blocks)

        # file-scope units: non-function top-level decls of each source file
        for f, parts in scope.items():
            if parts:
                self._emit(units, f, hint, set(), parts)

        if fallback:
            all_failed = len(fallback) == len(files)
            strict = db.get_param("ast", "strict", False)
            if all_failed:
                print(f"[ast] FATAL: ALL {len(files)} file(s) failed to parse; "
                    f"AST engine cannot review this project. "
                    f"See reports/{self.ctx.project}/ast-error/{self.runid}/",
                    file=sys.stderr)
                if strict:
                    raise RuntimeError(
                        f"AST engine: 0 of {len(files)} files parsable "
                        f"(ast.strict=1)")
                # иначе — chunk fallback, но уже с FATAL в stderr
                print("[ast] WARN: falling back to chunk engine "
                    "(set ast.strict=1 to abort instead)",
                    file=sys.stderr)
            else:
                print(f"[ast] {self.ctx.project}: {len(fallback)}/{len(files)} "
                    f"file(s) not parsable by libclang -> chunk fallback: "
                    f"{', '.join(p.name for p in fallback)}", file=sys.stderr)

        self.stat["units_planned"] = len(units)
        return units

    def prompt(self, unit: base.Unit) -> str:
        body = (unit.context + "\n" + unit.payload) if unit.context else unit.payload
        return db.load_prompt("ast", self.ctx.lang,
                              project=self.ctx.project, body=body)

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
