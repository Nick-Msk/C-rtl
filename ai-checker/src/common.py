"""Shared helpers for check.py and fix.py.

Constants, regexes, the finding parser, and the flock-based lock.
Nothing here talks to LM Studio, runs git, or knows about LLMs.
"""
from __future__ import annotations

import os
import re
import sys
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from paths import ProjectPaths

# ── Paths ────────────────────────────────────────────────────────────
AI_ROOT   = ProjectPaths.global_home_path      # алиас, не второй владелец
RUNS_ROOT = ProjectPaths.global_runs_path
OUT_ROOT  = ProjectPaths.global_reports_path
LOCK_PATH = ProjectPaths.global_lock_path

_TESTING = os.environ.get("TESTING", "").strip().lower() in ("1", "true", "yes", "on")
if _TESTING:
    _r = os.environ.get("AI_CHECKER_ROOT", "").strip()
    if not _r:
        sys.exit("ERROR: TESTING=1 without AI_CHECKER_ROOT")
    ROOT = Path(_r).resolve()
    OUT_ROOT = Path(os.environ.get("AI_CHECKER_OUT") or ROOT / "reports")
else:
    _pp = ProjectPaths.current_or_none()
    ROOT = (_pp.targetrepo_path if (_pp and _pp.targetrepo_path) else Path.cwd())
    OUT_ROOT = (_pp.global_reports_path if _pp
                else ProjectPaths.global_home_path / "reports")
LOCK_PATH = ProjectPaths.global_lock_path      # реестр, ClassVar — ок

FIX_DIR = OUT_ROOT / "fixes"

LOCK_DIR = ProjectPaths.global_lock_dir

def attachments() -> list[Path]:
    return sorted(p for p in LOCK_DIR.glob(
        f"{ProjectPaths.global_lock_prefix}*") if p.is_file())

def lock_project(p: Path) -> str:
    return ProjectPaths.name_from_lock(p)

def current_lock() -> Path | None:
    cur = [p for p in attachments()
           if p.name.startswith(ProjectPaths.global_lock_current_prefix)]
    if len(cur) > 1:
        sys.exit("ERROR: several current locks: " + ", ".join(p.name for p in cur))
    return cur[0] if cur else None


# ── Finding parsing ──────────────────────────────────────────────────
PART_HDR_RE = re.compile(r"Part[ \t]+(\d+)/\d+")
TABLE_LOCAL_BASE = 1000
MAX_DIFF_LINES = 20

# ── Extensions ───────────────────────────────────────────────────────
SRC_EXTS = {".h", ".hpp", ".c", ".cc", ".cpp", ".cxx"}
HEADER_EXTS = {".h", ".hpp"}
CPP_EXTS = {".hpp", ".cc", ".cpp", ".cxx"}

# ── Discovery / edit policy ──────────────────────────────────────────

# ── Limits (defaults; live values come from db.params) ─────────────
MAX_CHARS = 80_000          # chunk budget for check.py - check.max_chars
MAX_SOURCE_CHARS = 100_000  # source budget for fix.py prompt - fix.max_source_chars
DEFAULT_LIMIT = 50          # findings per project in fix.py - fix.default_limit

# ── Finding-format regexes (shared by renumber and parse) ───────────
PART_RE = re.compile(r"^##[ \t]+Part[ \t]+(\d+)/\d+", re.MULTILINE)
HEAD_ANY_RE = re.compile(r"^(#{1,6})[ \t]+(.*)$", re.MULTILINE)
FIND_HEAD_RE = re.compile(r"^#{1,6}[ \t]+\d+(?:[./]\d+)*[.)][ \t]+")
HEADER_NUM_RE = re.compile(r"^(#{2,6})[ \t]+(\d+)(?:[./]\d+)*[.)][ \t]",
                           re.MULTILINE)

_LOOP_COUNTER_RE = re.compile(r"\(закрытие\s+\d+\)\.?$", re.IGNORECASE)

ITEM_SEP = re.compile(
    r"^(?:#{2,4}[ \t]+)?"
    r"(?:\*\*|__)?"
    r"(?:\d+(?:[./]\d+)*[.)]|[-*])"   # 1.  1.1.  1/10.  1/10.1.  -  *
    r"(?:\*\*|__)?"
    r"[ \t]+",
    re.MULTILINE,
)

# Markdown table (used in 'Мелочи' sections):
#   | 16 | log_preambule | lv + 1 ... |
TABLE_ROW_RE = re.compile(r"^[ \t]*\|(.+)\|[ \t]*$", re.MULTILINE)
TABLE_SEP_CELL_RE = re.compile(r"^:?-+:?$")

