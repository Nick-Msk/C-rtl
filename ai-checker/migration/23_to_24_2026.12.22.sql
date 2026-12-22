ALTER TABLE params RENAME TO params_old;
-- Скопируй CREATE TABLE params из check.sql, замени modules на appmodules
CREATE TABLE params (
    module TEXT NOT NULL,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    default_value TEXT,
    descr TEXT NOT NULL DEFAULT '',
    is_del INTEGER NOT NULL DEFAULT 0,
    dt TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (module, name),
    FOREIGN KEY (module) REFERENCES appmodules(name)
);
INSERT INTO params SELECT * FROM params_old;
DROP TABLE params_old;

