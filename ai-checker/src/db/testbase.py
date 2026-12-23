"""Тестовая БД: песочница, каталог тестов, изоляция. Отдельно от base.py,
чтобы прод-логика не знала о песочнице. Пока в src/db/, переезд в tests/
— отдельным шагом.

ГРАФ ИМПОРТА: base.py импортирует этот модуль НА УРОВНЕ МОДУЛЯ (ему нужен
test_db_path() для DB_PATH под TESTING=1). Поэтому base здесь импортируется
ТОЛЬКО лениво, внутри функций — иначе цикл. Функциям, которым хватает
connect_test(), base не нужен вовсе: это сырое соединение без схемы/сидов.
"""
from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from paths import ProjectPaths

TESTING = os.environ.get("TESTING", "").strip().lower() in (
    "1", "true", "yes", "on")


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


# ── путь и соединение: БЕЗ base ──────────────────────────────────
def test_db_path() -> Path:
    """test.db живёт в MAIN params; сырое чтение — connect() ещё не
    usable: base.DB_PATH вычисляется ИЗ нас, мы его источник."""
    try:
        con = sqlite3.connect(ProjectPaths.global_initdb_path)
        row = con.execute("SELECT value FROM params "
                          "WHERE module='test' AND name='db'").fetchone()
        con.close()
    except sqlite3.Error:
        row = None
    raw = (row[0] if row else "") or "runsdata/test_check.db"
    p = Path(raw)
    return p if p.is_absolute() else ProjectPaths.global_home_path.parent / p


@contextmanager
def connect_test():
    """Сырое соединение с тестовой БД: без проверки схемы и без сидов.
    Схему и каталог создаёт ensure_test_db() через base.connect()."""
    con = sqlite3.connect(test_db_path())
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    try:
        yield con
        con.commit()
    finally:
        con.close()


@contextmanager
def use_test_db():
    """Point ALL db consumers (tracker backends included) at the test DB."""
    from . import base as db
    with db.use_db(test_db_path()):
        yield


# ── бутстрап изоляции ────────────────────────────────────────────
def ensure_test_db() -> Path:
    """Test DB = та же схема + тот же реестр сидов, что и prod (это делает
    base.connect()). Здесь только ИЗОЛЯЦИЯ: test.*/track.* из MAIN, затем
    подмена назначения трекера на песочницу. Каталог сеет реестр."""
    from . import base as db

    path = test_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    # Чтение прибито к MAIN: под TESTING=1 и внутри use_test_db() DB_PATH
    # уже указывает на тестовую БД — иначе carry станет test->test, а
    # guard увидит sandbox == real и откажет.
    with db.use_db(db.main_db_path()):
        carried = [(r["module"], r["name"], r["value"])
                   for r in db.all_params()
                   if r["module"] in ("test", "track")]
        sandbox = str(db.get_param("test", "track_repo", "test-sandbox"))
        real = str(db.get_param("track", "gitea_repo", ""))
        backend = str(db.get_param("track", "backend", "gitea"))

    if not sandbox or sandbox == real:
        raise RuntimeError(
            f"test.track_repo={sandbox!r} must differ from "
            f"track.gitea_repo={real!r}: test tickets must not reach "
            f"the real repo")
    if backend != "gitea":
        raise RuntimeError(
            f"track.backend={backend!r}: sandboxing is implemented for "
            f"gitea only (track.gitea_repo is overridden); no destination "
            f"override for {backend!r} — test tickets would reach the "
            f"real tracker")

    with db.use_db(path), db.connect() as con:
        # только value: default_value/descr/is_del принадлежат сиду
        for mod, name, value in carried:
            cur = con.execute(
                "UPDATE params SET value=?, dt=? WHERE module=? AND name=?",
                (value, _now_iso(), mod, name))
            if cur.rowcount == 0:
                print(f"[ai-checker] warn: test carry skipped {mod}.{name}: "
                      f"absent from the params registry", file=sys.stderr)
        con.execute("UPDATE params SET value=?, dt=? "
                    "WHERE module='track' AND name='gitea_repo'",
                    (sandbox, _now_iso()))
        con.execute("UPDATE trackers SET enabled = (tracker = ?)", (backend,))
    return path


# ── параметры песочницы ──────────────────────────────────────────
def test_param(name: str):
    from . import base as db
    return db.param("test", name)


def test_set_param(mod: str, name: str, value: str) -> None:
    with connect_test() as con:
        con.execute("UPDATE params SET value = ?, dt = ? "
                    "WHERE module = ? AND name = ?",
                    (value, _now_iso(), mod, name))