# A finding whose whole verdict is "the code is fine" is not a finding.
# Anchored at the END of the text and preceded by a sentence/cell
# boundary, so "Всё ок, но ..." or "проверить, что всё ок" survive.
_NO_OP_RE = re.compile(
    r"(?:^|[.!?;:]\s+|\n)\s*"
    r"(?:вс[ёе]\s+(?:ок|ok|в\s+порядке|корректно|хорошо)"
    r"|замечаний\s+нет|нет\s+замечаний|замечани[ея]\s+нет"
    r"|замечани[ея]\s+(?:снят[оы]|не\s+актуальн[оы])"
    r"|(?:тест|код|функци[яя])\s+(?:написан[аы]?\s+)?корректно"
    r"|проблем\s+не\s+(?:найдено|обнаружено)|проблем[ыа]\s+нет"
    r"|отклоня[юу]\s+как\s+несуществующ"
    r"|no\s+issues?(?:\s+found)?|looks\s+good|lgtm"
    r"|withdrawn|retracted)"
    r"\s*[.!]?\s*$",
    re.IGNORECASE,
)


def is_no_op(text: str) -> bool:
    """The verdict is 'the code is fine': such a 'finding' carries no
    defect. Single predicate for the parser and for any cleanup tooling."""

    return bool(_NO_OP_RE.search(text))


def collapse_loop_duplicates(findings: list[dict]) -> list[dict]:
    """Drop model degeneration artifacts: a repetition loop re-emits the
    same finding with a self-incrementing counter ('… (закрытие 90)',
    '… (закрытие 91)', …). Compare (section, normalized first line) with
    the counter stripped; keep the first occurrence only. Ids of dropped
    rows stay reserved — gaps are fine, ids are DB keys, not a sequence."""
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    dropped = 0
    for f in findings:
        first = re.sub(r"\s+", " ", f["text"].splitlines()[0].lower()).strip()
        key = (f["section"], _LOOP_COUNTER_RE.sub("", first).strip())
        if key in seen:
            dropped += 1
            continue
        seen.add(key)
        out.append(f)
    if dropped:
        print(f"[ai-checker] parse: collapsed {dropped} duplicate-title "
              f"finding(s) (model repetition loop?)", file=sys.stderr)
    return out

FILE_REF_RE = re.compile(
    r"\b([\w./-]+\.(?:c|h|hpp|cc|cpp|cxx))(?::\d+)?")

ARTIFACT_NAMES = {"_types.h", "_machine.json"}


def _artifact_only(text: str) -> bool:
    """True if every file reference in the finding is a tool-generated
    cache: the model reviewed our own scratch file, not project code."""
    refs = FILE_REF_RE.findall(text)
    return bool(refs) and all(Path(r).name in ARTIFACT_NAMES for r in refs)


_FILE_PREFIX_RE = re.compile(
    r"^(?:Файл|File|file):\s*`?([^`\n]+)`?\s*\n+",
    re.IGNORECASE)

def _strip_file_prefix(text: str) -> str:
    """If the finding opens with 'Файл: `path`', promote the next
    non-empty line into the text head so title isn't just the path.
    Keeps the file line inside the body for fix.py to resolve paths."""
    m = _FILE_PREFIX_RE.match(text)
    if not m:
        return text
    rest = text[m.end():]
    # Take the first non-blank, non-code-fence line as title
    lines = rest.split("\n")
    title_idx = next((i for i, ln in enumerate(lines)
                      if ln.strip() and not ln.strip().startswith("```")),
                     0)
    if title_idx == 0:
        return text
    title = lines[title_idx].strip()
    head = "\n".join(lines[:title_idx])
    tail = "\n".join(lines[title_idx + 1:])
    # Reassemble: path line + title + rest, but title comes first in
    # text so splitlines()[0] returns it, not the path.
    return f"{title}\n\n{head}\n{tail}".strip() if tail else f"{title}\n\n{head}".strip()


@lru_cache(maxsize=1)
def allowed_top_dirs() -> frozenset[str]:
    """Top-level dirs the fixer may touch = discovered projects.

    Derived, not hardcoded: a project created by 'make cloneproj NAME=x'
    is fixable immediately. skeleton/build/bkp stay out via table projexclude.
    Cached per process — runs are short-lived.
    """

    return frozenset(p.name for p in discover_projects())


