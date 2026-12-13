"""File I/O and C-source parsing utilities.
Pure filesystem operations: extract type declarations from headers,
build type digests, read/write files. No DB, no LLM, no git.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

# ─── C-source parsing ────────────────────────────────────────────────

_FORWARD_DECL_RE = re.compile(r"^\s*(?:struct|union|enum)\s+\w+\s*;\s*$")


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
    """Remove C-style comments (/* */ and //)."""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    return re.sub(r"//[^\n]*", "", text)


def _strip_extern_c(text: str) -> str:
    """Remove `extern "C" {` wrappers so the splitter sees flat content."""
    return re.sub(r'\bextern\s+"C"\s*{', "", text)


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


def _is_type_decl(decl: str) -> bool:
    """Check if declaration is a type (struct/union/enum/typedef)."""
    s = decl.strip()
    if not s:
        return False
    if s.startswith("typedef"):
        return True
    if not s.startswith(("struct", "union", "enum")):
        return False
    #  `struct X v = { ... };`  is a variable declaration, not a type.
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


def build_types_digest(headers: list[Path], root: Path) -> str:
    """Combine type declarations from all headers, with provenance.
    
    Args:
        headers: List of header file paths
        root: Project root for relative path display
    
    Returns:
        Combined digest with `/* === from path === */` markers
    """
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


# ─── File I/O helpers ────────────────────────────────────────────────

def read_file_text(path: Path, *, fallback_encoding: str = "utf-8") -> str:
    """Read file with UTF-8, fallback to replace mode on decode error."""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return path.read_text(encoding=fallback_encoding, errors="replace")


def write_file_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    """Write text to file, creating parent directories if needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding=encoding)


def file_exists_and_readable(path: Path) -> bool:
    """Check if file exists and can be read."""
    try:
        return path.is_file() and path.stat().st_size >= 0
    except OSError:
        return False

# ─── Directory housekeeping ──────────────────────────────────────────

def prepare_dir(path: Path) -> Path:
    """mkdir -p; returns the path for chaining."""
    path.mkdir(parents=True, exist_ok=True)
    return path


def clear_files(directory: Path, pattern: str) -> int:
    """Unlink every file matching `pattern` in `directory`.
    Best-effort: a busy/readonly file is skipped, not raised —
    housekeeping must never kill a run. Returns removed count."""
    if not directory.is_dir():
        return 0
    n = 0
    for p in directory.glob(pattern):
        try:
            p.unlink()
            n += 1
        except OSError:
            pass
    return n


# ─── Raw chunk dumps (check.rawlog) ──────────────────────────────────

def rawlog_prepare(sub: Path, prefix: str) -> Path:
    """reports/<proj>/rawdata: create it and drop <prefix>_*.raw left by
    previous runs of the SAME engine. Other engines' dumps stay, so a
    chunk prompt and an AST prompt can be diffed side by side."""
    d = prepare_dir(sub / "rawdata")
    removed = clear_files(d, f"{prefix}_*.raw")
    if removed:
        print(f"[ai-checker] rawlog: cleared {removed} old {prefix} "
              f"dump(s) in {d}", file=sys.stderr)
    return d


def rawlog_write(raw_dir: Path, prefix: str, i: int, text: str) -> None:
    """Dump one raw user prompt as <prefix>_<i>.raw. Loud on failure:
    a missing dump is a diagnostic loss, not a run failure."""
    try:
        (raw_dir / f"{prefix}_{i}.raw").write_text(text, encoding="utf-8")
    except OSError as exc:
        print(f"[ai-checker] warn: cannot write raw {prefix} dump {i}: {exc}",
              file=sys.stderr)
