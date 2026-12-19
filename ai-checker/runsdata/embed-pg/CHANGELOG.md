# Changelog

All notable changes to `embed-pg` will be documented in this file.

## - 2026-12-19

### Added
* Standalone `Makefile` with auto-generated `help` target (`make help`).
* `db-install`: shallow clone of PostgreSQL (`REL_19_STABLE`), minimal `meson`/`ninja` build (`--without-icu/zlib/ldap/pam/ssl`), mandatory regression test suite (`pg_regress`), and stripped installation (`postgres`, `initdb`, `pg_ctl`, `psql`, `pg_dump`, `pg_restore`) into `dist/`.
* `db-init` / `db-ensure`: isolated cluster initialization and background startup strictly over Unix domain socket (`listen_addresses = ''`, default port `55432`) with sanitized `PG*` environment variables and low-memory profile (`shared_buffers = 16MB`, `work_mem = 4MB`, `max_connections = 10`).
* `db-stop`, `db-status`, `db-psql`, `db-dump`, and `db-drop` targets for full lifecycle management.
* `.gitignore`, `README.md`, and `README.en.md`.

