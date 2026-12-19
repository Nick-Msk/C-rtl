# embed-pg

A self-contained, isolated embedded PostgreSQL component (defaulting to `REL_19_STABLE`) for local tools and CLI utilities. Built from official sources into a local `dist/` directory, it operates strictly over a Unix domain socket without opening TCP ports or interfering with any system-wide PostgreSQL installation.

## Features

* **Complete isolation:** unsets all `PG*` environment variables (`PGDATA`, `PGHOST`, `PGPORT`, `PGUSER`, etc.) on every invocation and listens exclusively on a Unix socket (`listen_addresses = ''`) using a dedicated port number (default `55432`) to avoid `SysV IPC` shared memory collisions on macOS.
* **Minimal footprint:** compiled via `meson`/`ninja` with optional dependencies disabled (`icu`, `zlib`, `ldap`, `pam`, `ssl`), keeping only `postgres`, `initdb`, `pg_ctl`, `psql`, `pg_dump`, and `pg_restore` in `dist/bin`.
* **Built-in verification:** automatically runs the official PostgreSQL regression test suite (`pg_regress`) during `db-install`.
* **Lightweight memory profile:** tuned for minimal RAM usage (`shared_buffers = 16MB`, `work_mem = 4MB`, `max_connections = 10`).

## Build Requirements (`db-install`)

* `git`, C compiler (`clang` / `gcc`), `perl`, `bison`, `flex`
* `meson` and `ninja`

## Quick Start

```bash
# 1. Clone REL_19_STABLE, build, run regression tests, and install into dist/
make db-install

# 2. Initialize the data cluster and start the background server
make db-ensure

# 3. Check server status or open an interactive psql shell
make db-status
make db-psql DB=postgres

# 4. Stop the server (cluster data is preserved)
make db-stop
```

## Integration in Another Project (via External Makefile)

The component is decoupled from any specific repository and configured via `PG_VAR` (directory holding `pgdata/`, `pgsock/`, `pg.log`) and `PG_PORT`:

```makefile
EMBED_PG_DIR = $(PROJECT_DIR)/embed-pg
PG_VAR       = $(PROJECT_DIR)/runsdata/embed-pg
PG_SOCK      = $(PG_VAR)/pgsock
PG_LIB       = $(EMBED_PG_DIR)/dist/lib
PG_PORT      = 55432

EMBED_PG_RUN = $(MAKE) -C "$(EMBED_PG_DIR)" PG_VAR="$(PG_VAR)" PG_PORT="$(PG_PORT)"

db-ensure:
	@$(EMBED_PG_RUN) db-ensure

db-stop:
	@$(EMBED_PG_RUN) db-stop

db-psql:
	@$(EMBED_PG_RUN) db-psql DB=$(DB)
```

### Connecting from Python (`psycopg` v3)

```python
import ctypes
from pathlib import Path

# Preload the local libpq from embed-pg before importing psycopg
libpq = Path("embed-pg/dist/lib/libpq.5.dylib")  # on Linux: libpq.so.5
if libpq.is_file():
    ctypes.CDLL(str(libpq))

import psycopg

with psycopg.connect(
    dbname="postgres",
    user="postgres",
    host="/abs/path/to/runsdata/embed-pg/pgsock",
    port=55432,
) as conn:
    print(conn.execute("SELECT version()").fetchone())
```

## Makefile Targets

| Target | Description |
| --- | --- |
| `make help` | Show available targets |
| `make db-install` | Clone, build, test, and install minimal binaries into `dist/` |
| `make db-init` | Initialize `pgdata` cluster with the Unix-socket profile |
| `make db-ensure` | Initialize (if needed) and start the background server |
| `make db-status` | Check the status of the `postgres` daemon |
| `make db-stop` | Gracefully stop the server (`-m fast`) |
| `make db-psql DB=<name>` | Open an interactive `psql` session |
| `make db-dump DB=<name> OUT=<file>` | Create a custom-format archive dump via `pg_dump -Fc` |
| `make db-drop` | Stop the server and remove the entire `PG_VAR` cluster directory |

