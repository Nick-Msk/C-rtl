"""Сиды тестового каталога: testcases, testreplies, testexpected.
Данные живут здесь, не в conf. Пока в ОБЩЕМ реестре (не только test.db).

Владение полями различается:
- testcases / testreplies: структура code-owned целиком — она обязана
  совпадать с tests/projects, tests/fixtures и цепочкой ответов;
- testexpected: expected_result — DB-owned (asserции правит человек),
  code-owned только descr.

'{name}' в target/expected_result — литерал для runner'а, сид его НЕ форматирует.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime

# ─── Данные (перенесено из conf) ─────────────────────────────────
# id -> (category, name, descr, positive)
TESTCASES_META: dict[int, tuple[str, str, str, int]] = {
    1: ("simulation", "testprj1",
        "happy path: adopt -> classify -> commit -> merge", 1),
    2: ("refusal", "testprj2",
        "classifier refuses: no-action closes ticket, needs-review stays open", 0),
}

# replyid -> (category, seq, target, descr)
TESTREPLIES_META: dict[int, tuple[str, int, str, str]] = {
    1: ("simulation", 1, "ai-check-{name}",        "review + autoupload tickets"),
    2: ("simulation", 2, "ai-fix-{name}",          "classify"),
    3: ("simulation", 3, "ai-fix-commit-{name}",   "commit cached proposals"),
    4: ("simulation", 4, "ai-merge-{name}",        "merge into sandbox master"),
    5: ("refusal",    1, "ai-check-{name}",        "review + autoupload tickets"),
    6: ("refusal",    2, "ai-fix-{name}",          "classify refuses both findings"),
}

# (case_id, replyid, seq, expected_result, descr)
TEST_EXPECTED: list[tuple[int, int, int, str, str]] = [
    (1, 1, 1, "remote count = 3",  "check autoupload created live tickets"),
    (1, 1, 2, "status 1/1 = added", "ingested, not triaged"),
    (1, 2, 1, "status 1/1 = proposed-to-fix", "local proposal cached"),
    (1, 2, 2, "status 1/2 = analyze-by-dev",  "non-local verdict"),
    (1, 2, 3, "status 1/1001 = no-action",    "not-a-defect verdict"),
    (1, 2, 4, "calls classify = 3",           "one stub call per finding"),
    (1, 3, 1, "status 1/1 = fixed",           "commit landed"),
    (1, 3, 2, "branch ai-checker-{name}-* count = 1", "one fix branch"),
    (1, 4, 1, "status 1/1 = merged",          "merge recorded"),
    (1, 4, 2, "master contains Check fopen result in parse_int", "subject on master"),
    (1, 4, 3, "branch ai-checker-{name}-* count = 0", "branch deleted"),
    (1, 4, 4, "file {name}/src/main.c contains if (!f)", "patch in tree"),
    (1, 4, 5, "remote status 1/1 = closed",   "merged ticket closed"),
    (2, 5, 1, "remote count = 2",  "check autoupload created live tickets"),
    (2, 5, 2, "status 1/1 = added", "ingested, not triaged"),
    (2, 5, 3, "status 1/2 = added", "ingested, not triaged"),
    (2, 6, 1, "status 1/1 = no-action",      "not-a-defect verdict"),
    (2, 6, 2, "status 1/2 = analyze-by-dev", "non-local verdict"),
    (2, 6, 3, "remote status 1/1 = closed",  "no-action decision closes ticket"),
    (2, 6, 4, "remote status 1/2 = open",    "needs-review keeps ticket open"),
    (2, 6, 5, "calls classify = 2",          "one stub call per finding"),
]


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def cases_seed(con: sqlite3.Connection) -> None:
    """testcases. Структура code-owned: категория/имя/positive/descr
    обновляются — каталог обязан совпадать с деревом tests/."""
    now = _now()
    for cid, (cat, name, descr, positive) in TESTCASES_META.items():
        con.execute(
            "INSERT INTO testcases (id, category, name, descr, positive, dt) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "  category = excluded.category, name = excluded.name, "
            "  positive = excluded.positive, descr = excluded.descr",
            (cid, cat, name, descr, positive, now))


def replies_seed(con: sqlite3.Connection) -> None:
    """testreplies. Структура code-owned целиком (цепочка ответов)."""
    for rid, (cat, seq, target, descr) in TESTREPLIES_META.items():
        con.execute(
            "INSERT INTO testreplies (replyid, category, seq, target, descr) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(replyid) DO UPDATE SET "
            "  category = excluded.category, seq = excluded.seq, "
            "  target = excluded.target, descr = excluded.descr",
            (rid, cat, seq, target, descr))


def expected_seed(con: sqlite3.Connection) -> None:
    """testexpected. expected_result — DB-owned, НЕ перезаписывается;
    обновляется только descr. Требует cases_seed + replies_seed ДО себя:
    категории читаются из БД, а не из словарей."""
    case_cat = {r["id"]: r["category"] for r in
                con.execute("SELECT id, category FROM testcases")}
    reply_cat = {r["replyid"]: r["category"] for r in
                 con.execute("SELECT replyid, category FROM testreplies")}
    for cid, rid, seq, expr, descr in TEST_EXPECTED:
        if cid not in case_cat:
            raise ValueError(
                f"testexpected({cid},{rid},{seq}): testcase {cid} absent "
                f"from DB — cases_seed must run before expected_seed")
        if rid not in reply_cat:
            raise ValueError(
                f"testexpected({cid},{rid},{seq}): testreply {rid} absent "
                f"from DB — replies_seed must run before expected_seed")
        if case_cat[cid] != reply_cat[rid]:
            raise ValueError(
                f"testexpected({cid},{rid},{seq}): reply category "
                f"{reply_cat[rid]!r} != case category {case_cat[cid]!r}")
        con.execute(
            "INSERT INTO testexpected (id, replyid, seq, expected_result, descr) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(id, replyid, seq) DO UPDATE SET descr = excluded.descr",
            (cid, rid, seq, expr, descr))
        