def _context() -> ProjectPaths:
    """pp ЭТОГО процесса. Нет лока -> песочница: объект из транспорта.
    Единственное место, где про это знают."""
    pp = ProjectPaths.current_or_none()
    if pp is not None:
        return pp
    r = os.environ.get("AI_CHECKER_ROOT", "").strip()
    if not r:
        raise RuntimeError("no current project; "
                           "make ai-global-attach PROJPATH=<dir> PROJNAME=<name>")
    return ProjectPaths(name="sandbox", targetrepo_path=Path(r).resolve())

# TODO: remove that to bootstrap, common must NOT know
def _alive_modules(pp: ProjectPaths) -> list[dict]:
    """Живые модули: один запрос, один отказ. Песочница — из каталогов."""
    if ProjectPaths.current_or_none() is None:
        root = pp.repo_path
        return [{"name": p.name, "relativepath": p.name}
                for p in sorted(root.iterdir())
                if p.is_dir() and (p / "src").is_dir()]
    import db
    mods = [m for m in db.proj_modules() if not m["excl"]]
    if not mods:
        raise RuntimeError(f"{pp.name} has no modules; make ai-proj-refresh")
    return mods


def discover_projects() -> list[Path]:
    """Геометрия: корни модулей на диске."""
    pp = _context()
    return [pp.module_root_rel(m["relativepath"]) for m in _alive_modules(pp)]


def discover_modules() -> list[str]:
    """Имена: ключи в projmodules ('.', 'log')."""
    return [m["name"] for m in _alive_modules(_context())]


def rel_display(p: Path) -> str:
    """Human-readable path relative to the workspace (AI_ROOT.parent),
    which holds BOTH the tool and the reviewed repo. Tool artifacts
    (reports, fix logs) live OUTSIDE ROOT, so relative_to(ROOT) raises."""

    p = Path(p).resolve()
    anchor = AI_ROOT.parent
    try:
        return str(p.relative_to(anchor))
    except ValueError:
        return str(p)

def rotate_reports(project_dir: Path) -> list[Path]:
    """Move all *.md except the newest into <project_dir>/hist/.

    Returns the list of moved paths (for logging). Only `*.md` is
    touched; `_types.h` and other files stay put. `_files/` handled
    by the same function if called with that directory.
    """

    reports = sorted(project_dir.glob("*.md"),
                     key=lambda p: p.stat().st_mtime)
    if len(reports) <= 1:
        return []
    hist = project_dir / "hist"
    hist.mkdir(exist_ok=True)
    moved: list[Path] = []
    for p in reports[:-1]:
        target = hist / p.name
        # If we already have a file with this name in hist (rare
        # but possible after clock skew), add a numeric suffix.
        if target.exists():
            stem, suffix = p.stem, p.suffix
            i = 1
            while (hist / f"{stem}.{i}{suffix}").exists():
                i += 1
            target = hist / f"{stem}.{i}{suffix}"
        p.rename(target)
        moved.append(target)
    return moved


# ── Lock (flock-based; kernel releases on exit incl. SIGKILL) ───────
def acquire_lock():
    """Exclusive non-blocking flock(2). Returns open fd or None."""
    try:
        import fcntl
    except ImportError:
        print("[ai-checker] warn: no fcntl module, "
              "concurrent-run protection disabled", file=sys.stderr)
        return None
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = LOCK_PATH.open("w")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        try:
            other = LOCK_PATH.read_text().strip() or "?"
        except OSError:
            other = "?"
        fd.close()
        sys.exit(
            f"ERROR: another ai-checker/ai-fixer is already running "
            f"(pid {other}).\n"
            f"       Lock: {LOCK_PATH}\n"
            f"       Wait for it to finish, or if truly stuck: kill {other}"
        )
    fd.seek(0)
    fd.truncate()
    fd.write(f"{os.getpid()}\n")
    fd.flush()
    return fd


def release_lock(fd) -> None:
    if fd is None:
        return
    try:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)
    except (ImportError, OSError):
        pass
    finally:
        fd.close()


def lang_of(f: Path) -> str:
    return "c" if f.suffix.lower() in (".c", ".h") else "cpp"


