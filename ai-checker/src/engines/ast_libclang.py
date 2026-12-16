"""libclang AST engine: per-function units with a PRECISE declaration
slice (only what the unit references), real C text as payload."""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from clang.cindex import TranslationUnit, TranslationUnitLoadError

import db
import gitutil
from common import HEADER_EXTS, lang_of

from . import base

META = {"descr": "libclang AST: per-function units with a precise "
                 "declaration slice",
        "langs": ("c", "cpp")}

_STRATEGIES = ("standard",)

@dataclass
class _Obj:
    """One top-level AST object. kind is a short tag for planning logic;
    cursor carries the full clang cursor. is_definition decides whether
    it becomes payload (function body, macro body) or context (prototype,
    typedef, struct/enum, variable decl). A header's static inline is
    is_definition=True — that is exactly what the old logic missed."""
    cursor: Any
    kind: str          # 'fn_def' | 'fn_decl' | 'macro' | 'type' | 'var'
    is_definition: bool
    file: Path
    usr: str
    text: str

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
        print(f"[ast] DEBUG __init__: ctx.project={ctx.project}, self.module={self.module}", 
              file=sys.stderr)

        build_cmd = db.ast_param(self.projname, "build_cmd",
                                     "", module=self.module)
        print(f"[ast] {self.module} build_cmd={build_cmd}", file=sys.stderr)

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
        self._macros_by_name: dict[str, str] = {}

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

    def _log(self, *args, **kwargs) -> None:
        """Conditional stderr print, gated by ast.logging parameter."""
        if self.verbose:
            print(*args, file=sys.stderr, **kwargs)

    _KINDS = None  # lazy: needs cindex at runtime
    def _kinds(self) -> tuple:
        if self._KINDS is None:
            CK = self.cx.CursorKind
            self._KINDS = (CK.FUNCTION_DECL, CK.MACRO_DEFINITION,
                           CK.TYPEDEF_DECL, CK.STRUCT_DECL, CK.UNION_DECL,
                           CK.ENUM_DECL, CK.VAR_DECL)
        return self._KINDS

    def _classify(self, c) -> tuple[str, bool]:
        """(kind_tag, is_definition). A macro's body is its definition;
        a function is a definition only when its body is present
        (static inline in a header counts; a mere prototype does not)."""
        CK = self.cx.CursorKind
        if c.kind == CK.FUNCTION_DECL:
            return ("fn_def" if c.is_definition() else "fn_decl",
                    c.is_definition())
        if c.kind == CK.MACRO_DEFINITION:
            # Функциональные макросы (#define FOO(x) ...) проверяем как код (payload),
            # а простые константы и include-guards (#define BAR 1) оставляем в API-блоке заголовка.
            is_fn_macro = bool(getattr(c, "is_macro_function", lambda: False)())
            return ("macro", is_fn_macro)
        if c.kind in (CK.STRUCT_DECL, CK.UNION_DECL, CK.ENUM_DECL,
                      CK.TYPEDEF_DECL):
            return ("type", False)
        if c.kind == CK.VAR_DECL:
            return ("var", c.is_definition())
        return ("other", False)

    def _enumerate(self, tu) -> dict[Path, list[_Obj]]:
        """ONE pass over the TU. Returns {source_file: [objects]}.
        Every object carries its real origin file, so a header's
        static inline lives under the header's key and a .c's function
        body lives under the .c's key — no more separate _functions /
        _file_scope / _decls passes that disagree about what exists."""

        by_file: dict[Path, list[_Obj]] = {}
        kinds = self._kinds()
        for c in tu.cursor.get_children():
            if c.kind not in kinds:
                continue
            if not c.extent.start.file:
                continue                     # builtin / -D / synthetic
            f = Path(c.extent.start.file.name).resolve()
            kind, is_def = self._classify(c)
            usr = c.get_usr() or ""
            text = self._text(c)
            if not text.strip():
                continue
            obj = _Obj(cursor=c, kind=kind, is_definition=is_def,
                       file=f, usr=usr, text=text)
            by_file.setdefault(f, []).append(obj)
            if usr and usr not in self._by_usr:
                self._by_usr[usr] = c
                self._decl_text[usr] = text
                self._decl_origin[usr] = self._origin(c)
                if kind == "macro" and c.spelling:
                    self._macros_by_name[c.spelling] = usr
            if kind == "fn_def":
                self._names.add(c.spelling)
        return by_file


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
        self._log(f"[ast] DEBUG _flags: projname={self.projname}, module={self.module}")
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
        kinds = {self.cx.CursorKind.TYPE_REF, self.cx.CursorKind.DECL_REF_EXPR,
                 self.cx.CursorKind.MEMBER_REF_EXPR, self.cx.CursorKind.CALL_EXPR}
        out: set[str] = set()
        for r in c.walk_preorder():
            if r.kind in kinds and r.referenced is not None:
                out.add(r.referenced.get_usr())
            elif self._macro_ref is not None and r.kind == self._macro_ref:
                if r.referenced is not None:
                    out.add(r.referenced.get_usr())
                elif r.spelling in self._macros_by_name:
                    out.add(self._macros_by_name[r.spelling])
        return out

    def _expand(self, d) -> bool:
        """Whether to walk INTO this declaration for more refs."""
        if self.strategy == "standard":
            return (d.kind != self.cx.CursorKind.FUNCTION_DECL
                    and self._decl_origin.get(d.get_usr()) == "project")
        return False

    def _save_graph(self, obj_kind: str, name: str, header: str,
                    tree_lines: list[str], usrs: set[str], target_block: str) -> None:
        base_dir = self.ctx.report_dir or (self.ctx.out_root / self.ctx.project)
        gdir = base_dir / "ast_libclang" / "graphs" / str(self.runid)
        gdir.mkdir(parents=True, exist_ok=True)
        safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", name or "unnamed")
        gfile = gdir / f"{obj_kind}_{safe_name}.graph"

        parts = [header]
        if tree_lines:
            parts.append("\n=== Dependency Tree ===\n" + "\n".join(tree_lines))
        ctx_code = self._context(usrs)
        if ctx_code:
            parts.append("\n=== Slice Context ===\n" + ctx_code)
        parts.append("\n=== Target ===\n" + target_block)

        gfile.write_text("\n".join(parts), encoding="utf-8")

    def _slice(self, fn) -> tuple[set[str], str]:
        direct = self._refs(fn)
        usrs: set[str] = set()
        queue: list[tuple[str, int]] = [(u, 1) for u in sorted(direct)]
        tree_lines: list[str] = []

        while queue:
            u, lvl = queue.pop(0)
            if u in usrs or u not in self._by_usr:
                continue
            usrs.add(u)
            d = self._by_usr[u]
            origin = self._decl_origin.get(u, "?")
            tree_lines.append(f"{'  ' * lvl}L{lvl}: {d.spelling} ({d.kind.name}, {origin})")
            if self._expand(d):
                for child_u in sorted(self._refs(d)):
                    if child_u not in usrs:
                        queue.append((child_u, lvl + 1))

        own = fn.canonical
        if own is not None and not own.is_definition():
            usrs.add(own.get_usr())

        tag = "macro" if fn.kind == self.cx.CursorKind.MACRO_DEFINITION else "fn"
        canon_lbl = "decl" if own and not own.is_definition() else "self"
        header = (f"{tag} {fn.spelling}: {len(direct)} direct refs, "
                  f"{len(usrs)} in slice, canonical={canon_lbl}")

        block = self._block(fn)
        self._save_graph(tag, fn.spelling, header, tree_lines, usrs, block)
        return usrs, block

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
        self._log(f"[ast] emit {f.name}: {len(blocks)} block(s), "
          f"{len(usrs)} decl(s) in context, "
          f"payload={len(payload):,}, context={len(context):,}")

    def _context(self, usrs: set[str]) -> str:
        parts = []
        for u in sorted(usrs):
            if self._decl_origin.get(u) != "project":
                continue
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

        raw = db.ast_param(self.projname, "sources", module=self.module)
        self._log(f"[ast] DEBUG _built: projname={self.projname}, module={self.module}, sources={raw!r}")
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
            sub = rel.parts[1:]  # путь внутри модуля, например ('include', 'fs2.h')
            if f.suffix.lower() not in exts:
                drop.append(f.name)
            elif str(Path(*sub)) in built or (
                rel.parts[0] == self.module
                and len(sub) >= 2
                and sub[0] == "include"
                and f.suffix.lower() in HEADER_EXTS
            ):
                keep.append(self.checkout / rel)
            else:
                drop.append(f.name)

        if drop:
            from common import brief_list
            print(f"[ast] {self.module}: skipped (not in sources): "
                  f"{brief_list(drop)}", file=sys.stderr)
            
        print(f"[ast] {self.module}: selected {len(keep)} file(s): "
              f"{', '.join(p.name for p in keep)}", file=sys.stderr)
        return keep

    def _index(self, paths: list[Path], flags: list[str]
               ) -> tuple[dict[Path, list], dict[Path, list[str]], list[Path]]:
        """Parse each SOURCE file once; headers come through #include.
        A header parsed in isolation misses transitive definitions
        (fs2_internal_utils.h needs fs2.h's types, which it gets via
        the .c that includes both). Index the WHOLE TU of each .c.
        Returns (per_file, scope, failed)."""
        per_file: dict[Path, list] = {}
        scope: dict[Path, list[str]] = {}
        failed: list[Path] = []
        
        # Parse only .c files; headers arrive through their #include
        src_files = [f for f in paths if f.suffix.lower() not in HEADER_EXTS]
        hdr_files = [f for f in paths if f.suffix.lower() in HEADER_EXTS]
        
        for f in src_files:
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
        
        # Headers: index them from the .c TU that includes them.
        # If a header is not included by any .c in this build, parse
        # it standalone (best-effort, may have errors).
        parsed_hdrs: set[Path] = set()
        for f in per_file:
            tu = self._parse(f, flags)  # re-parse to get TU
            if tu is None:
                continue
            for c in tu.cursor.walk_preorder():
                if c.kind == self.cx.CursorKind.INCLUSION_DIRECTIVE:
                    inc_path = Path(c.extent.start.file.name).resolve()
                    if inc_path in hdr_files:
                        parsed_hdrs.add(inc_path)
                        self._decls(tu, inc_path)
        
        # Standalone parse for headers not included by any .c
        for f in hdr_files:
            if f in parsed_hdrs:
                continue
            if not f.is_file():
                failed.append(f)
                continue
            tu = self._parse(f, flags)
            if tu is None:
                failed.append(f)
                continue
            self._decls(tu, f)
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
        ctx = self.ctx
        flags = self._flags()
        
        # 1. Filter: only files this build compiles + module's own headers
        paths = self._select(files)
        wanted = set(paths)

        # 2. Parse each .c file ONCE; headers arrive through #include
        by_file: dict[Path, list[_Obj]] = {}
        failed: list[Path] = []
        src_paths = [p for p in paths if p.suffix.lower() not in HEADER_EXTS]

        seen_hdr_usrs: set[str] = set()
        for mapped in src_paths:
            if not mapped.is_file():
                print(f"[ast] {mapped.name}: missing in checkout", file=sys.stderr)
                failed.append(mapped)
                continue
            tu = self._parse(mapped, flags)
            if tu is None:
                failed.append(mapped)
                continue
            for f, objs in self._enumerate(tu).items():
                if f == mapped:
                    by_file.setdefault(f, []).extend(objs)
                else:
                    # Заголовок: берём каждый символ только один раз, даже если #include в 6 .c-файлах
                    for o in objs:
                        key = o.usr or f"{f}:{o.text[:64]}"
                        if key not in seen_hdr_usrs:
                            seen_hdr_usrs.add(key)
                            by_file.setdefault(f, []).append(o)
            self.stat["files_parsed"] += 1

        # 2. Drop objects from files we did NOT ask to review (libc,
        #    brew headers, unrelated modules). They stay in _by_usr
        #    for slice resolution — just not emitted as units.
        for f in list(by_file):
            if f not in wanted:
                del by_file[f]

        # 3. Plan: every definition (function body, macro body,
        #    static inline) is a payload unit; every non-definition
        #    in a module's header is the API unit of that header.
        hint = base.suppression_hint(ctx.project, enabled=ctx.carry_hint,
                                     lang=ctx.lang)
        units: list[base.Unit] = []
        for f, objs in by_file.items():
            payload_objs = [o for o in objs if o.is_definition]
            api_objs     = [o for o in objs if not o.is_definition]

            # payload -> function-style units (existing _pack logic)
            if payload_objs:
                blocks: list[str] = []
                usrs: set[str] = set()
                size = len(hint)
                for o in payload_objs:
                    refs, block = self._slice(o.cursor)
                    add = len(block) + sum(len(self._decl_text.get(u, ""))
                                           for u in refs - usrs)
                    if blocks and size + add > ctx.budget:
                        self._emit(units, f, hint, usrs, blocks)
                        blocks, usrs, size = [], set(), len(hint)
                    blocks.append(block)
                    usrs |= refs
                    size += add
                self._emit(units, f, hint, usrs, blocks)

            # api -> one unit per header, carrying its own dependencies
            if api_objs:
                api_usrs: set[str] = set()
                api_blocks: list[str] = []
                for o in api_objs:
                    api_blocks.append(o.text)
                    api_usrs |= self._refs(o.cursor)
                if api_blocks:
                    self._emit(units, f, hint, api_usrs, api_blocks)

        # 4. Failed files: no fallback — the user configured a strategy.
        if failed:
            self.stat["files_failed"] = len(failed)
            print(f"[ast] {ctx.project}: {len(failed)}/{len(wanted)} "
                  f"file(s) NOT parsed — see reports/{ctx.project}"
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
