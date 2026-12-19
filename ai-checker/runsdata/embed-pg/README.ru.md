# embed-pg

Автономный, изолированный компонент встраиваемого PostgreSQL (по умолчанию `REL_19_STABLE`) для локальных инструментов и CLI-утилит. Собирается из официальных исходников в локальную директорию `dist/` и работает строго через Unix-сокет без открытия TCP-портов и вмешательства в системный PostgreSQL.

## Особенности

* **Полная изоляция:** при каждом запуске обнуляет системные переменные `PG*` (`PGDATA`, `PGHOST`, `PGPORT`, `PGUSER` и др.) и слушает только Unix-сокет (`listen_addresses = ''`) на выделенном номере порта (по умолчанию `55432`), избегая конфликтов `SysV IPC` shared memory на macOS.
* **Минимальный размер:** собирается через `meson`/`ninja` с отключением лишних зависимостей (`icu`, `zlib`, `ldap`, `pam`, `ssl`), в `dist/bin` остаются только `postgres`, `initdb`, `pg_ctl`, `psql`, `pg_dump` и `pg_restore`.
* **Встроенная самопроверка:** при сборке (`db-install`) автоматически прогоняет штатные регрессионные тесты PostgreSQL (`pg_regress`).
* **Лёгкий профиль памяти:** настроен на минимальное потребление RAM (`shared_buffers = 16MB`, `work_mem = 4MB`, `max_connections = 10`).

## Требования для сборки (`db-install`)

* `git`, компилятор C (`clang` / `gcc`), `perl`, `bison`, `flex`
* `meson` и `ninja`

## Быстрый старт

```bash
# 1. Скачать исходники REL_19_STABLE, собрать, прогнать тесты и установить в dist/
make db-install

# 2. Инициализировать кластер и запустить фоновый сервер
make db-ensure

# 3. Проверить статус или открыть интерактивный psql
make db-status
make db-psql DB=postgres

# 4. Остановить сервер (данные сохраняются)
make db-stop
```

## Использование в другом проекте (через внешний Makefile)

Компонент не привязан к конкретному репозиторию и настраивается через переменные `PG_VAR` (каталог с `pgdata/`, `pgsock/`, `pg.log`) и `PG_PORT`:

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

### Подключение из Python (`psycopg` v3)

```python
import ctypes
from pathlib import Path

# Подгружаем локальную libpq из embed-pg до импорта psycopg
libpq = Path("embed-pg/dist/lib/libpq.5.dylib")  # для Linux: libpq.so.5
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

## Все цели `Makefile`

| Цель | Описание |
| --- | --- |
| `make help` | Показать список доступных целей |
| `make db-install` | Склонировать, собрать, протестировать и установить в `dist/` |
| `make db-init` | Инициализировать кластер `pgdata` с профилем Unix-сокета |
| `make db-ensure` | Инициализировать (если нужно) и запустить сервер |
| `make db-status` | Проверить состояние фонового процесса `postgres` |
| `make db-stop` | Корректно остановить сервер (`-m fast`) |
| `make db-psql DB=<name>` | Открыть интерактивную консоль `psql` |
| `make db-dump DB=<name> OUT=<file>` | Снять бинарный дамп базы через `pg_dump -Fc` |
| `make db-drop` | Остановить сервер и полностью удалить каталог кластера `PG_VAR` |


