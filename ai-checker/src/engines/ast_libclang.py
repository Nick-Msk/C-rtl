"""libclang AST engine: per-function units with a PRECISE declaration
slice (only what the unit references), real C text as payload."""

from __future__ import annotations

import re
import sys
from datetime import datetime
from pathlib import Path

from clang.cindex import TranslationUnit, TranslationUnitLoadError

import db
import gitutil
from common import HEADER_EXTS, lang_of

from . import base

META = {"descr": "libclang AST: per-function units with a precise "
                 "declaration slice",
        "langs": ("c", "cpp")}

_STRATEGIES = ("standard",)

class Engine:
    rawlog_prefix = "ast"        # ast_1.raw, ast_2.raw, …
    def __init__(self, ctx: base.RunContext):
        try:
            from clang import cindex
        except ImportError as exc:
            raise ImportError("libclang missing: uv add libclang") from exc

        self.verbose = str(db.get_param("ast", "logging", "1")
                            ).strip().lower() not in ("0", "false", "no", "off")
        
        lib = str(db.get_param("ast", "libclang", "") or "").strip()
        if lib:
            if not Path(lib).is_file():
                sys.exit(f"ERROR: ast.libclang points to a missing file: {lib}")
            cindex.Config.set_library_file(lib)
        self.cx = cindex
        self.idx = cindex.Index.create()
        print(f"[ast] libclang: {self._lib_info()}", file=sys.stderr)

        self.runid = ctx.runid or 0

        # identity: inventory paths live under orig_root, module is a subdir
        self.orig_root = ctx.root.resolve()
        self.projname = db.projpath_name_for(self.orig_root)
        self.module = ctx.project

        self.strategy = db.ast_param(self.projname, "strategy",
                                     "standard", module=self.module)
        if self.strategy not in _STRATEGIES:
            sys.exit(f"ERROR: unknown ast strategy {self.strategy!r} for "
                     f"{self.projname}.{self.module}; "
                     f"known: {', '.join(_STRATEGIES)}")
        print(f"[ast] {self.module} strategy={self.strategy}", file=sys.stderr)

        # ONE checkout call, before anything derived from it
        self.checkout = gitutil.ensure_ast_checkout_updated(
            self.orig_root, self.projname, pinned=self._pinned(ctx))
        self.module_root = self.checkout / self.module

        self.ctx = base.RunContext(
            project=ctx.project, lang=ctx.lang,
            root=self.checkout, out_root=ctx.out_root,
            budget=ctx.budget, tag_chars=ctx.tag_chars,
            runid=ctx.runid,
            full_headers=ctx.full_headers, carry_hint=ctx.carry_hint)

        self._src: dict[Path, bytes] = {}
        self._names: set[str] = set()
        self._by_usr: dict = {}
        self._decl_text: dict[str, str] = {}
        self._decl_origin: dict[str, str] = {}
        self.stat = {"units_planned": 0, "files_parsed": 0,
                     "files_failed": 0, "diag_errors": 0,
                     "context_chars": 0, "payload_chars": 0}
        # cindex.py names 502 MACRO_INSTANTIATION; the C API calls it
        # MacroExpansion. Support both spellings.
        ck = cindex.CursorKind
        self._macro_ref = (getattr(ck, "MACRO_EXPANSION", None)
                           or getattr(ck, "MACRO_INSTANTIATION", None))


    def _expand(self, d) -> bool:
        """Whether to walk INTO this declaration for more refs.
        standard: types/macros anywhere in the repo; a callee gives its
        prototype only. cross_recursive (later): callee bodies as well."""
        if self.strategy == "standard":
            return (d.kind != self.cx.CursorKind.FUNCTION_DECL
                    and self._decl_origin.get(d.get_usr()) == "repo")
        return False

    def _lib_info(self) -> str:
        """Which libclang is ACTUALLY loaded: file + version + bindings.
        cindex exposes no version accessor, so ask the library itself.
        Every probe is guarded: a diagnostic must never kill a run."""

        conf = self.cx.conf
        try:
            path = conf.get_filename()
        except Exception as exc:  # noqa: BLE001
            path = f"<unresolved: {exc}>"
        try:
            fn = conf.lib.clang_getClangVersion
            fn.restype = self.cx._CXString
            fn.argtypes = []
            fn.errcheck = self.cx._CXString.from_result
            raw = fn()
            ver = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        except Exception as exc:  # noqa: BLE001
            ver = f"<unavailable: {exc}>"
        try:
            from importlib.metadata import version
            binds = version("libclang")
        except Exception:  # noqa: BLE001
            binds = "?"
        origin = "ast.libclang" if conf.library_file else "bundled/system"
        return f"{path} | {ver} | bindings {binds} ({origin})"

    def _pinned(self, ctx: base.RunContext) -> str | None:
        """This run's baseline sha, if already pinned. check.py pins it
        AFTER units(), so on the first pass it is absent -> follow git.
        Keyed by THIS runid on purpose: an older run's baseline is still
        alive until cleanup_project_baselines, and pinning to it would
        freeze the checkout on already-reviewed code."""
        br = gitutil.baseline_branch_name(ctx.project, ctx.runid)
        if not gitutil.branch_exists(br):
            return None
        r = gitutil.git("rev-parse", br, check=False)
        return r.stdout.strip() or None
    
    def _map(self, f: Path) -> Path:
        """Inventory path (orig_root/…) -> same relative path in checkout."""
        return (self.checkout
                / f.resolve().relative_to(self.orig_root)).resolve()

    def _flags(self) -> list[str]:
        p = db.ast_params(self.projname, self.module)
        sys_p = db.ast_params(self.projname, ".")

        flags = []
        if p.get("std"):
            flags.append("-std=" + p["std"])
        for d in (p.get("include_dirs") or "").split():
            if not d:
                continue
            path = Path(d)
            if not path.is_absolute():
                path = (self.module_root / path).resolve()   # ← МОДУЛЬ
            flags.append(f"-I{path}")
        for d in (p.get("defines") or "").split():
            if d:
                flags.append(f"-D{d}")
        flags += (p.get("extra_flags") or "").split()
        for d in (sys_p.get("include_dirs") or "").split():
            if d:
                flags += ["-isystem", d]
        print(f"[ast] {self.module} flags: {' '.join(flags)}", file=sys.stderr)
        return flags

    def _compile_cmd(self, path: Path, flags: list[str]) -> str:
        cc = db.ast_param(self.projname, "cc", "cc", module=self.module)
        def q(s: str) -> str:
            return f'"{s}"' if " " in s or '"' in s else s
        return " ".join([cc] + [q(f) for f in flags] + ["-c", q(str(path))])

   
    def _text(self, c) -> str:
        """Real C text of a cursor. libclang extents are BYTE offsets,
        so the cache holds bytes and we decode AFTER slicing — slicing a
        str with byte offsets shifts every block past the first non-ASCII
        character (→, — in doxygen comments) and cuts tokens in half."""
        e = c.extent
        if not e.start.file:
            return ""
        p = Path(e.start.file.name).resolve()
        if p not in self._src:
            self._src[p] = p.read_bytes()
        body = self._src[p][e.start.offset:e.end.offset].decode(
            "utf-8", errors="replace")
        doc = c.raw_comment or ""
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
                self._save_diag(path, flags, tu.diagnostics, "fatal", failed=True)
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
                self._save_diag(path, flags, tu.diagnostics,
                                f"{len(errors)} non-fatal error(s)",
                                failed=False)
                for d in errors[:3]:
                    print(f"  {d.spelling} at {d.location}", file=sys.stderr)
            
            return tu
        except TranslationUnitLoadError as exc:
            self._save_diag(path, flags, [], str(exc), failed=True)
            print(f"[ast] {path.name}: libclang failed: {exc}", file=sys.stderr)
            return None
        except Exception as exc:  # noqa: BLE001
            self._save_diag(path, flags, [], f"unexpected: {exc}", failed=True)
            print(f"[ast] {path.name}: unexpected error: {exc}", file=sys.stderr)
            return None
    
    def _save_error(self, path: Path, flags: list[str],
                    diagnostics, reason: str) -> Path:
        
        """Save diagnostic to reports/<project>/ast-error/<runid>/."""
        err_dir = (self.ctx.out_root / self.ctx.project
                / "ast-error" / str(self.runid))
        err_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        
        err_file = err_dir / f"{ts}_{path.name}.txt"
        with open(err_file, "w", encoding="utf-8") as f:
            f.write(f"File: {path}\n")
            f.write(f"Reason: {reason}\n")
            f.write(f"Runid: {self.runid}\n")
            f.write(f"Command: {self._compile_cmd(path, flags)}\n")   # ← НОВАЯ СТРОКА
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
        """Index EVERY top-level declaration of the translation unit,
        including those that came from #include. Filtering by _here
        here would throw away the very contracts the slice needs:
        FILE/va_list from stdio.h, logsimple from log.h, the module's
        own macros. Origin is recorded so recursion stays in-project."""

        kinds = (self.cx.CursorKind.STRUCT_DECL, self.cx.CursorKind.UNION_DECL,
                 self.cx.CursorKind.ENUM_DECL, self.cx.CursorKind.TYPEDEF_DECL,
                 self.cx.CursorKind.VAR_DECL, self.cx.CursorKind.FUNCTION_DECL,
                 self.cx.CursorKind.MACRO_DEFINITION)
        for c in tu.cursor.get_children():
            if c.kind not in kinds:
                continue
            if not c.extent.start.file:
                continue          # builtin / -D / synthetic — no source text
            u = c.get_usr()
            if not u or u in self._by_usr:
                continue
            self._by_usr[u] = c
            self._decl_text[u] = self._text(c)
            self._decl_origin[u] = self._origin(c)

    def _origin(self, c) -> str:
        """'project' for anything inside the checkout, 'external' for
        libc / brew headers, 'builtin' when clang has no file for it."""
        f = c.location.file
        if not f:
            return "builtin"
        try:
            Path(f.name).resolve().relative_to(self.checkout)
            return "project"
        except ValueError:
            return "external"

    def _refs(self, c) -> set[str]:
        kinds = [self.cx.CursorKind.TYPE_REF, self.cx.CursorKind.DECL_REF_EXPR,
                 self.cx.CursorKind.MEMBER_REF_EXPR, self.cx.CursorKind.CALL_EXPR]
        if self._macro_ref is not None:
            kinds.append(self._macro_ref)
        return {r.referenced.get_usr() for r in c.walk_preorder()
                if r.kind in kinds and r.referenced is not None}

    def _slice(self, fn) -> tuple[set[str], str]:
        usrs: set[str] = set()
        stack = list(self._refs(fn))
        while stack:
            u = stack.pop()
            if u in usrs or u not in self._by_usr:
                continue
            usrs.add(u)
            d = self._by_usr[u]
            if self._expand(d):
                stack.extend(self._refs(d))
        own = fn.canonical
        if own is not None and not own.is_definition():
            usrs.add(own.get_usr())
        if self.verbose:
            print(f"[ast]   fn {fn.spelling}: "
                f"{len(self._refs(fn))} direct refs, "
                f"{len(usrs)} in slice, "
                f"canonical={'decl' if own and not own.is_definition() else 'self'}",
                file=sys.stderr)
        return usrs, self._block(fn)

    def _emit(self, units, f: Path,
              hint: str, usrs: set[str], blocks: list[str]) -> None:
        if not blocks:
            return
        context = hint + self._context(usrs)
        payload = "\n\n".join(blocks)
        units.append(base.Unit(uid=f"{f.name}#{len(units) + 1}", files=(f,),
                               context=context, payload=payload))
        self.stat["context_chars"] += len(context)
        self.stat["payload_chars"] += len(payload)
        if self.verbose:
            print(f"[ast] emit {f.name}: {len(blocks)} block(s), "
                f"{len(usrs)} decl(s) in context, "
                f"payload={len(payload):,}, context={len(context):,}",
                file=sys.stderr)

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


    # ── selection ───────────────────────────────────────────────────
    def _exts(self) -> set[str]:
        raw = db.get_param("check", "extensions", None)
        exts = {e.strip().lower() for e in str(raw or "").split(",") if e.strip()}
        if not exts:
            sys.exit("ERROR: params check.extensions is empty or absent — "
                     "cannot tell source files from other compiler args")
        return exts

    def _built(self) -> set[str]:
        """Module-relative sources this build compiles (-c args of make)."""
        return {str(Path(s)) for s in
                db.ast_param(self.projname, "sources",
                             module=self.module).split()}

    def _select(self, files: list[Path]) -> list[Path]:
        """Inventory paths -> checkout paths of the files this build owns:
        compiled sources, plus the module's own headers (its API)."""
        exts, built = self._exts(), self._built()
        keep: list[Path] = []
        drop: list[str] = []
        for f in files:
            rel = f.resolve().relative_to(self.orig_root)
            if f.suffix.lower() not in exts:
                drop.append(f.name)
            elif str(Path(*rel.parts[1:])) in built or rel.parts[0] == self.module and f.suffix.lower() in HEADER_EXTS:
                keep.append(self.checkout / rel)
            else:
                drop.append(f.name)
        if drop:
            from common import brief_list
            print(f"[ast] {self.module}: not in this build: "
                  f"{brief_list(drop)}", file=sys.stderr)
        return keep

    # ── indexing ────────────────────────────────────────────────────
    def _file_scope(self, tu, f: Path) -> tuple[list[str], set[str]]:
        """Top-level declarations that are NOT function bodies: macros,
        typedefs, structs/enums, globals, and (for headers) prototypes.
        Returns (texts, referenced USRs) so the emit gets a real context:
        a header's file-scope unit must carry its dependencies (FILE,
        logsimple, invraise macros) or the LLM reviews it in isolation."""
        kinds = (self.cx.CursorKind.VAR_DECL,
                 self.cx.CursorKind.MACRO_DEFINITION,
                 self.cx.CursorKind.TYPEDEF_DECL,
                 self.cx.CursorKind.STRUCT_DECL,
                 self.cx.CursorKind.ENUM_DECL,
                 self.cx.CursorKind.FUNCTION_DECL)  # ← добавить прототипы
        out: list[str] = []
        empty = 0
        usrs: set[str] = set()
        for c in tu.cursor.get_children():
            if not self._here(c, f) or c.kind not in kinds:
                continue
            # Для FUNCTION_DECL — только прототипы, не определения
            if (c.kind == self.cx.CursorKind.FUNCTION_DECL
                    and c.is_definition()):
                continue  # тело уже в per_file через _functions
            t = self._text(c)
            if t.strip():
                out.append(t)
                usrs |= self._refs(c)
            else:
                empty += 1
        if empty:
            print(f"[ast] {f.name}: {empty} empty file-scope decl(s) skipped",
                  file=sys.stderr)
        return out, usrs

    def _index(self, paths: list[Path], flags: list[str]
               ) -> tuple[dict[Path, list], dict[Path, list[str]], list[Path]]:
        """Parse each file ONCE, index its decls, split functions from
        file-scope. Returns (per_file, scope, failed)."""
        per_file: dict[Path, list] = {}
        scope: dict[Path, list[str]] = {}
        failed: list[Path] = []
        for f in paths:
            if not f.is_file():
                print(f"[ast] {f.name}: missing in checkout", file=sys.stderr)
                failed.append(f)
                continue
            tu = self._parse(f, flags)
            if tu is None:
                failed.append(f)
                continue
            self._decls(tu, f)
            fns = self._functions(tu, f)
            is_header = f.suffix.lower() in HEADER_EXTS
            if not fns and not is_header:
                failed.append(f)
                continue
            per_file[f] = fns
            self.stat["files_parsed"] += 1
            if not is_header:
                scope[f] = self._file_scope(tu, f)
        return per_file, scope, failed

    # ── packing ─────────────────────────────────────────────────────
    def _pack(self, per_file: dict[Path, list], hint: str) -> list[base.Unit]:
        """Group functions of one file under the char budget; a group's
        context is the UNION of their declaration slices."""
        units: list[base.Unit] = []
        for f, fns in per_file.items():
            blocks: list[str] = []
            usrs: set[str] = set()
            size = len(hint)
            for fn in fns:
                refs, block = self._slice(fn)
                add = len(block) + sum(len(self._decl_text.get(u, ""))
                                       for u in refs - usrs)
                if blocks and size + self.ctx.budget < size + add:
                    self._emit(units, f, hint, usrs, blocks)
                    blocks, usrs, size = [], set(), len(hint)
                blocks.append(block)
                usrs |= refs
                size += add
            self._emit(units, f, hint, usrs, blocks)
        return units

    def _pinned(self, ctx: base.RunContext) -> str | None:
        """This run's baseline sha, if already pinned. check.py pins it
        AFTER units(), so on the first pass it is absent -> follow git."""
        br = gitutil.baseline_branch_name(ctx.project, ctx.runid)
        if not gitutil.branch_exists(br):
            return None
        r = gitutil.git("rev-parse", br, check=False)
        return r.stdout.strip() or None

    def _save_diag(self, path: Path, flags: list[str], diagnostics,
                   reason: str, *, failed: bool) -> Path:
        """reports/<proj>/ast-error/<runid>/:
        failed=True  -> <ts>_<name>.txt       (file NOT parsed)
        failed=False -> <ts>_<name>.diag.txt  (parsed, clang complained)
        """

        base = self.ctx.report_dir or (self.ctx.out_root / self.ctx.project)
        err_dir = base / "ast-error" / str(self.runid)

        err_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        suffix = ".txt" if failed else ".diag.txt"
        err_file = err_dir / f"{ts}_{path.name}{suffix}"
        with open(err_file, "w", encoding="utf-8") as f:
            f.write(f"File: {path}\nReason: {reason}\n")
            f.write(f"Runid: {self.runid}\nParsed: {not failed}\n")
            f.write(f"Command: {self._compile_cmd(path, flags)}\n")
            f.write(f"Flags: {' '.join(flags)}\n\n=== Diagnostics ===\n")
            for d in diagnostics:
                sev = ("Ignored", "Note", "Warning", "Error", "Fatal")[d.severity]
                f.write(f"\n[{sev}] {d.spelling}\n")
                f.write(f"Location: {d.location.file}:{d.location.line}:"
                        f"{d.location.column}\n")
                if d.children:
                    f.writelines(f"  -> {c.spelling}\n" for c in d.children)
        label = "FAILED" if failed else "parsed with errors"
        print(f"[ast] {path.name}: {label} ({reason}) -> {err_file}",
              file=sys.stderr)
        return err_file

    # ── orchestrator ────────────────────────────────────────────────
    def units(self, files: list[Path]) -> list[base.Unit]:
        paths = self._select(files)
        per_file, scope, failed = self._index(paths, self._flags())
        hint = base.suppression_hint(self.ctx.project,
                                     enabled=self.ctx.carry_hint,
                                     lang=self.ctx.lang)
        units = self._pack(per_file, hint)

        # file-scope units: non-function top-level decls of each source file
        for f, (parts, scope_usrs) in scope.items():
            if parts:
                self._emit(units, f, hint, scope_usrs, parts)
        if failed:
            self.stat["files_failed"] = len(failed)
            print(f"[ast] {self.ctx.project}: {len(failed)}/{len(paths)} "
                  f"file(s) NOT parsed — see reports/{self.ctx.project}"
                  f"/ast-error/{self.runid}/", file=sys.stderr)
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
