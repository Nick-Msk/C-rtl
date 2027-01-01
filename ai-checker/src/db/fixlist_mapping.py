"""FIXLIST addressing: человеческий ключ <-> issue.id.

issue.id — идентичность. (module, runid, chunk, local) и
(module, runid, graph, local) — адресация, представление.
Этап 2: запись параллельно с issue + сверка. Читатели ещё на issue.

base импортируется ТОЛЬКО внутри функций: цепочка
bootstrap -> base -> transition_state_machine -> gitutil -> bootstrap
уже цикл, модульный импорт его замкнёт.
"""
from __future__ import annotations

import re
import sqlite3
import sys
from dataclasses import dataclass

_NUM = re.compile(r"^\d+$")
_GRAPH = re.compile(r"^[A-Za-z_][\w.-]*$")
_SPAN = re.compile(r"^(\d+)(?:-(\d+|\*))?$")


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


class NotFound(LookupError):
    pass


class Ambiguous(LookupError):
    pass


@dataclass(frozen=True)
class Sel:
    """Один разобранный токен FIXLIST.
    chunk=None — любой чанк ('R/*/L' или графовый ключ);
    (lo, hi) с None на конце — открытая граница."""
    runid: int | None = None
    graph: str | None = None
    chunk: tuple[int | None, int | None] | None = None
    local: tuple[int | None, int | None] = (None, None)

    def where(self) -> tuple[str, list]:
        q: list[str] = []
        p: list = []
        if self.runid is not None:
            q.append("m.runid = ?"); p.append(self.runid)
        if self.graph is not None:
            q.append("m.graph_name = ?"); p.append(self.graph)
        elif self.chunk is not None:
            w, pp = _span_clause("m.chunk_id", self.chunk)
            q.append(w); p += pp
        w, pp = _span_clause("m.local_id", self.local)
        if w != "1=1":
            q.append(w); p += pp
        return (" AND ".join(q) or "1=1"), p


def _span_clause(col: str, span) -> tuple[str, list]:
    lo, hi = span
    if lo is not None and hi is not None and lo == hi:
        return f"{col} = ?", [lo]
    q: list[str] = []; p: list = []
    if lo is not None:
        q.append(f"{col} >= ?"); p.append(lo)
    if hi is not None:
        q.append(f"{col} <= ?"); p.append(hi)
    return (" AND ".join(q) or "1=1"), p


def _one(tok: str) -> Sel | None:
    parts = tok.split("/")
    if len(parts) == 3:
        if not _NUM.match(parts[0]):
            return None
        run, mid, last = int(parts[0]), parts[1], parts[2]
    elif len(parts) == 2:
        run, mid, last = None, parts[0], parts[1]
    else:
        return None
    ls = _span(last)
    if ls is None:
        return None
    if mid == "*":
        if run is None:
            return None            # '*/2' — ни прогона, ни чанка: не адрес
        return Sel(run, None, None, ls)
    cs = _span(mid)                # 19 | 19-20 | 19-* | *
    if cs is not None:
        return Sel(run, None, cs, ls)
    if _GRAPH.match(mid):
        return Sel(run, mid, None, ls)
    return None


@dataclass(frozen=True)
class Key:
    issue_id: int
    module: str
    runid: int
    chunk_id: int
    local_id: int
    graph_name: str | None

    @property
    def numeric(self) -> str:
        return f"{self.runid}/{self.chunk_id}/{self.local_id}"

    @property
    def stable(self) -> str:
        return (f"{self.graph_name}/{self.local_id}"
                if self.graph_name else self.numeric)


# ── разбор ───────────────────────────────────────────────────────
def _span(s: str) -> tuple[int | None, int | None] | None:
    if s == "*":
        return (None, None)
    m = _SPAN.match(s)
    if not m:
        return None
    lo = int(m.group(1))
    if m.group(2) is None:
        return (lo, lo)
    return (lo, None if m.group(2) == "*" else int(m.group(2)))


def parse(expr: str) -> list[Sel] | None:
    """None = фильтра нет (пустая строка). '^30'/'#30' разбирает select()."""
    if not expr or not expr.strip():
        return None
    out: list[Sel] = []
    for tok in (t for t in re.split(r"[,\s]+", expr.strip()) if t):
        if tok == "*":
            out.append(Sel())
            continue
        if tok[0] in "^#":
            continue
        s = _one(tok)
        if s is None:
            print(f"[fixlist] warn: cannot parse {tok!r} — ignored",
                  file=sys.stderr)
            continue
        out.append(s)
    return out


# ── «последний»: определение живёт в base, здесь только вызов ────
def latest_run(module: str) -> int | None:
    from .base import latest_runid_by_module
    return latest_runid_by_module().get(module)


