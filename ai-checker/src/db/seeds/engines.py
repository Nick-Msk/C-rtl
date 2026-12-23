import sqlite3


def seed(con: sqlite3.Connection) -> None:
    from datetime import datetime

    import engines  # лениво: engines.base импортирует db
    now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    for name in engines.available():
        meta = getattr(engines.load(name), "META", {})
        con.execute(
            "INSERT INTO engines (type, descr, enabled, dt) VALUES (?,?,1,?) "
            "ON CONFLICT(type) DO UPDATE SET descr = excluded.descr",
            (name, meta.get("descr", ""), now))
        