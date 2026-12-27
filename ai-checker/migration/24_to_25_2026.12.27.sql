-- v25.sql — применять к каждой существующей check.db
PRAGMA foreign_keys = OFF;          -- ДО BEGIN: внутри транзакции no-op
BEGIN;

DROP TABLE IF EXISTS check_projcategories;
DROP TABLE IF EXISTS check_categories;
DROP TABLE IF EXISTS check_engine_caches;
DROP TABLE IF EXISTS fix_patterns;      -- ребёнок fix_category, RESTRICT
DROP TABLE IF EXISTS fix_category;
DROP TABLE IF EXISTS i18n;
DROP VIEW  IF EXISTS projfilelinks_full;
DROP TABLE IF EXISTS projfilelinks;

CREATE TABLE check_categories (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    enginetype  TEXT NOT NULL REFERENCES engines(type),
    enabled     INTEGER NOT NULL DEFAULT 1,
    descr       TEXT,                     -- канонический fallback
    dt          TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(name, enginetype)
);

CREATE TABLE check_projcategories (
    projname    TEXT NOT NULL,
    module      TEXT NOT NULL,
    categoryid  INTEGER NOT NULL REFERENCES check_categories(id) ON DELETE CASCADE,
    enabled     INTEGER NOT NULL DEFAULT 1,
    descr       TEXT,
    dt          TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (projname, module, categoryid),
    FOREIGN KEY (projname, module) REFERENCES projmodules(projname, name) ON DELETE CASCADE
);

CREATE TABLE check_engine_caches (
    enginetype  TEXT NOT NULL REFERENCES engines(type),
    pattern     TEXT NOT NULL,
    descr       TEXT,
    PRIMARY KEY (enginetype, pattern)
);

CREATE TABLE i18n (
    lang      TEXT NOT NULL CHECK(lang IN ('ru','en')),
    tablename TEXT NOT NULL,
    colname   TEXT NOT NULL,
    id        TEXT NOT NULL,              -- TEXT: у части справочников PK текстовый
    value     TEXT NOT NULL,
    dt        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S','now','localtime')),
    PRIMARY KEY (lang, tablename, colname, id)
);
CREATE INDEX ix_i18n_row ON i18n(tablename, colname, id);

CREATE TABLE fix_category (
    id     INTEGER PRIMARY KEY,
    name   TEXT NOT NULL UNIQUE,
    descr  TEXT,
    dt     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE fix_patterns (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    enginetype  TEXT NOT NULL REFERENCES engines(type),
    category_id INTEGER NOT NULL REFERENCES fix_category(id) ON DELETE RESTRICT,
    enabled     INTEGER NOT NULL DEFAULT 1,
    descr       TEXT,
    dt          TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(name, enginetype)
);

CREATE TABLE projfilelinks (
    file       TEXT NOT NULL REFERENCES projfiles(name) ON DELETE CASCADE,
    linkedfile TEXT NOT NULL REFERENCES projfiles(name) ON DELETE CASCADE,
    dt         TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (file, linkedfile)
);
CREATE INDEX ix_projfilelinks_target ON projfilelinks(linkedfile);

CREATE VIEW projfilelinks_full AS
SELECT f.module AS module, l.file AS file,
       g.module AS linkedmodule, l.linkedfile AS linkedfile, l.dt AS dt
FROM projfilelinks l
JOIN projfiles f ON f.name = l.file
JOIN projfiles g ON g.name = l.linkedfile;

-- i18n полиморфен, FK невозможен — сирот чистим триггерами
CREATE TRIGGER check_categories_i18n_del AFTER DELETE ON check_categories
BEGIN DELETE FROM i18n WHERE tablename='check_categories' AND id=CAST(OLD.id AS TEXT); END;

CREATE TRIGGER fix_category_i18n_del AFTER DELETE ON fix_category
BEGIN DELETE FROM i18n WHERE tablename='fix_category' AND id=CAST(OLD.id AS TEXT); END;

CREATE TRIGGER fix_patterns_i18n_del AFTER DELETE ON fix_patterns
BEGIN DELETE FROM i18n WHERE tablename='fix_patterns' AND id=CAST(OLD.id AS TEXT); END;

PRAGMA user_version = 25;
COMMIT;
PRAGMA foreign_keys = ON;
PRAGMA foreign_key_check;

