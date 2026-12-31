"""FIXLIST addressing: человеческий ключ <-> issue.id.

issue.id — идентичность. (module, runid, chunk, local) и
(module, runid, graph, local) — адресация, представление.
Этап 2: запись параллельно с issue + сверка. Читатели ещё на issue.

base импортируется ТОЛЬКО внутри функций: цепочка
bootstrap -> base -> transition_state_machine -> gitutil -> bootstrap
уже цикл, модульный импорт его замкнёт.
"""
from __future__ import annotations

import sqlite3
import sys


def add_con(con, 
            issue_id: int, 
            *, 
            module: str, 
            runid: int,
            finding_id: str, 
            chunk_id: int, 
            local_id: int,
            graph_name: str | None = None, now: str) -> None:
    """Запись в ТОЙ ЖЕ транзакции, что и issue: полу-мапленный отчёт
    невозможен. Строгий INSERT: конфликт адреса — баг движка, а не
    повод молча перезаписать чужую строку."""
    try:
        con.execute(
            "INSERT INTO fixlist_mapping "
            "(id, module, runid, finding_id, chunk_id, local_id, "
            " graph_name, dt) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (issue_id, module, runid, finding_id, chunk_id, local_id,
             graph_name or None, now))
    except sqlite3.IntegrityError as exc:
        raise RuntimeError(
            f"fixlist address collision: {module}:{runid}/{chunk_id}/"
            f"{local_id}"
            + (f" graph={graph_name}" if graph_name else "")
            + f" (issue {issue_id}): {exc}") from exc


def add(issue_id: int, **kw) -> None:
    from .base import _now_iso, connect
    kw.setdefault("now", _now_iso())
    with connect() as con:
        add_con(con, issue_id, **kw)


def remove(issue_id: int) -> int:
    from .base import connect
    with connect() as con:
        return con.execute("DELETE FROM fixlist_mapping WHERE id = ?",
                           (issue_id,)).rowcount


def audit() -> list[str]:
    """Расхождения issue <-> fixlist_mapping. Пусто = согласованы.
    Это приёмка этапа 2 и guard перед этапом 3 (дроп колонок)."""
    from .base import connect
    out: list[str] = []
    with connect() as con:
        n_i = con.execute("SELECT COUNT(*) FROM issue").fetchone()[0]
        n_m = con.execute("SELECT COUNT(*) FROM fixlist_mapping").fetchone()[0]
        if n_i != n_m:
            out.append(f"count: issue={n_i}, mapping={n_m}")
        for r in con.execute(
                "SELECT i.id, r.module, i.runid, i.chunk_id, i.local_id "
                "FROM issue i JOIN report r ON r.id = i.report_id "
                "LEFT JOIN fixlist_mapping m ON m.id = i.id "
                "WHERE m.id IS NULL LIMIT 10"):
            out.append(f"unmapped: issue {r['id']} {r['module']}:"
                       f"{r['runid']}/{r['chunk_id']}/{r['local_id']}")
        for r in con.execute(
                "SELECT m.id FROM fixlist_mapping m "
                "JOIN issue i ON i.id = m.id "
                "JOIN report r ON r.id = i.report_id "
                "WHERE m.module != r.module OR m.runid != i.runid "
                "   OR m.chunk_id != i.chunk_id OR m.local_id != i.local_id "
                "   OR m.finding_id != i.finding_id "
                "   OR IFNULL(m.graph_name,'') != IFNULL(i.graph_name,'') "
                "LIMIT 10"):
            out.append(f"drift: issue {r['id']}")
        for r in con.execute(
                "SELECT m.id FROM fixlist_mapping m "
                "LEFT JOIN issue i ON i.id = m.id "
                "WHERE i.id IS NULL LIMIT 10"):
            out.append(f"orphan mapping: {r['id']}")
    return out


def main() -> int:
    from .bootstrap import load_current_project
    load_current_project()
    problems = audit()
    for p in problems:
        print(p, file=sys.stderr)
    print(f"[fixlist] {'OK' if not problems else f'{len(problems)} problem(s)'}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