def test_path(name: str) -> Path:
    """Absolute sandbox path for a test.* path param; relative values
    resolve against the tool root (same anchor as test_db_path)."""
    p = Path(str(test_param(name)))
    return p if p.is_absolute() else ProjectPaths.global_home_path.parent / p


def test_fixture(kind: str) -> str:
    """Fixture filename by role: 'report' | 'classifier'."""
    return str(test_param(f"{kind}_fixture"))


def test_fixture_files() -> list[str]:
    """All fixture filenames — for the 'not in the project tree' guard."""
    return [test_fixture("report"), test_fixture("classifier")]


# ── каталог ──────────────────────────────────────────────────────
def test_cases() -> list[dict]:
    with connect_test() as con:
        return [dict(r) for r in con.execute(
            "SELECT * FROM testcases ORDER BY id")]


def test_replies(category: str) -> list[dict]:
    with connect_test() as con:
        return [dict(r) for r in con.execute(
            "SELECT * FROM testreplies WHERE category = ? ORDER BY seq",
            (category,))]


def test_expectations(case_id: int, replyid: int) -> list[dict]:
    with connect_test() as con:
        return [dict(r) for r in con.execute(
            "SELECT seq, expected_result, descr FROM testexpected "
            "WHERE id = ? AND replyid = ? ORDER BY seq", (case_id, replyid))]


# ── наблюдатели состояния песочницы ──────────────────────────────
def test_issue_status(module: str, chunk_id: int, local_id: int) -> str:
    """Latest status of a sandbox issue; '(none)' if absent."""
    with connect_test() as con:
        row = con.execute(
            "SELECT i.status FROM issue i JOIN report r "
            "ON r.id = i.report_id WHERE r.module = ? "
            "AND i.chunk_id = ? AND i.local_id = ? "
            "ORDER BY r.id DESC LIMIT 1",
            (module, chunk_id, local_id)).fetchone()
    return row["status"] if row else "(none)"


def test_remote_count(module: str) -> int:
    """Live (non-dry) remote tickets of a sandbox module."""
    with connect_test() as con:
        return con.execute(
            "SELECT COUNT(*) FROM issue_remote rm "
            "JOIN issue i ON i.id = rm.issue_id "
            "JOIN report r ON r.id = i.report_id "
            "WHERE r.module = ? AND rm.dry = 0 AND rm.remote_id != ''",
            (module,)).fetchone()[0]


def test_remote_status(module: str, chunk_id: int, local_id: int) -> str:
    with connect_test() as con:
        row = con.execute(
            "SELECT rm.remote_status FROM issue_remote rm "
            "JOIN issue i ON i.id = rm.issue_id "
            "JOIN report r ON r.id = i.report_id "
            "WHERE r.module = ? AND i.chunk_id = ? AND i.local_id = ? "
            "AND rm.dry = 0 ORDER BY rm.rowid DESC LIMIT 1",
            (module, chunk_id, local_id)).fetchone()
    return row["remote_status"] if row else "(none)"


def test_project_statuses(module: str) -> set[str]:
    with connect_test() as con:
        return {r["status"] for r in con.execute(
            "SELECT i.status FROM issue i JOIN report r "
            "ON r.id = i.report_id WHERE r.module = ?", (module,))}


def test_issue_lines(module: str) -> list[str]:
    """Compact per-issue state for failure diagnostics."""
    with connect_test() as con:
        rows = con.execute(
            "SELECT i.chunk_id, i.local_id, i.status, i.reason "
            "FROM issue i JOIN report r ON r.id = i.report_id "
            "WHERE r.module = ? ORDER BY i.chunk_id, i.local_id",
            (module,)).fetchall()
    return [f"issue {r['chunk_id']}/{r['local_id']} {r['status']}: "
            f"{(r['reason'] or '')[:200]}" for r in rows]


# ── обслуживание ─────────────────────────────────────────────────
def test_clear_project(module: str) -> None:
    """Drop report rows (issues/links cascade) of a sandbox module."""
    with connect_test() as con:
        con.execute("DELETE FROM report WHERE module = ?", (module,))


def test_sync_tracker_enabled() -> None:
    """Single-enabled invariant after the backend override."""
    with connect_test() as con:
        backend = con.execute(
            "SELECT value FROM params WHERE module='track' "
            "AND name='backend'").fetchone()[0]
        con.execute("UPDATE trackers SET enabled = (tracker = ?)", (backend,))
        