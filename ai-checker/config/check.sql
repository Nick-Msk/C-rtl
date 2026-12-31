-- ai-checker schema (v11)
-- Loaded by db._schema_sql() when creating a fresh check.db.
-- Version tracked in db.SCHEMA_VERSION and PRAGMA user_version.
--
-- To regenerate from scratch:
--   rm config/check.db*
--   make ai-check-<proj>

-- Single source of truth for issue statuses.
-- terminal = 1: final state — automation never overwrites it and
-- never picks such an issue up for reprocessing.
-- descr is refreshed from db.STATUSES_META; terminal is local policy.
CREATE TABLE IF NOT EXISTS statuses (
    name        TEXT PRIMARY KEY,
    descr       TEXT NOT NULL,
    terminal    INTEGER NOT NULL DEFAULT 0 CHECK (terminal IN (0, 1)),
    proposals   TEXT DEFAULT '',
    resolved    INTEGER CHECK (resolved in (0, 1))
);

CREATE TABLE IF NOT EXISTS base_commit (
    sha         TEXT PRIMARY KEY,
    short_sha   TEXT NOT NULL,
    branch      TEXT,
    first_dt    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS engines (
    type        TEXT PRIMARY KEY,
    descr       TEXT NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1,   -- DB-owned policy, как trackers.enabled
    dt          TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Actors: specific operations (pipeline step / Python method)
-- that transition an issue between statuses. Excludes ai-check,
-- which creates 'added' directly (INSERT) rather than performing a transition.
CREATE TABLE IF NOT EXISTS actors (
    name        TEXT PRIMARY KEY,
    descr       TEXT
);

CREATE TABLE IF NOT EXISTS llmruns (
    runid           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL CHECK (kind IN ('check', 'fix', 'doxy')),
    actor           TEXT REFERENCES actors(name),  -- NULL = check run, no actor
    url             TEXT NOT NULL,
    name            TEXT,
    start_time      TEXT NOT NULL,
    end_time        TEXT,
    status          TEXT NOT NULL DEFAULT 'running'
                    CHECK (status IN ('running', 'ok', 'failed')),
    in_tokens       INTEGER NOT NULL DEFAULT 0,
    out_tokens      INTEGER NOT NULL DEFAULT 0,
    requests        INTEGER NOT NULL DEFAULT 0,
    origin_chars    INTEGER NOT NULL DEFAULT 0,
    origin_lines    INTEGER NOT NULL DEFAULT 0,
    processed_chars INTEGER NOT NULL DEFAULT 0,
    processed_lines INTEGER NOT NULL DEFAULT 0,
    baseline_runid  INTEGER REFERENCES llmruns(runid)
);
CREATE INDEX IF NOT EXISTS idx_llmruns_start ON llmruns(start_time);

CREATE TABLE IF NOT EXISTS report (
    run_id              INTEGER REFERENCES llmruns(runid),
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    module              TEXT NOT NULL,
    excluded_dirs       TEXT NOT NULL DEFAULT '',       -- TODO: remove that
    path                TEXT NOT NULL UNIQUE,
    base_sha            TEXT NOT NULL REFERENCES base_commit(sha),
    model               TEXT,
    kind                TEXT NOT NULL,
    baseline_branch     TEXT,
    started             TEXT NOT NULL,
    duration_s          REAL,
    dt                  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS issue (
    runid           INTEGER NOT NULL REFERENCES llmruns(runid),
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id       INTEGER NOT NULL REFERENCES report(id) ON DELETE CASCADE,
    finding_id      TEXT NOT NULL,
    chunk_id        INTEGER NOT NULL,
    graph_name      TEXT,
    local_id        INTEGER NOT NULL,
    section         TEXT NOT NULL,
    title           TEXT NOT NULL,
    text            TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'added' REFERENCES statuses(name),
    reason          TEXT,
    direction       TEXT,
    fix_branch      TEXT,
    fix_commit      TEXT,
    fix_subject     TEXT,
    fix_runid       INTEGER,          -- run of ai-fix
    carried_from    INTEGER REFERENCES issue(id),
    carry_score     REAL,
    merge_commit    TEXT,
    merged_dt       TEXT,
    engine          TEXT REFERENCES engines(type),   -- NULL = legacy chunk
    symbol          TEXT,
    dt              TEXT NOT NULL,
    UNIQUE (report_id, chunk_id, local_id)
);

CREATE INDEX IF NOT EXISTS idx_issue_runid ON issue(runid);
CREATE INDEX IF NOT EXISTS idx_issue_status ON issue(status);
CREATE INDEX IF NOT EXISTS idx_issue_report ON issue(report_id);

CREATE TABLE ticket (
    runid      INTEGER NOT NULL REFERENCES llmruns(runid), -- = issue.runid (check run)
    issue_id   INTEGER NOT NULL REFERENCES issue(id) ON DELETE CASCADE,
    tracker    TEXT NOT NULL,           -- 'jira' | 'github' | ...
    key        TEXT NOT NULL,           -- 'NGUTILS-123'
    url        TEXT,
    remote_state TEXT,                  -- last status in Jira
    intent     TEXT CHECK (intent IN ('merge','reject','rework','defer')),  -- NULL | 'merge' | 'reject' | 'rework'
    intent_dt  TEXT,
    synced_dt  TEXT NOT NULL,
    PRIMARY KEY (tracker, key)
);
CREATE UNIQUE INDEX idx_ticket_issue ON ticket(issue_id, tracker);

CREATE TABLE proposal_commit (
    runid           INTEGER NOT NULL REFERENCES llmruns(runid),
    issue_id        INTEGER NOT NULL REFERENCES issue(id) ON DELETE CASCADE,
    seq             INTEGER NOT NULL DEFAULT 1,
    fix_runid       INTEGER NOT NULL DEFAULT 0 REFERENCES llmruns(runid),
    file            TEXT NOT NULL,
    edits_json      TEXT,
    old_snippet     TEXT NOT NULL,
    new_snippet     TEXT NOT NULL,
    explanation     TEXT NOT NULL DEFAULT '',
    commit_msg      TEXT NOT NULL,
    commit_subject  TEXT NOT NULL DEFAULT '',
    reason          TEXT NOT NULL DEFAULT '',
    file_sha256     TEXT NOT NULL,
    dt              TEXT NOT NULL,
    PRIMARY KEY (runid, issue_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_proposal_fix_run ON proposal_commit(fix_runid);
CREATE INDEX IF NOT EXISTS idx_proposal_commit ON proposal_commit(runid);
CREATE INDEX IF NOT EXISTS idx_proposal_commit_dt ON proposal_commit(dt);

CREATE TABLE IF NOT EXISTS appmodules (
    name  TEXT PRIMARY KEY,
    descr TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS params (
    module        TEXT NOT NULL REFERENCES appmodules(name),
    name          TEXT NOT NULL,
    value         TEXT NOT NULL,
    default_value TEXT NOT NULL,
    descr         TEXT NOT NULL DEFAULT '',
    is_del        INTEGER NOT NULL DEFAULT 0 CHECK (is_del in (0, 1)),
    dt            TEXT NOT NULL,
    PRIMARY KEY (module, name)
);


-- Valid transitions. Step eligibility =
--   SELECT DISTINCT status WHERE actor = ? AND allowed = 'y'.
-- allowed is a DB-owned debug flag ('n' disables the transition);
-- seeding does NOT reset it.
CREATE TABLE transition_status (
    status     TEXT NOT NULL REFERENCES statuses(name),
    actor      TEXT NOT NULL REFERENCES actors(name),
    new_status TEXT NOT NULL REFERENCES statuses(name),
    allowed    TEXT NOT NULL DEFAULT 'y' CHECK (allowed IN ('y','n')),
    descr      TEXT,
    PRIMARY KEY (status, actor, new_status)
);
CREATE INDEX idx_transition_actor ON transition_status(actor);

-- ── issue_history: аудит переходов статуса ──────────────────────────
-- Только базовое: old -> new плюс fix_*/merge_commit/reason.
-- OLD-значения обязательны: mark_merged и close_period обнуляют fix_*,
-- так что NEW-only потерял бы ветку и sha на самых важных переходах.
CREATE TABLE IF NOT EXISTS issue_history (
    id             INTEGER PRIMARY KEY,
    issue_id       INTEGER NOT NULL REFERENCES issue(id) ON DELETE CASCADE,
    dt             TEXT    NOT NULL,
    old_status     TEXT,                    -- NULL = new item
    new_status     TEXT    NOT NULL,
    old_fix_branch TEXT,
    new_fix_branch TEXT,
    old_fix_commit TEXT,
    new_fix_commit TEXT,
    merge_commit   TEXT,
    reason         TEXT
);

CREATE INDEX IF NOT EXISTS idx_issue_history_issue
    ON issue_history(issue_id, id);

CREATE TRIGGER IF NOT EXISTS issue_history_insert
AFTER INSERT ON issue
BEGIN
    INSERT INTO issue_history (issue_id, dt, old_status, new_status,
                               new_fix_branch, new_fix_commit, reason)
    VALUES (NEW.id,
            COALESCE(NEW.dt,
                     strftime('%Y-%m-%dT%H:%M:%S', 'now', 'localtime')),
            NULL, NEW.status, NEW.fix_branch, NEW.fix_commit, NEW.reason);
END;

-- Переход. WHEN отсекает A -> A: состояние не изменилось — не событие.
-- 'localtime' обязателен: _now_iso() пишет локальное время, SQLite 'now' — UTC.
CREATE TRIGGER IF NOT EXISTS issue_history_status
AFTER UPDATE OF status ON issue
WHEN OLD.status IS NOT NEW.status
BEGIN
    INSERT INTO issue_history (issue_id, dt, old_status, new_status,
                               old_fix_branch, new_fix_branch,
                               old_fix_commit, new_fix_commit,
                               merge_commit, reason)
    VALUES (NEW.id,
            COALESCE(NEW.dt,
                     strftime('%Y-%m-%dT%H:%M:%S', 'now', 'localtime')),
            OLD.status, NEW.status,
            OLD.fix_branch, NEW.fix_branch,
            OLD.fix_commit, NEW.fix_commit,
            NEW.merge_commit, NEW.reason);
END;

-- for litecli.
CREATE VIEW IF NOT EXISTS issue_history_full AS
SELECT h.id, h.dt, r.project,
       i.runid || '/' || i.chunk_id || '/' || i.local_id AS key,
       h.old_status, h.new_status,
       h.old_fix_branch, h.new_fix_branch,
       h.old_fix_commit, h.new_fix_commit,
       h.merge_commit, h.reason
FROM issue_history h
JOIN issue  i ON i.id = h.issue_id
JOIN report r ON r.id = i.report_id;

CREATE TABLE IF NOT EXISTS tracker_mapping (
    backend       TEXT NOT NULL,
    status        TEXT NOT NULL REFERENCES statuses(name),
    remote_status TEXT NOT NULL,
    PRIMARY KEY (backend, status)
);

-- Связь находки с удалённым тикетом. dry=1 — только payload, тикета нет.
CREATE TABLE IF NOT EXISTS issue_remote (
    issue_id      INTEGER NOT NULL REFERENCES issue(id) ON DELETE CASCADE,
    backend       TEXT    NOT NULL,
    remote_id     TEXT,
    remote_url    TEXT,
    remote_status TEXT,
    dry           INTEGER NOT NULL DEFAULT 0,
    closed        INTEGER NOT NULL DEFAULT 0,
    dt            TEXT    NOT NULL,
    PRIMARY KEY (issue_id, backend)
);

CREATE TABLE IF NOT EXISTS trackers (
    tracker TEXT PRIMARY KEY,
    descr   TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS tracker_params (
    tracker TEXT NOT NULL REFERENCES trackers(tracker),
    param   TEXT NOT NULL,
    value   TEXT,
    descr   TEXT,
    PRIMARY KEY (tracker, param)
);

CREATE TABLE IF NOT EXISTS tracker_labels (
    tracker    TEXT NOT NULL REFERENCES trackers(tracker),
    label_name TEXT NOT NULL,
    color      TEXT NOT NULL,     -- hex without #
    descr      TEXT,
    PRIMARY KEY (tracker, label_name)
);

CREATE TABLE IF NOT EXISTS tracker_milestones (
    tracker        TEXT NOT NULL REFERENCES trackers(tracker),
    milestone_name TEXT NOT NULL,
    descr          TEXT,
    PRIMARY KEY (tracker, milestone_name)
);

CREATE TABLE IF NOT EXISTS testcases (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL DEFAULT 'simulation',
    name     TEXT NOT NULL,
    descr    TEXT,
    positive INTEGER NOT NULL DEFAULT 1 CHECK (positive IN (0, 1)),
    dt       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS testreplies (
    replyid  INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL DEFAULT 'simulation',
    seq      INTEGER NOT NULL,          -- порядок шага внутри категории
    target   TEXT NOT NULL,             -- make-таргет; '{name}' подставляется
    descr    TEXT,
    UNIQUE (category, seq)
);

CREATE TABLE IF NOT EXISTS testexpected (
    id              INTEGER NOT NULL REFERENCES testcases(id) ON DELETE CASCADE,
    replyid         INTEGER NOT NULL REFERENCES testreplies(replyid) ON DELETE CASCADE,
    seq             INTEGER NOT NULL,   -- номер проверки внутри шага
    expected_result TEXT NOT NULL,
    descr           TEXT,
    PRIMARY KEY (id, replyid, seq)
);

CREATE TABLE IF NOT EXISTS prompt_levels (
    lang  TEXT NOT NULL,
    level INTEGER NOT NULL,          -- placement: порядок разделов в промпте
    name  TEXT NOT NULL,
    descr TEXT,
    PRIMARY KEY (lang, level),
    UNIQUE (lang, name)
);

CREATE TABLE IF NOT EXISTS prompt_files (
    type     TEXT NOT NULL,          -- 'check' | 'check_suppress' | ...
    lang     TEXT NOT NULL,          -- 'ru' | 'en'
    filename TEXT NOT NULL,          -- относительно prompts/, без каталога
    descr    TEXT,
    dt       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S', 'now', 'localtime')),
    PRIMARY KEY (type, lang)
);

-- Project file inventory: one-time scan, then all modules read from here
CREATE TABLE IF NOT EXISTS projfiletypes (
    type      TEXT PRIMARY KEY,
    extension TEXT NOT NULL UNIQUE,
    descr     TEXT,
    dt        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projpaths (
    path        TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    dt          TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_projpaths_name ON projpaths(name);

-- Project modules: logical grouping of files within a scan root.
-- projname FK -> projpaths.name; (projname, name) is the composite PK.
-- '.' is the default module (structural, always alive).
CREATE TABLE IF NOT EXISTS projmodules (
    projname      TEXT NOT NULL REFERENCES projpaths(name) ON DELETE CASCADE,
    name          TEXT NOT NULL DEFAULT '.',
    relativepath  TEXT NOT NULL DEFAULT '.',
    descr         TEXT NOT NULL DEFAULT '',
    del           INTEGER NOT NULL DEFAULT 0,
    excl          INTEGER NOT NULL DEFAULT 0,
    dt            TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (projname, name)
);
CREATE INDEX IF NOT EXISTS ix_projmodules_relativepath ON projmodules(relativepath);
-- UNIQUE on name alone: projfiles.module REFERENCES projmodules(name)
-- needs a unique parent key. The PK is (projname, name), so this index
-- is what makes that FK legal. Same pattern as ux_projpaths_name above.
CREATE UNIQUE INDEX IF NOT EXISTS ux_projmodules_name ON projmodules(name);

CREATE TABLE IF NOT EXISTS projfiles (
    name        TEXT PRIMARY KEY,
    type        TEXT NOT NULL REFERENCES projfiletypes(type),
    module      TEXT NOT NULL DEFAULT '.' REFERENCES projmodules(name),
    descr       TEXT,
    del         INTEGER NOT NULL DEFAULT 0 CHECK (del IN (0, 1)),
    excl        INTEGER NOT NULL DEFAULT 0 CHECK (excl IN (0, 1)),
    dt          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_projfiles_type ON projfiles(type);
CREATE INDEX IF NOT EXISTS idx_projfiles_del ON projfiles(del);

CREATE TABLE IF NOT EXISTS projdefexclude (
    name        TEXT PRIMARY KEY,
    isfile      INTEGER NOT NULL CHECK (isfile IN (0, 1)),  -- 0: компонент каталога, 1: имя файла
    descr       TEXT,
    dt          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS data_transfer (
    tname     TEXT NOT NULL,
    colname   TEXT NOT NULL,
    value     TEXT,
    descr     TEXT,
    direction TEXT NOT NULL DEFAULT 'oneway' CHECK (direction IN ('oneway', 'twoway')),
    dt        TEXT NOT NULL,
    PRIMARY KEY (tname, colname)
);

-- AST engine parameters: per-module compile flags captured from build commands.
-- (projname, module, name) is the composite PK; module FK -> projmodules(name).
-- value = effective (user-editable).
-- is_parsed: 0 = init param (ai-ast-init), 1 = parsed param (auto-detected).
CREATE TABLE IF NOT EXISTS ast_projparams (
    projname      TEXT NOT NULL,
    module        TEXT NOT NULL DEFAULT '.',
    name          TEXT NOT NULL,
    value         TEXT NOT NULL DEFAULT '',
    is_parsed     INTEGER NOT NULL DEFAULT 0,
    descr         TEXT NOT NULL DEFAULT '',
    dt            TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (projname, module, name),
    FOREIGN KEY (projname, module) REFERENCES projmodules(projname, name) ON DELETE CASCADE
);

-- AST strategies: per-module review policies.
-- A module's ast_projparams.strategy FK -> ast_strategies(name).
-- Strategy params live in ast_strategy_values, NOT in ast_projparams:
-- they are review policy, not build configuration.
CREATE TABLE IF NOT EXISTS ast_strategies (
    name        TEXT PRIMARY KEY,
    descr       TEXT NOT NULL DEFAULT '',
    dt          TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS ast_strategy_params (
    name        TEXT PRIMARY KEY,
    descr       TEXT NOT NULL DEFAULT '',
    dt          TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS ast_strategy_values (
    strategyname TEXT NOT NULL REFERENCES ast_strategies(name) ON DELETE CASCADE,
    paramname    TEXT NOT NULL REFERENCES ast_strategy_params(name) ON DELETE CASCADE,
    value        TEXT NOT NULL DEFAULT '',
    descr        TEXT NOT NULL DEFAULT '',
    dt           TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (strategyname, paramname)
);

CREATE TABLE IF NOT EXISTS check_categories (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    enginetype  TEXT NOT NULL REFERENCES engines(type),
    enabled     INTEGER NOT NULL DEFAULT 1,
    descr       TEXT,                     -- канонический fallback
    dt          TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(name, enginetype)
);

-- Переопределения на уровне проекта/модуля
CREATE TABLE IF NOT EXISTS check_projcategories (
    projname    TEXT NOT NULL,
    module      TEXT NOT NULL,
    categoryid  INTEGER NOT NULL REFERENCES check_categories(id) ON DELETE CASCADE,
    enabled     INTEGER NOT NULL DEFAULT 1,
    descr       TEXT,
    dt          TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (projname, module, categoryid),
    FOREIGN KEY (projname, module) REFERENCES projmodules(projname, name) ON DELETE CASCADE
);

-- Кэш-файлы движков (chunk-cache для chunk, _types.h/_machine.json для ast и т.д.)
CREATE TABLE IF NOT EXISTS check_engine_caches (
    enginetype  TEXT NOT NULL REFERENCES engines(type),
    lang        TEXT NOT NULL CHECK(lang IN ('ru','en')),
    pattern     TEXT NOT NULL,
    descr       TEXT,
    PRIMARY KEY (enginetype, lang, pattern)
);

-- Журнал применения дефолтов конфигурации.
-- Одна строка на применённый набор дефолтов.
-- logdt — метка самого набора (не время загрузки!), чтобы можно было
-- точно сравнивать: набор новее последнего применённого или нет.
CREATE TABLE IF NOT EXISTS logstat (
    dbname  TEXT NOT NULL,
    logdt   TEXT NOT NULL,
    dbpath  TEXT NOT NULL,
    user    TEXT NOT NULL DEFAULT 'CLI',
    PRIMARY KEY (dbname, logdt)
);

CREATE TABLE IF NOT EXISTS i18n (
    lang      TEXT NOT NULL CHECK(lang IN ('ru','en')),
    tablename TEXT NOT NULL,
    colname   TEXT NOT NULL,
    id        TEXT NOT NULL,
    value     TEXT NOT NULL,
    dt        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S','now','localtime')),
    PRIMARY KEY (lang, tablename, colname, id)
);
CREATE INDEX IF NOT EXISTS ix_i18n_row ON i18n(tablename, colname, id);

CREATE TABLE IF NOT EXISTS fix_category (
    id     INTEGER PRIMARY KEY,
    name   TEXT NOT NULL UNIQUE,
    descr  TEXT,                    -- канонический fallback
    dt     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS fix_patterns (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    enginetype  TEXT NOT NULL REFERENCES engines(type),
    category_id INTEGER NOT NULL REFERENCES fix_category(id) ON DELETE RESTRICT,
    enabled     INTEGER NOT NULL DEFAULT 1,
    descr       TEXT,
    dt          TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(name, enginetype)
);

CREATE TABLE fixlist_mapping (
        id          INTEGER PRIMARY KEY REFERENCES issue(id) ON DELETE CASCADE,
        module      TEXT    NOT NULL,
        runid       INTEGER NOT NULL REFERENCES llmruns(runid),
        finding_id  TEXT    NOT NULL,
        chunk_id    INTEGER NOT NULL,
        local_id    INTEGER NOT NULL,
        graph_name  TEXT,
        dt          TEXT    NOT NULL
    );

CREATE UNIQUE INDEX fixlist_addr_uk
        ON fixlist_mapping(module, runid, chunk_id, local_id);

CREATE UNIQUE INDEX fixlist_graph_uk
        ON fixlist_mapping(module, runid, graph_name, local_id)
        WHERE graph_name IS NOT NULL;

PRAGMA user_version = 26;

