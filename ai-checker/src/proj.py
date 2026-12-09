"""Project file inventory: scan, classify, persist.
One-time scan populates projfiles; all other modules read from DB.
Exclusions (directories, file patterns) live ONLY here.
"""
from __future__ import annotations

import sys
from pathlib import Path

import db
from common import AI_ROOT

# File type classification: extension -> type
FILE_TYPE_MAP: dict[str, str] = {
    ".c": "source",
    ".cpp": "source",
    ".cc": "source",
    ".cxx": "source",
    ".h": "include",
    ".hpp": "include",
    ".hxx": "include",
    ".inl": "include",
}


def _classify_file(path: Path, project_root: Path,
                   excl_dirs: set[str], excl_files: set[str]) -> str | None:
    rel = path.relative_to(project_root)
    if any(part in excl_dirs or part.startswith(".")
           for part in rel.parts):
        return None
    if len(rel.parts) == 1 and rel.name in excl_files:
        return None
    ext = path.suffix.lower()
    if ext not in FILE_TYPE_MAP:
        return None
    
    return FILE_TYPE_MAP[ext]


def scan_project(project_path: Path) -> list[tuple[str, str]]:
    if not project_path.is_dir():
        return []
    excl_dirs, excl_files = db.proj_excludes()
    files: list[tuple[str, str]] = []
    for path in sorted(project_path.rglob("*")):
        if not path.is_file():
            continue
        ftype = _classify_file(path, project_root=project_path,
                               excl_dirs=excl_dirs, excl_files=excl_files)
        if ftype is None:
            continue
        files.append((str(path.relative_to(project_path)), ftype))
    return files


def _seed_file_types(con) -> None:
    """Ensure all known file types exist."""
    now = db._now_iso()
    for ext, ftype in FILE_TYPE_MAP.items():
        descr = {
            "source": "C/C++ implementation files",
            "include": "Header files (declarations, macros, inline)",
            "test": "Test files (unit tests, integration tests)",
        }.get(ftype, "")
        con.execute(
            "INSERT OR IGNORE INTO projfiletypes (type, extension, descr, dt) "
            "VALUES (?, ?, ?, ?)",
            (ftype, ext, descr, now))


def attach_project(project_name: str, project_path: Path) -> None:
    """Create project DB, scan files, write lock file."""
    db_path = db._CONFIG / f"check-{project_name}.db"
    
    # Create DB with schema
    old_path = db.DB_PATH
    db.DB_PATH = db_path
    try:
        with db.connect() as con:
            con.executescript(db._schema_sql())
            db._seed_all(con)
            _seed_file_types(con)
            # Store project path
            now = db._now_iso()
            con.execute(
                "INSERT OR REPLACE INTO projpaths (path, dt) VALUES (?, ?)",
                (str(project_path.resolve()), now))
    finally:
        db.DB_PATH = old_path
    
    # Write lock file
    lock_file = AI_ROOT / f"lock.{project_name}"
    lock_file.write_text(f"{project_path.resolve()}\n", encoding="utf-8")
    
    # Scan and populate projfiles
    refresh_project_files(project_name)
    
    print(f"[ai-proj] attached project '{project_name}' at {project_path}")
    print(f"[ai-proj] DB: {db_path}")
    print(f"[ai-proj] lock: {lock_file}")


def refresh_project_files(project_name: str | None = None) -> None:
    """Re-scan project paths, update projfiles table.
    Marks missing files as deleted (del=1), new files as active (del=0)."""
    proj = project_name or db.get_current_project()
    if not proj:
        print("[ai-proj] no project attached (no lock file)", file=sys.stderr)
        return
    
    paths = db.get_project_paths()
    if not paths:
        print(f"[ai-proj] no paths configured for project {proj}", file=sys.stderr)
        return
    
    # Scan all paths
    all_files: dict[str, str] = {}  # rel_path -> type
    for path_str in paths:
        path = Path(path_str)
        scanned = scan_project(path)
        for rel, ftype in scanned:
            all_files[rel] = ftype
    
    # Update DB
    now = db._now_iso()
    with db.connect() as con:
        # Get current files
        current = {r["name"]: r["del"] for r in con.execute(
            "SELECT name, del FROM projfiles")}
        
        added = 0
        updated = 0
        deleted = 0
        
        # Insert/update new files
        for name, ftype in all_files.items():
            if name not in current:
                con.execute(
                    "INSERT INTO projfiles (name, type, descr, del, dt) "
                    "VALUES (?, ?, '', 0, ?)",
                    (name, ftype, now))
                added += 1
            elif current[name] == 1:
                # Was deleted, now exists again
                con.execute(
                    "UPDATE projfiles SET type=?, del=0, dt=? WHERE name=?",
                    (ftype, now, name))
                updated += 1
        
        # Mark missing files as deleted
        for name in current.items():
            if name not in all_files and current[name] == 0:
                con.execute(
                    "UPDATE projfiles SET del=1, dt=? WHERE name=?",
                    (now, name))
                deleted += 1
    
    print(f"[ai-proj] refreshed {proj}: "
          f"{added} added, {updated} restored, {deleted} deleted, "
          f"{len(all_files)} total active files")


def detach_project() -> None:
    """Remove lock file (does not delete DB)."""
    lock_files = list(AI_ROOT.glob("lock.*"))
    if not lock_files:
        print("[ai-proj] no lock file to remove", file=sys.stderr)
        return
    for lf in lock_files:
        lf.unlink()
        print(f"[ai-proj] removed {lf.name}")