def _parse_table_rows(body: str) -> list[tuple[str, str]]:
    """Return (id, text) for each data row of the markdown table.

    `id` is the first cell if it looks numeric, else 1-based row index.
    `text` renders all cells as '<header>: <cell>' joined by '; '.
    """
    out: list[tuple[str, str]] = []
    header: list[str] | None = None
    row_no = 0
    for line in body.split("\n"):
        m = TABLE_ROW_RE.match(line)
        if not m:
            header = None
            row_no = 0
            continue
        cells = [c.strip() for c in m.group(1).split("|")]
        if not cells:
            continue
        if all(not c or TABLE_SEP_CELL_RE.match(c) for c in cells):
            continue
        if header is None:
            header = cells
            continue
        row_no += 1
        parts: list[str] = []
        for i, c in enumerate(cells):
            if not c:
                continue
            label = header[i] if i < len(header) else f"col{i + 1}"
            parts.append(f"{label}: {c}")
        if not parts:
            continue
        text = "; ".join(parts)
        
        # Always use the 1-based row position, ignore the model's '#'
        # column (it often continues numbering from earlier sections).
        fid = str(row_no)
        out.append((fid, text))
    return out


def parse_findings(report_text: str) -> list[dict]:
    """Split report into findings with guaranteed-unique ids.
    Heading DEPTH is irrelevant: a heading whose text is a known
    section name opens a section, 'Part i/n' switches chunk, a
    numbered heading opens a finding; anything else terminates the
    current finding. Tolerates an extra wrapper ('## Ревью') and
    sections demoted to H3/H4."""
    
    try:
        import db
        targets = db.all_prompt_levels()
    except Exception:  # noqa: BLE001
        targets = {"Критично", "Важно", "Мелочи",
                   "Critical", "Important", "Minor"}
    findings: list[dict] = []
    counters: dict[tuple[int, str], int] = {}

    blocks: list[tuple[str, int, str]] = []
    cur_name: str | None = None
    cur_chunk = 1
    buf: list[str] = []

    def flush() -> None:
        nonlocal buf
        if cur_name is not None:
            blocks.append((cur_name, cur_chunk, "\n".join(buf)))
        buf = []

    for line in report_text.split("\n"):
        hm = HEAD_ANY_RE.match(line)
        if hm:
            text = hm.group(2).strip().rstrip(":").strip()
            pm = PART_HDR_RE.match(text)
            if pm:
                flush(); cur_name = None; cur_chunk = int(pm.group(1))
                continue
            if text in targets:
                flush(); cur_name = text
                continue
        if cur_name is not None:
            buf.append(line)
    flush()

    for name, chunk, body in blocks:
        def next_id(kind: str, _chunk: int = chunk) -> str:
            k = (_chunk, kind)
            counters[k] = counters.get(k, 0) + 1
            n = counters[k]
            if kind in ("table", "list"):
                return f"{_chunk}/{TABLE_LOCAL_BASE + n}"
            return f"{_chunk}/{n}"

        def add(kind: str, 
                text: str,
                _name: str = name, 
                _chunk: int = chunk) -> None:
            if len(text) < 20:
                return
            fid = next_id(kind)
            if _artifact_only(text):
                return
            if is_no_op(text):
                return
            # Model sometimes skips the ### heading and starts with
            # "Файл: `path`". Pull the real title from the next line.
            text = _strip_file_prefix(text)
            findings.append({"section": _name, "id": fid, "text": text,
                            "chunk": _chunk, "kind": kind})

        heads = [(m.start(), m.end(), bool(FIND_HEAD_RE.match(m.group(0))))
                 for m in HEAD_ANY_RE.finditer(body)]
        fheads = [(s, e) for s, e, isf in heads if isf]
        if fheads:
            for s, e in fheads:
                nxt = next((hs for hs, _he, _hf in heads if hs > s), len(body))
                nl = body.find("\n", s)
                if nl == -1 or nl > nxt:
                    nl = nxt
                # headline = heading line minus the '### N. ' prefix
                headline = FIND_HEAD_RE.sub("", body[s:nl], count=1).strip()
                rest = body[nl:nxt].strip()
                text = f"{headline}\n\n{rest}".strip() if rest else headline
                add("header", _strip_file_prefix(text))
            continue
        table = _parse_table_rows(body)
        if table:
            for _fid, text in table:
                add("table", text)
            continue
        for item in ITEM_SEP.split(body)[1:]:
            add("list", item.strip())
        
    return collapse_loop_duplicates(findings)


def iter_findings(report_path: Path,
                  limit: int) -> list[dict]:
    text = report_path.read_text(encoding="utf-8")
    findings = parse_findings(text)
    if limit and len(findings) > limit:
        print(f"warning: {len(findings)} findings, capped to {limit} "
              f"(use --limit 0 for all)", file=sys.stderr)
        findings = findings[:limit]
    return findings


