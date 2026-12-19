SHELL := /bin/bash

PG_DIR    := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
PG_REPO   ?= https://github.com/postgres/postgres.git
PG_BRANCH ?= REL_19_STABLE

PG_PREFIX := $(PG_DIR)/dist
PG_BIN    := $(PG_PREFIX)/bin
PG_TMP    := $(PG_DIR)/tmp

PG_VAR    ?= $(PG_DIR)/var
PG_DATA   := $(PG_VAR)/pgdata
PG_SOCK   := $(PG_VAR)/pgsock
PG_LOG    := $(PG_VAR)/pg.log
PG_PORT   ?= 55432

NCPU      := $(shell nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 4)

PG_ENV    := env -u PGDATA -u PGHOST -u PGHOSTADDR -u PGPORT \
                 -u PGDATABASE -u PGUSER -u PGSERVICE -u PGSYSCONFDIR \
             PGHOST="$(PG_SOCK)" PGPORT="$(PG_PORT)" PGUSER=postgres

.DEFAULT_GOAL := help
.PHONY: db-install db-init db-ensure db-stop db-status db-psql db-dump db-clean help

db-install:  ## clone, build, run make check, install minimal dist/, remove tmp/
	@if [ -x "$(PG_BIN)/postgres" ]; then \
		echo "[embed-pg] already installed: $$("$(PG_BIN)/postgres" --version)"; \
		exit 0; \
	fi
	@rm -rf "$(PG_TMP)" "$(PG_PREFIX)"
	@mkdir -p "$(PG_TMP)"
	@echo "[embed-pg] cloning $(PG_BRANCH)..."
	@git clone --depth 1 --branch "$(PG_BRANCH)" "$(PG_REPO)" "$(PG_TMP)/src"
	@echo "[embed-pg] configuring & building (-j$(NCPU))..."
	@cd "$(PG_TMP)/src" && meson setup "$(PG_TMP)/build" \
		--prefix="$(PG_PREFIX)" \
		-Dicu=disabled \
		-Dreadline=disabled \
		-Dzlib=disabled \
		-Dldap=disabled \
		-Dpam=disabled \
		-Dssl=none >/dev/null
	@ninja -C "$(PG_TMP)/build" -j"$(NCPU)" >/dev/null
	@ninja -C "$(PG_TMP)/build" install >/dev/null
	@echo "[embed-pg] running regression tests..."
	@$(PG_ENV) meson test -C "$(PG_TMP)/build" --suite setup --suite regress

	@# Оставляем только нужные бинарники; чистим заголовки, доки и исходники
	@cd "$(PG_BIN)" && ls | grep -Ev '^(postgres|initdb|pg_ctl|psql|pg_dump|pg_restore)$$' | while IFS= read -r f; do rm -f "$$f"; done
	@rm -rf "$(PG_PREFIX)/include" "$(PG_PREFIX)/share/doc" "$(PG_PREFIX)/share/man"
	@rm -rf "$(PG_TMP)"
	@echo "[embed-pg] installed & verified: $$("$(PG_BIN)/postgres" --version) -> $(PG_PREFIX)"

db-init:  ## initialize isolated pgdata cluster (no TCP, Unix socket only)
	@test -x "$(PG_BIN)/initdb" || { echo "ERROR: run 'make db-install' first"; exit 1; }
	@mkdir -p "$(PG_SOCK)"
	@if [ -f "$(PG_DATA)/PG_VERSION" ]; then \
		echo "[embed-pg] already initialized: $(PG_DATA)"; \
		exit 0; \
	fi; \
	$(PG_ENV) "$(PG_BIN)/initdb" -D "$(PG_DATA)" -U postgres \
		--auth=trust --no-locale --encoding=UTF8 >/dev/null; \
	{ \
		echo ""; \
		echo "# ── embedded profile ──"; \
		echo "listen_addresses = ''"; \
		echo "port = $(PG_PORT)"; \
		echo "unix_socket_directories = '$(PG_SOCK)'"; \
		echo "shared_buffers = 16MB"; \
		echo "work_mem = 4MB"; \
		echo "maintenance_work_mem = 16MB"; \
		echo "max_connections = 10"; \
		echo "max_worker_processes = 1"; \
		echo "max_parallel_workers = 0"; \
		echo "max_logical_replication_workers = 0"; \
		echo "autovacuum = on"; \
		echo "autovacuum_max_workers = 1"; \
		echo "logging_collector = off"; \
	} >> "$(PG_DATA)/postgresql.conf"; \
	echo "[embed-pg] initialized cluster in $(PG_DATA) (port=$(PG_PORT))"

db-ensure: db-init  ## ensure embedded PostgreSQL is running
	@$(PG_ENV) "$(PG_BIN)/pg_ctl" -D "$(PG_DATA)" status >/dev/null 2>&1 || \
		$(PG_ENV) "$(PG_BIN)/pg_ctl" -D "$(PG_DATA)" -l "$(PG_LOG)" -w start

db-stop:  ## gracefully stop embedded PostgreSQL
	@if [ -f "$(PG_DATA)/postmaster.pid" ]; then \
		$(PG_ENV) "$(PG_BIN)/pg_ctl" -D "$(PG_DATA)" -m fast -w stop; \
	else \
		echo "[embed-pg] not running"; \
	fi

db-status:  ## check server status
	@$(PG_ENV) "$(PG_BIN)/pg_ctl" -D "$(PG_DATA)" status

db-psql: db-ensure  ## open interactive psql (DB=<name>, default postgres)
	@$(PG_ENV) "$(PG_BIN)/psql" -d "$(or $(DB),postgres)"

db-dump: db-ensure  ## dump database: make db-dump DB=<name> OUT=<file.dump>
	@test -n "$(DB)" -a -n "$(OUT)" || { echo "usage: make db-dump DB=<name> OUT=<file.dump>"; exit 1; }
	@$(PG_ENV) "$(PG_BIN)/pg_dump" -Fc -d "$(DB)" -f "$(OUT)"

db-clean: db-stop  ## wipe var/ data directory (keeps compiled dist/)
	@rm -rf "$(PG_VAR)"
	@echo "[embed-pg] removed $(PG_VAR)"


help:  ## show available targets
	@echo "embed-pg — self-contained embedded PostgreSQL"
	@echo ""
	@grep -hE '^[a-zA-Z0-9_-]+:.*##' $(MAKEFILE_LIST) | \
	    sed 's/:.*## /\t/' | sort -u | \
	    awk -F'\t' '{printf "  make %-18s %s\n", $$1, $$2}'

