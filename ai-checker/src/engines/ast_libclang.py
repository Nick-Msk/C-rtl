"""libclang AST engine: per-function units with a PRECISE declaration
slice (only what the unit references), real C text as payload."""

from __future__ import annotations

import ctypes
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
from paths import ProjectPaths

from . import base

META = {"descr": "libclang AST: per-function units with a precise "
                 "declaration slice",
        "langs": ("c", "cpp")}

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

class Engine(base.Engine):
    def __init__(self, ctx: base.RunContext):
        super().__init__(ctx)
        # logging first: _log() is used below
        self.verbose = str(db.get_param("ast", "logging", "1")
                           ).strip().lower() not in ("0", "false", "no", "off")

        # system-dependent bootstrap: library load + native function binding
        self.cx, self.idx, self._is_fn_macro = self._get_clang()

        # identity: inventory paths live under orig_root, module is a subdir
        self.runid = ctx.runid or 0

        self.orig_root = ctx.root.resolve()
        self.projname = db.projpath_name_for(self.orig_root)
        self.module = ctx.module

        # strategy: ONE source of truth; _load_strategy sets self.strategy
        sp = self._load_strategy()
        if sp["packtype"] != "unit":
            sys.exit(f"ERROR: packtype={sp['packtype']!r} not implemented "
                     f"(strategy {self.strategy!r})")
        self.review_kinds = {s.strip() for s in sp["review_kinds"].split(",")
                             if s.strip()}
        self.load_external = sp["loadexternal"].strip().lower() not in (
            "0", "false", "no", "off")
        for attr, key in (("macro_min_lines", "macro_min_lines"),
                          ("unit_max_size", "unitmaxsize")):
            try:
                setattr(self, attr, max(1, int(sp[key])))
            except ValueError:
                sys.exit(f"ERROR: strategy {self.strategy!r}: "
                         f"{key}={sp[key]!r} is not an integer")
        cmd = db.ast_param(self.projname, "build_cmd", "", module=self.module)
        print(f"[ast] {self.module} strategy={self.strategy} "
              f"packtype={sp['packtype']} build_cmd={cmd}", file=sys.stderr)

        # ONE checkout call, before anything derived from it
        self.checkout = gitutil.ensure_ast_checkout_updated(
            self.orig_root, self.projname, pinned=self._pinned(ctx))
        # self.module_rel = self._module_relpath()
        # mr = self.module_rel
        # self.orig_module_root = (self.orig_root if mr == MODULE_ROOT
        #                          else self.orig_root / mr)
        # self.module_root = (self.checkout if mr == MODULE_ROOT
        #                     else self.checkout / mr)
        
        self.ctx = base.RunContext(
            module=ctx.module, 
            lang=ctx.lang,
            root=self.checkout, 
            out_root=ctx.out_root,
            budget=ctx.budget, 
            tag_chars=ctx.tag_chars,
            runid=ctx.runid, 
            engine=ctx.engine,
            report_dir=ctx.report_dir,
            full_headers=ctx.full_headers, 
            carry_hint=ctx.carry_hint)

        # cursor-kind registries
        CK = self.cx.CursorKind
        self._kind_name = {
            CK.FUNCTION_DECL:    "fn",
            CK.MACRO_DEFINITION: "macro",
            CK.STRUCT_DECL:      "struct",
            CK.UNION_DECL:       "union",
            CK.ENUM_DECL:        "enum",
            CK.TYPEDEF_DECL:     "typedef",
            CK.VAR_DECL:         "var",
        }
        self._tag_kinds = {CK.STRUCT_DECL, CK.UNION_DECL, CK.ENUM_DECL}
        # cindex.py names 502 MACRO_INSTANTIATION; the C API calls it
        # MacroExpansion. Support both spellings.
        self._macro_ref = (getattr(CK, "MACRO_EXPANSION", None)
                           or getattr(CK, "MACRO_INSTANTIATION", None))

        # per-run state
        self._src: dict[Path, bytes] = {}
        self._names: set[str] = set()
        self._by_usr: dict = {}
        self._decl_text: dict[str, str] = {}
        self._decl_origin: dict[str, str] = {}
        self._macros_by_name: dict[str, str] = {}
        self._raw_seen: dict[str, int] = {}
        self.stat = {"units_planned": 0, "files_parsed": 0,
                     "files_failed": 0, "diag_errors": 0,
                     "units_overflow": 0,
                     "context_chars": 0, "payload_chars": 0}
        self._public_fn_names: set[str] = set()
        self._unit_graph: dict[int, str] = {}   # ordinal (== '## Part i') -> graph stem
        self._units: list[base.Unit] = []
        pp = ProjectPaths.current()
        self.module_rel = self._module_relpath()
        self.orig_module_root = pp.module_root_rel(self.module_rel)
        self.module_root = pp.checkout_module_root(self.module_rel)
        self.stat = {"units_planned": 0, "files_parsed": 0,
                     "files_failed": 0, "diag_errors": 0,
                     "units_overflow": 0,
                     "context_chars": 0, "payload_chars": 0}

    def _get_clang(self):
        """Load libclang and bind the one C function the Python bindings
        never wrapped. Everything system-dependent lives HERE so __init__
        stays pure context assembly and the failure point is single.
        Returns (cindex, index, is_fn_macro_callable)."""
        try:
            from clang import cindex
        except ImportError:
            sys.exit("ERROR: libclang missing: uv add libclang")

        # library BEFORE Index.create()
        lib = str(db.get_param("ast", "libclang", "") or "").strip()
        if lib:
            if not Path(lib).is_file():
                sys.exit(f"ERROR: ast.libclang points to a missing file: {lib}")
            cindex.Config.set_library_file(lib)
        idx = cindex.Index.create()

        # clang_Cursor_isMacroFunctionLike: 0 occurrences in cindex.py,
        # same as clang_getClangVersion. The library HAS it since clang
        # 3.9 — ask it directly, do not guess via getattr fallbacks.
        try:
            fn = cindex.conf.lib.clang_Cursor_isMacroFunctionLike
        except AttributeError:
            sys.exit("ERROR: libclang lacks clang_Cursor_isMacroFunctionLike; "
                     f"loaded: {self._lib_info(cindex)}")
        fn.restype = ctypes.c_uint
        fn.argtypes = [cindex.Cursor]      # CXCursor передаётся по значению

        print(f"[ast] libclang: {self._lib_info(cindex)}", file=sys.stderr)
        return cindex, idx, fn

    def _lib_info(self, cx) -> str:
        """Which libclang is ACTUALLY loaded: file + version + bindings.
        cindex exposes no version accessor, so ask the library itself.
        Every probe is guarded: a diagnostic must never kill a run."""
        conf = cx.conf
        try:
            path = conf.get_filename()
        except Exception as exc:  # noqa: BLE001
            path = f"<unresolved: {exc}>"
        try:
            fn = conf.lib.clang_getClangVersion
            fn.restype = cx._CXString
            fn.argtypes = []
            fn.errcheck = cx._CXString.from_result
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

    
    _REQUIRED_PARAMS = ("review_kinds", "macro_min_lines", "packtype",
                    "unitmaxsize", "loadexternal")

    def _load_strategy(self) -> dict[str, str]:
        """The module picks a strategy NAME; every knob comes from that
        strategy's rows. No hardcoded fallbacks: a strategy without
        parameters is not a strategy."""
        name = db.ast_param(self.projname, "strategy", "", module=self.module)
        if not name:
            sys.exit(f"ERROR: {self.projname}.{self.module}: "
                     f"ast_projparams.strategy is empty — run ai-ast-init")
        sp = db.ast_strategy_values(name)
        if not sp:
            sys.exit(f"ERROR: unsupported strategy {name!r}, "
                     f"no parameters provided")
        missing = [k for k in self._REQUIRED_PARAMS if k not in sp]
        if missing:
            sys.exit(f"ERROR: strategy {name!r} missing parameter(s): "
                     f"{', '.join(missing)}")
        self.strategy = name
        return sp

    def _log(self, *args, **kwargs) -> None:
        """Conditional stderr print, gated by ast.logging parameter."""
        if self.verbose:
            print(*args, file=sys.stderr, **kwargs)

    def _kinds(self) -> tuple:
        cached = getattr(self, "_KINDS", None)
        if cached is None:
            CK = self.cx.CursorKind
            cached = (CK.FUNCTION_DECL, 
                      CK.MACRO_DEFINITION, 
                      CK.TYPEDEF_DECL,
                      CK.STRUCT_DECL, 
                      CK.UNION_DECL, 
                      CK.ENUM_DECL, 
                      CK.VAR_DECL)
            self._KINDS = cached
        return cached

    def _classify(self, c) -> tuple[str, bool]:
        """(kind_tag, is_definition). kind_tag names the graph/raw file;
        is_definition decides payload vs context. A typedef wrapping a
        tag takes the TAG's name and the typedef's extent (it covers the
        alias name too, the inner struct's extent does not)."""

        CK = self.cx.CursorKind
        name = self._kind_name.get(c.kind, "other")
        if c.kind == CK.FUNCTION_DECL:
            return (name, c.is_definition())        # static inline = True
        if c.kind == CK.MACRO_DEFINITION:
            return (name, bool(self._is_fn_macro(c)))
        
        if c.kind == CK.TYPEDEF_DECL:
            for ch in c.get_children():
                if ch.kind in self._tag_kinds:
                    return (self._kind_name[ch.kind], True)
            return (name, False)                    # typedef unsigned long …
        if c.kind in self._tag_kinds:
            return (name, c.is_definition())        # forward decl -> False
        if c.kind == CK.VAR_DECL:
            return (name, c.is_definition())
        return (name, False)
    
    def _drop_inner_tag_decls(self, objs: list[_Obj]) -> list[_Obj]:
        """Убирает STRUCT/UNION/ENUM, объявленные прямо внутри TYPEDEF_DECL
        (например, `typedef struct fs2 { ... } fs2;`), оставляя сам TYPEDEF."""
        CK = self.cx.CursorKind
        tag_kinds = {CK.STRUCT_DECL, CK.UNION_DECL, CK.ENUM_DECL}
        typedef_spans = [
            (o.cursor.extent.start.offset, o.cursor.extent.end.offset)
            for o in objs if o.cursor.kind == CK.TYPEDEF_DECL
        ]
        if not typedef_spans:
            return objs

        out: list[_Obj] = []
        for o in objs:
            if o.cursor.kind in tag_kinds:
                s, e = o.cursor.extent.start.offset, o.cursor.extent.end.offset
                if any(ts <= s and e <= te and (ts, te) != (s, e)
                       for ts, te in typedef_spans):
                    continue
            out.append(o)
        return out

    def _reviewable(self, o: _Obj) -> bool:
        """Whether this object deserves its OWN LLM request.
        Functions are ALWAYS sent (even one-liners); macros require
        at least macro_min_lines lines of extent; other kinds are
        filtered by review_kinds."""
        if not o.is_definition or o.kind not in self.review_kinds:
            return False
        if o.kind == "fn":
            return True  # functions always reviewed
        if o.kind == "macro":
            e = o.cursor.extent
            return (e.end.line - e.start.line + 1) >= self.macro_min_lines
        # struct/union/var/enum: always reviewed if in review_kinds
        return True

    def _is_module_header(self, f: Path) -> bool:
        """Файл — заголовок текущего модуля (внутри module_root)."""
        if f.suffix.lower() not in HEADER_EXTS:
            return False
        try:
            f.resolve().relative_to(self.module_root)
            return True
        except ValueError:
            return False

    def _is_private_fn(self, fn) -> bool:
        """True для статических функций и для не-статических без прототипа
        в .h модуля. Пометка понадобится для исключения из контроля
        инвариантов."""
        if fn.kind != self.cx.CursorKind.FUNCTION_DECL:
            return False
        if fn.storage_class == self.cx.StorageClass.STATIC:
            return True
        return fn.spelling not in self._public_fn_names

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

            CK = self.cx.CursorKind
            if (c.kind == CK.FUNCTION_DECL and not c.is_definition()
                    and self._is_module_header(f)):
                self._public_fn_names.add(c.spelling)

            if usr and usr not in self._by_usr:
                self._by_usr[usr] = c
                self._decl_text[usr] = text
                self._decl_origin[usr] = self._origin(c)
                if kind == "macro" and c.spelling:
                    self._macros_by_name[c.spelling] = usr
            if is_def and c.spelling:
                self._names.add(c.spelling)
        return {f: self._drop_inner_tag_decls(objs) for f, objs in by_file.items()}

    def _expand(self, d) -> bool:
        """Whether to walk INTO this declaration for more refs."""
        if self.strategy == "standard":
            return (d.kind != self.cx.CursorKind.FUNCTION_DECL
                    and self._decl_origin.get(d.get_usr()) == "repo")
        return False

    def _pinned(self, ctx: base.RunContext) -> str | None:
        """This run's baseline sha, if already pinned. check.py pins it
        AFTER units(), so on the first pass it is absent -> follow git.
        Keyed by THIS runid on purpose: an older run's baseline is still
        alive until cleanup_project_baselines, and pinning to it would
        freeze the checkout on already-reviewed code."""

        pp = ProjectPaths.current()
        br = gitutil.FixTreeId(pp, ctx.module, ctx.runid).ref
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
        sys_p = db.ast_params(self.projname, db.AST_SYSTEM_SCOPE)

        flags = []
        if p.get("std"):
            flags.append("-std=" + p["std"])
        for d in (p.get("include_dirs") or "").split():
            if not d:
                continue
            path = Path(d)
            if not path.is_absolute():
                path = (self.checkout / path).resolve()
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
        if c.kind == self.cx.CursorKind.MACRO_DEFINITION:
            body = self._macro_full_text(c)           # с #define и всеми \-строками
        else:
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
    
    def _origin(self, c) -> str:
        """'module' for anything inside the checkout, 'external' for
        libc / brew headers, 'builtin' when clang has no file for it."""
        f = c.location.file
        if not f:
            return "builtin"
        try:
            Path(f.name).resolve().relative_to(self.checkout)
            return "repo"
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
    
    def _raw_stem(self, o: _Obj) -> str:
        """Graph file and raw prompt share ONE stem: <kind>_<name>.
        Collisions (two static fns of the same name in different files)
        get a numeric suffix instead of overwriting each other."""

        name = o.cursor.spelling or ""
        if not name or "unnamed at" in name:
            name = f"{o.file.stem}_{o.cursor.extent.start.line}"
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
        base = f"{o.kind}_{safe}"
        n = self._raw_seen.get(base, 0) + 1
        self._raw_seen[base] = n
        return base if n == 1 else f"{base}_{n}"

    def _save_graph(self, stem: str, header: str, tree_lines: list[str],
                    usrs: set[str], target_block: str) -> None:
        """A graph is a RESULT of the engine, not a log: written on EVERY
        run regardless of ast.logging. Pairs with rawdata/<runid>/<stem>.raw.
        report_dir already IS reports/<proj>/ast_libclang/ — no extra segment."""

        gdir = self.ctx.engine_root() / "graphs" / str(self.runid)
        gdir.mkdir(parents=True, exist_ok=True)
        parts = [header]
        if tree_lines:
            parts.append("\n=== Dependency Tree ===\n" + "\n".join(tree_lines))
        code = self._context(usrs)
        if code:
            parts.append("\n=== Slice Context ===\n" + code)
        parts.append("\n=== Target ===\n" + target_block)
        (gdir / f"{stem}.graph").write_text("\n".join(parts), encoding="utf-8")

    def _slice(self, o: _Obj) -> tuple[set[str], str, str]:
        """Returns (slice USRs, payload block, raw/graph stem)."""

        fn = o.cursor
        direct = self._refs(fn)
        usrs: set[str] = set()
        queue: list[tuple[str, int]] = [(u, 1) for u in sorted(direct)]
        tree: list[str] = []
        while queue:
            u, lvl = queue.pop(0)
            if u in usrs or u not in self._by_usr:
                continue
            usrs.add(u)
            d = self._by_usr[u]
            tree.append(f"{'  ' * lvl}L{lvl}: {d.spelling} "
                        f"({d.kind.name}, {self._decl_origin.get(u, '?')})")
            if self._expand(d):
                for cu in sorted(self._refs(d)):
                    if cu not in usrs:
                        queue.append((cu, lvl + 1))
        own = fn.canonical
        if own is not None and not own.is_definition():
            usrs.add(own.get_usr())

        CK = self.cx.CursorKind
        if fn.kind == CK.MACRO_DEFINITION:
            tag = "macro"
        elif self._is_private_fn(fn):
            tag = "priv_fn"
        else:
            tag = "fn"
        canon = "decl" if own and not own.is_definition() else "self"
        header = (f"{tag} {fn.spelling}: {len(direct)} direct refs, "
                  f"{len(usrs)} in slice, canonical={canon}")
        block = self._block(fn)
        stem = self._raw_stem(o)
        self._save_graph(stem, header, tree, usrs, block)   # ВСЕГДА
        self._log(f"[ast]   {header}")
        return usrs, block, stem
    
    def _context(self, usrs: set[str]) -> str:
        """Repo declarations always; external (libc/brew) only when
        ast_projparams.loadexternal is on. Recursion stays repo-only
        regardless (_expand) — otherwise FILE drags in half of stdio."""
        parts = []
        for u in sorted(usrs):
            origin = self._decl_origin.get(u)
            if origin != "module" and not (self.load_external
                                            and origin == "external"):
                continue
            d = self._by_usr.get(u)
            if d is None:
                continue
            if d.kind == self.cx.CursorKind.FUNCTION_DECL and d.is_definition():
                d = d.canonical or d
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
        """Repo-relative sources this build compiles (-c args of make)."""

        raw = db.ast_param(self.projname, "sources", module=self.module)
        self._log(f"[ast] DEBUG _built: projname={self.projname}, module={self.module}, sources={raw!r}")
        return {str(Path(s)) for s in
                raw.split()}

    def _select(self, files: list[Path]) -> list[Path]:
        """Inventory -> checkout paths of what THIS build owns.
        Two different anchors, on purpose: the checkout mirrors the
        REPO, while `built` is REPO-relative (that is where make ran).
        Slicing parts[1:] conflated them and broke module '.'."""
        
        exts, built = self._exts(), self._built()
        keep: list[Path] = []
        drop: list[str] = []
        for f in files:
            f = f.resolve()
            rel = f.relative_to(self.orig_root)            # repo-relative
            try:
                sub = f.relative_to(self.orig_module_root)  # module-relative
            except ValueError:
                drop.append(f.name)      # запинен вне каталога модуля
                continue
            if f.suffix.lower() not in exts:
                drop.append(f.name)
            elif str(rel) in built or (
                    sub.parts[0] == "include"
                    and f.suffix.lower() in HEADER_EXTS):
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

    def _save_diag(self, path: Path, flags: list[str], diagnostics,
                   reason: str, *, failed: bool) -> Path:
        """reports/<proj>/ast-error/<runid>/:
        failed=True  -> <ts>_<name>.txt       (file NOT parsed)
        failed=False -> <ts>_<name>.diag.txt  (parsed, clang complained)
        """

        base = self.ctx.engine_root()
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

    def parse(self, body: str) -> list[dict]:
        fs = base.parse_markdown(body)
        for f in fs:
            idx = f.get("chunk", 1) - 1
            if 0 <= idx < len(self._units):
                f["graph_name"] = self._units[idx].raw_name
        return fs
    
    # ── parsing ─────────────────────────────────────────────────────
    def _parse_sources(self, paths: list[Path], flags: list[str]
                       ) -> tuple[dict[Path, list[_Obj]], list[Path]]:
        """Parse each .c ONCE; headers arrive through its #include.
        A header seen in several TUs contributes each symbol once.
        Returns (objects_by_file, failed_paths)."""
        by_file: dict[Path, list[_Obj]] = {}
        seen: set[str] = set()
        failed: list[Path] = []
        for p in [q for q in paths if q.suffix.lower() not in HEADER_EXTS]:
            if not p.is_file():
                print(f"[ast] {p.name}: missing in checkout", file=sys.stderr)
                failed.append(p)
                continue
            tu = self._parse(p, flags)
            if tu is None:
                failed.append(p)
                continue
            for f, objs in self._enumerate(tu).items():
                for o in objs:
                    if f != p:            # header: dedup across TUs
                        key = o.usr or f"{f}:{o.cursor.extent.start.offset}"
                        if key in seen:
                            continue
                        seen.add(key)
                    by_file.setdefault(f, []).append(o)
            self.stat["files_parsed"] += 1
        return by_file, failed

    def _macro_full_text(self, c) -> str:
        """MACRO_DEFINITION's extent starts AT THE MACRO NAME, not at the
        '#define' directive, so slicing by extent loses the directive and
        hands the model a syntactically invalid fragment. Read line-wise
        from column 0 of the #define line to the last backslash-continued
        line — that is the real, complete, valid definition."""

        e = c.extent
        if not e.start.file:
            return ""
        p = Path(e.start.file.name).resolve()
        if p not in self._src:
            self._src[p] = p.read_bytes()
        lines = self._src[p].decode("utf-8", errors="replace").split("\n")
        start = e.start.line - 1                      # libclang is 1-based
        if start < 0 or start >= len(lines):
            return ""
        parts, i = [lines[start]], start              # column 0 -> ловит #define
        while lines[i].rstrip().endswith("\\") and i + 1 < len(lines):
            i += 1
            parts.append(lines[i])
        return "\n".join(parts)

    def _reviewed(self, by_file: dict[Path, list[_Obj]],
                  wanted: set[Path]) -> dict[Path, list[_Obj]]:
        """Keep only files this build owns. Objects of other files stay
        in _by_usr for slice resolution — context, not payload."""
        return {f: objs for f, objs in by_file.items() if f in wanted}

    def _unit_for(self, o: _Obj, hint: str) -> base.Unit | None:
        """One definition -> one unit. Over the cap there is nothing
        sane to send: splitting a function destroys the slice, so the
        unit is REFUSED loudly instead of silently truncated."""

        usrs, block, stem = self._slice(o)
        context = hint + self._context(usrs)
        total = len(context) + len(block)
        if total > self.unit_max_size:
            self.stat["units_overflow"] += 1
            print(f"ERROR: unit size overflow — {o.kind} {o.cursor.spelling} "
                  f"({o.file.name}): {total:,} chars > unitmaxsize="
                  f"{self.unit_max_size:,} "
                  f"[context={len(context):,}, payload={len(block):,}]; "
                  f"NOT sent to LLM", file=sys.stderr)
            return None
        self.stat["context_chars"] += len(context)
        self.stat["payload_chars"] += len(block)
        return base.Unit(uid=f"{o.file.name}:{o.cursor.spelling}",
                         files=(o.file,), context=context, payload=block,
                         raw_name=stem)

    def _module_relpath(self) -> str:
        """relativepath, НЕ name: стратегия сплита вправе их развести."""
        for m in db.proj_modules(self.projname):
            if m["name"] == self.module:
                return m["relativepath"]
        sys.exit(f"ERROR: module {self.module!r} absent in projmodules; "
                 f"run ai-proj-refresh")

    def objects(self, files: list[Path]
                ) -> tuple[dict[Path, list[_Obj]], list[Path], list[Path]]:
        """Parse and return (objects_by_file, failed, selected_paths).
        Shared by units() (review) and the doxy generator, so the
        parse pipeline lives in ONE place."""
        paths = self._select(files)
        by_file, failed = self._parse_sources(paths, self._flags())
        by_file = {f: o for f, o in by_file.items() if f in set(paths)}
        return by_file, failed, paths

    # ── orchestrator ────────────────────────────────────────────────
    def units(self, files: list[Path]) -> list[base.Unit]:
        
        by_file, failed, paths = self.objects(files)
        hint = base.suppression_hint(self.ctx.module,
                                     enabled=self.ctx.carry_hint,
                                     lang=self.ctx.lang)
        
        units = [u for objs in by_file.values()
                 for o in objs if self._reviewable(o)
                 if (u := self._unit_for(o, hint)) is not None]
        self._unit_graph = {i: u.raw_name for i, u in enumerate(units, 1)}   

        if failed:
            self.stat["files_failed"] = len(failed)
            print(f"[ast] {self.ctx.module}: {len(failed)}/{len(paths)} "
                  f"file(s) NOT parsed — see ast-error/{self.runid}/",
                  file=sys.stderr)
        self.stat["units_planned"] = len(units)
        self._units = units
        return units
    
    def prompt(self, unit: base.Unit) -> str:
        body = (unit.context + "\n" + unit.payload) if unit.context else unit.payload
        return db.load_prompt("ast", self.ctx.lang,
                          engine="ast",
                          projname=self.projname,
                          module=self.ctx.module,
                          body=body)

    def render(self, unit: base.Unit, response: str) -> str:
        return response

    def getstat(self) -> dict:
        return dict(self.stat)

    def close(self) -> None:
        self.idx = None
        self._src.clear()