# ── Renumbering (used by check.py; coupled to parse_findings format) ─
def renumber_findings(body: str) -> str:
    """Prefix each finding number with '<chunk>/' as a separator.

    Chunk 1, id 10 -> '### 1/10.'   chunk 2, id 3 -> '### 2/3.'
    Id is per-chunk (restarts at 1 in each chunk), so a single-chunk
    report gets '1/1.', '1/2.', ..., '1/14.' and a two-chunk one
    gets '1/1.'..'1/9.', then '2/1.'..'2/7.'.
    Prefix each finding number with '<chunk>/'; preserve the heading
    depth the model used (H3 or H4), so the .md and the parser agree."""
    if not body:
        return body
    lines = body.split("\n")
    chunk = 1
    gid = 0
    for i, line in enumerate(lines):
        m = PART_RE.match(line)
        if m:
            chunk = int(m.group(1)); gid = 0
            continue
        m = HEADER_NUM_RE.match(line)
        if not m:
            continue
        gid += 1
        # lines[i] = HEADER_NUM_RE.sub(
        #     lambda mm: f"{mm.group(1)} {chunk}/{gid}. ", line, count=1)
        lines[i] = f"{m.group(1)} {chunk}/{gid}. {line[m.end():]}"
    return "\n".join(lines)

# ── Path resolution for findings ─────────────────────────────────────
def resolve_path(token: str, module: str) -> Path | None:
    """Разрешить ссылку из находки через инвентарь. Принадлежность
    файла — данные (projfiles), не геометрия каталогов."""

    import db
    pp = ProjectPaths.current()
    if Path(token).suffix.lower() not in db.file_exts("source", "include"):
        return None
    rows = db.get_project_files()                 # живой инвентарь всего репо
    base = Path(token).name
    exact = [r for r in rows if r["name"] == token]
    hits = exact or [r for r in rows if Path(r["name"]).name == base]
    same = [r for r in hits if r["module"] == module]
    pick = same or hits                            # контекст из других модулей
    if len(pick) != 1:                             # нет или неоднозначно
        return None                                # не угадываем
    p = (pp.repo_path / pick[0]["name"]).resolve()
    try:
        p.relative_to(pp.repo_path)
    except ValueError:
        return None
    return p if p.is_file() else None


def module_relpaths() -> dict[str, str]:
    """name -> relativepath: единственный мост имя→путь, через paths."""
    import db
    return {m["name"]: m["relativepath"] for m in db.proj_modules()}


def module_root(module: str) -> Path:
    """Корень модуля по ИМЕНИ из projmodules. Относительный путь —
    данные (projmodules.relativepath), не имя."""
    rel = module_relpaths().get(module)
    if rel is None:
        raise RuntimeError(f"unknown module {module!r}; make ai-proj-refresh")
    return ProjectPaths.current().module_root_rel(rel)


def handle_error(exc: Exception, context: str, *, fatal: bool = False) -> None:
    """Централизованная обработка ошибок. fatal=True — всегда бросать
    (критичные операции типа commit). Иначе — по параметру raise_on_warning."""

    import db
    if fatal or db.get_param("fix", "raise_on_warning", True):
        raise RuntimeError(f"{context}: {exc}") from exc
    print(f"  warn: {context}: {exc}", file=sys.stderr)


def gather_files(module: str, 
                 *, 
                 file_type: str | None = None) -> list[Path]:
    """Files of ONE module. Membership is DATA (projfiles.module), not
    path geometry: a split strategy or a manual pin may put a file in a
    module outside its directory. Inventory names are repo-relative, so
    the only anchor is targetrepo_path — no projpaths lookup, no guessing."""
    
    import db
    pp = ProjectPaths.current()
    rows = db.get_project_files(file_type=file_type, module=module)
    if rows:
        return sorted(p for r in rows
                      if (p := (pp.targetrepo_path / r["name"]).resolve()).is_file())
    if not _TESTING:
        return []            # инвентарь есть, модуль пуст — это ответ, а не повод сканировать
    # TESTING: инвентаря нет вовсе
    exts = {e for e, t in db.file_type_by_ext().items()
            if file_type is None or t == file_type}
    root = module_root(module)
    return sorted(f for f in root.rglob("*")
                  if f.is_file() and f.suffix.lower() in exts)


def excluded_tag(dirs: list[str]) -> str:
    """Report-name suffix for a scoped review: '_excluded_test+build'."""
    return "_excluded_" + "+".join(sorted(dirs)) if dirs else ""