def _ids(sels: list[Sel], module: str | None, latest: bool) -> list[int]:
    from .base import connect
    rid = latest_run(module) if latest else None
    if latest and rid is None:
        return []
    clauses: list[str] = []
    params: list = []
    for s in sels:
        w, p = s.where()
        # явный runid в ключе побеждает latest: '593/1/*' не должен
        # молча стать пустым, когда последний прогон — 601
        if latest and s.runid is None and rid is not None:
            w += " AND m.runid = ?"; p.append(rid)
        clauses.append("(" + w + ")")
        params.extend(p)
    q = ("SELECT m.id FROM fixlist_mapping m "
         "WHERE (" + " OR ".join(clauses) + ") ")
    if module:
        q += "AND m.module = ? "; params.append(module)
    with connect() as con:
        rows = con.execute(
            q + "ORDER BY m.runid, m.chunk_id, m.local_id", params).fetchall()
    return [r["id"] for r in rows]


def select(module: str | None, expr: str, *, latest: bool = False,
           report_key: str | None = None) -> list[int] | None:
    """Единственная точка входа для CLI. None = фильтра нет.
    report_key сужает выборку ЭТИМ отчётом: чужой прогон с теми же
    chunk/local не должен подсунуть ложное совпадение."""

    if latest and not module:
        raise ValueError("latest=True needs a module")
    sels = parse(expr)
    if sels is None:
        return None
    ids: set[int] = set()
    for tok in (t for t in re.split(r"[,\s]+", (expr or "").strip()) if t):
        if tok[0] in "^#":
            got = by_ticket(tok[1:], module)
            if not got:
                print(f"[fixlist] warn: {tok}: no live tracker link",
                      file=sys.stderr)
            ids.update(got)
    if sels:
        ids.update(_ids(sels, module, latest))

    # TODO: not sure about that logic
    if report_key is not None and ids:
        from .base import connect
        ph = ",".join("?" * len(ids))
        with connect() as con:
            rows = con.execute(
                "SELECT i.id FROM issue i JOIN report r ON r.id = i.report_id "
                f"WHERE r.path = ? AND i.id IN ({ph})",
                (report_key, *sorted(ids))).fetchall()
        ids = {r["id"] for r in rows}
    return sorted(ids)


def by_ticket(ref: str, module: str | None = None) -> list[int]:
    """'30' / 'gitea:30' -> issue.id. Только LIVE-связи."""
    from .base import connect
    backend, _, rid = ref.partition(":")
    if not rid:
        backend, rid = "", backend
    q = ("SELECT rm.issue_id AS id FROM issue_remote rm "
         "JOIN fixlist_mapping m ON m.id = rm.issue_id "
         "WHERE rm.remote_id = ? AND rm.dry = 0 AND rm.remote_id != '' ")
    p: list = [rid]
    if backend:
        q += "AND rm.backend = ? "; p.append(backend)
    if module:
        q += "AND m.module = ? "; p.append(module)
    with connect() as con:
        return [r["id"] for r in con.execute(q, p)]


# ── точечный поиск ───────────────────────────────────────────────
def fixlist_find(module=None, 
                 *, 
                 runid=None, 
                 graph_name=None,
                 chunk_id=None, 
                 local_id=None) -> list[int]:
    return _ids([Sel(runid, graph_name,
                     None if chunk_id is None else (chunk_id, chunk_id),
                     (local_id, local_id))], module, False)


def fixlist_lastrunfind(module, 
                        *, 
                        graph_name=None,
                        chunk_id=None, 
                        local_id=None) -> list[int]:
    return _ids([Sel(None, graph_name,
                     None if chunk_id is None else (chunk_id, chunk_id),
                     (local_id, local_id))], module, True)


def fixlist_find_uniq(module: str | None = None, 
                      **kw) -> int:
    ids = fixlist_find(module, **kw)
    if not ids:
        raise NotFound(f"no finding for {kw} in {module or '(any module)'}")
    if len(ids) > 1:
        raise Ambiguous(f"{len(ids)} findings for {kw}: {ids}")
    return ids[0]


def fixlist_lastrunfind_uniq(module: str, 
                             **kw) -> int:
    ids = fixlist_lastrunfind(module, **kw)
    if not ids:
        raise NotFound(f"no finding for {kw} in latest run of {module}")
    if len(ids) > 1:
        raise Ambiguous(f"{len(ids)} findings for {kw}: {ids}")
    return ids[0]


def keys_of(ids: list[int]) -> dict[int, Key]:
    """Обратная сторона: печать в status/merge/fix."""
    
    from .base import connect
    if not ids:
        return {}
    ph = ",".join("?" * len(ids))
    with connect() as con:
        rows = con.execute(
            "SELECT id, module, runid, chunk_id, local_id, graph_name "
            f"FROM fixlist_mapping WHERE id IN ({ph})"
            "ORDER BY runid, chunk_id, local_id", ids).fetchall()
    return {r["id"]: Key(r["id"], r["module"], r["runid"], r["chunk_id"],
                         r["local_id"], r["graph_name"]) for r in rows}


def runids(expr: str) -> set[int]:
    """Явные runid в FIXLIST. Ключи без прогона ('20/1', 'fn_x/1', '*')
    маршрут не задают — их обслуживает latest-per-module."""

    return {s.runid for s in (parse(expr) or []) if s.runid is not None}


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
