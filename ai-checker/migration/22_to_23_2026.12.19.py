# migration/21_to_22_<date>.py: report.project -> module, -excluded_dirs,
# +engine (backfill из issue), UNIQUE(module, engine, run_id);
# backups раскладываются по migration/backups/<proj>/.

PRAGMA foreign_keys = OFF

con.execute("DROP TABLE IF EXISTS report_new")
con.execute("""
CREATE TABLE report_new (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    module          TEXT NOT NULL,
    engine          TEXT NOT NULL DEFAULT 'chunk',
    run_id          INTEGER,
    base_sha        TEXT,
    model           TEXT,
    kind            TEXT NOT NULL DEFAULT 'full',
    started         TEXT,
    duration_s      REAL,
    baseline_branch TEXT,
    dt              TEXT NOT NULL,
    path            TEXT,                     -- мёртвое поле, умрёт в v23
    UNIQUE (module, engine, run_id)
)""")
con.execute("""
INSERT INTO report_new (id, module, engine, run_id, base_sha, model, kind,
                        started, duration_s, baseline_branch, dt, path)
SELECT r.id, r.project,
       COALESCE((SELECT i.engine FROM issue i WHERE i.report_id = r.id
                 AND i.engine IS NOT NULL AND i.engine != ''
                 ORDER BY i.id DESC LIMIT 1), 'chunk'),
       r.run_id, r.base_sha, r.model, r.kind, r.started, r.duration_s,
       r.baseline_branch, r.dt, r.path
FROM report r""")
con.execute("DROP TABLE report")
con.execute("ALTER TABLE report_new RENAME TO report")
con.execute("PRAGMA user_version = 23")

PRAGMA foreign_keys = ON