def parse_excluded_tag(stem: str) -> list[str]:
    if "_excluded_" in stem:
        return stem.split("_excluded_", 1)[1].split("+")
    if stem.endswith("_notest"):        # pre-migration reports
        return ["test"]
    return []


def gather_context_files(finding: dict, module: str) -> list[Path]:
    """Files mentioned in finding, or whole module as fallback."""

    hits: list[Path] = []
    seen: set[Path] = set()
    for token in FILE_REF_RE.findall(finding["text"]):
        p = resolve_path(token, module)
        if p and p not in seen:
            seen.add(p)
            hits.append(p)
    if hits:
        return hits
    gf = gather_files(module)
    import db
    hdr = db.file_exts("include")
    return ([f for f in gf if f.suffix.lower() not in hdr]
            + [f for f in gf if f.suffix.lower() in hdr])

# ── Type-digest location (used by both sides) ───────────────────────
def types_digest_path(module: str) -> Path:
    return ProjectPaths.current().engine_path(module, "chunk") / "_types.h"


def parse_fixlist(raw: str, ticket_resolver=None):
    """Matcher over (runid, chunk, local). Shared by fix.py and decide.py.

      93/1/2        exact full key — the form ai-status prints
      93/1/2-5      locals 2..5 of run 93, chunk 1
      93/1/1-*      locals 1..∞
      93/1/*        every local of run 93 chunk 1
      1/2           chunk/local, ANY run (fix.py works inside one report)
      1/*           every local of chunk 1, any run
      *             everything
      ^30 / #30     tracker ticket id (resolved via ticket_resolver)
      ^gitea:30     same, backend pinned
    """
    if not raw or not raw.strip():
        return None
    exact: set[tuple[int, int, int]] = set()
    pairs: set[tuple[int, int]] = set()          # (chunk, local), any run
    ranges: list[tuple[int | None, int, int, int]] = []
    wild: set[tuple[int | None, int]] = set()    # (run|None, chunk)
    run_only: set[int] = set()
    match_all = False

    for tok in (t for t in re.split(r"[,\s]+", raw.strip()) if t):
        if tok == "*":
            match_all = True
            continue
        if tok[0] in "^#":
            if ticket_resolver is None:
                continue
            keys = ticket_resolver(tok[1:])
            if not keys:
                print(f"[ai-checker] warn: FIXLIST {tok}: no live tracker "
                      f"link (never pushed, or dry-run only)",
                      file=sys.stderr)
            exact.update(keys)
            continue
        parts = tok.split("/")
        if len(parts) == 3:
            if parts[1] == "*" and parts[2] == "*":
                try:
                    run_only.add(int(parts[0]))
                except ValueError:
                    continue
                continue
            run, c, l = int(parts[0]), parts[1], parts[2]
        elif len(parts) == 2:
            run, c, l = None, parts[0], parts[1]
        else:
            continue
        try:
            chunk = int(c)
        except ValueError:
            continue
        if l == "*":
            wild.add((run, chunk))
            continue
        m = re.match(r"^(\d+)(?:-(\d+|\*))?$", l)
        if not m:
            continue
        lo = int(m.group(1))
        if m.group(2) is None:
            if run is None:
                pairs.add((chunk, lo))
            else:
                exact.add((run, chunk, lo))
        else:
            hi = 10**9 if m.group(2) == "*" else int(m.group(2))
            ranges.append((run, chunk, lo, hi))

    def matcher(key: tuple[int, int, int]) -> bool:
        run, chunk, local = key
        if match_all or key in exact or (chunk, local) in pairs:
            return True
        if run in run_only:
            return True
        if (run, chunk) in wild or (None, chunk) in wild:
            return True
        return any(r in (None, run) and c == chunk and lo <= local <= hi
                   for r, c, lo, hi in ranges)
    return matcher


def wc_files(files: list[Path]) -> tuple[int, int]:
    """(chars, lines) over the given files, each read once.
    The single place volume is measured for the 'incoming' stats
    column. Chars, not bytes — consistent with measure()."""

    chars = lines = 0
    for p in files:
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        chars += len(text)
        lines += len(text.splitlines())
    return chars, lines


def brief_list(names: list[str], limit: int = 10) -> str:
    """'a, b, c' / 'a, b, … and N more' — bounded, never a wall of text."""
    if len(names) <= limit:
        return ", ".join(names)
    return ", ".join(names[:limit]) + f", … and {len(names) - limit} more"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _canon(value) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)
