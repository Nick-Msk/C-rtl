# mk/db.mk — встроенный PostgreSQL (embed-pg): сборка, кластер, сервер, клиенты.
# Инфраструктура инструмента: один сервер, DB= выбирает базу внутри него.
# Все knobs категории свои — их больше никто не потребляет.
EMBED_PG_DIR ?= $(AI_RUNS_DIR)/embed-pg		## PostgreSQL: embed-pg harness directory
PG_VAR       ?= $(AI_RUNS_DIR)/embed-pg/var	## PostgreSQL data & socket directory
PG_SOCK       = $(PG_VAR)/pgsock			## PostgreSQL unix sock
PG_LIB        = $(EMBED_PG_DIR)/dist/lib	## PostgreSQL shared libs
PG_PORT      ?= 55432			##  PostgreSQL TCP port (not used, just for shm)
DB           ?=	postgres		##  target database name (default: postgres)

EMBED_PG_RUN = $(MAKE) -C "$(EMBED_PG_DIR)" PG_VAR="$(PG_VAR)" PG_PORT="$(PG_PORT)"

# раскрывается В ПАРСЕ в строках-рецептах ниже → define выше целей
define require_embed_pg
@test -f "$(EMBED_PG_DIR)/Makefile" || { \
  echo "ERROR: embed-pg harness not found: $(EMBED_PG_DIR)"; \
  echo "       укажи EMBED_PG_DIR=<dir> (в нём должен быть Makefile)"; \
  exit 1; \
}
endef

.PHONY: ai-db-install ai-db-init ai-db-ensure ai-db-stop ai-db-drop \
        ai-db-psql ai-db-pgcli
ai-db-install:  ## build embedded PostgreSQL into embed-pg/dist
	$(require_embed_pg)
	@$(EMBED_PG_RUN) db-install

ai-db-init:     ## init embedded PostgreSQL data cluster
	$(require_embed_pg)
	@$(EMBED_PG_RUN) db-init

ai-db-ensure:   ## start embedded PostgreSQL if not running
	$(require_embed_pg)
	@$(EMBED_PG_RUN) db-ensure

ai-db-stop:     ## stop embedded PostgreSQL
	$(require_embed_pg)
	@$(EMBED_PG_RUN) db-stop

ai-db-drop:     ## stop server and wipe runsdata/embed-pg
	$(require_embed_pg)
	@$(EMBED_PG_RUN) db-drop

ai-db-psql:     ## open psql shell in embedded PostgreSQL (DB=<name>)
	$(require_embed_pg)
	@$(EMBED_PG_RUN) db-psql DB=$(DB)

ai-db-pgcli: ai-db-ensure  ## open pgcli in embedded PostgreSQL (DB=<name>)
	@env -u PGDATA -u PGHOST -u PGHOSTADDR -u PGPORT \
	  -u PGDATABASE -u PGUSER -u PGSERVICE -u PGSYSCONFDIR \
	  DYLD_FALLBACK_LIBRARY_PATH="$(PG_LIB):$$DYLD_FALLBACK_LIBRARY_PATH" \
	  LD_LIBRARY_PATH="$(PG_LIB):$$LD_LIBRARY_PATH" \
	  uv run pgcli -h "$(PG_SOCK)" -p "$(PG_PORT)" -U postgres -d "$(or $(DB),postgres)"

