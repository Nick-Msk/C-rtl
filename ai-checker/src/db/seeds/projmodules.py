import sqlite3

from db.seeds.params import _now
from paths import ProjectPaths

from .check_categories import projcategories_con


def default_seed(con: sqlite3.Connection) -> None:
    """Модуль '.' для каждого прикреплённого проекта + слепок категорий."""
    from datetime import datetime
    now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    for projname in [r["name"] for r in con.execute("SELECT name FROM projpaths")]:
        con.execute(
            "INSERT OR IGNORE INTO projmodules "
            "(projname, name, relativepath, descr, del, excl, dt) "
            "VALUES (?, ?, ?, 'all proj defaulted', 0, 0, ?)",
            (projname, ProjectPaths.MODULE_ROOT, ProjectPaths.MODULE_ROOT, now))
        projcategories_con(con, projname, ProjectPaths.MODULE_ROOT)

def insert_module(con, projname: str, name: str, rel: str,
                  descr: str = "") -> None:
    """Единственный INSERT в projmodules. Зовут и сид, и scan-sync."""
    con.execute(
        "INSERT INTO projmodules "
        "(projname, name, relativepath, descr, del, excl, dt) "
        "VALUES (?, ?, ?, ?, 0, 0, ?)",
        (projname, name, rel, descr, _now()))
    