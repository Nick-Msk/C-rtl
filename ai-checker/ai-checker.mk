_AI_MK := $(lastword $(MAKEFILE_LIST))
AI_CHECKER_DIR    ?= $(abspath $(dir $(_AI_MK)))
AI_CHECKER_ROOT   ?= $(CURDIR)
AI_CHECKER_PROJECTS ?=
AI_RUN = cd "$(AI_CHECKER_DIR)" && \
	AI_CHECKER_ROOT="$(AI_CHECKER_ROOT)" \
	AI_CHECKER_PROJECTS="$(AI_CHECKER_PROJECTS)" \
	PYTHONPATH="$(AI_CHECKER_DIR)/src" \
	uv run python

# knobs, используемые ДВУМЯ и более категориями — поэтому global:
FIXLIST ?=  
DRY_RUN ?=  
FORCE ?=  
ENGINE ?=  
MODEL ?=
MODULE ?=   
NAME ?=     
ACTOR ?=  
STATUS ?=  
NEW_STATUS ?=  
ENABLED ?=

# ── GLOBAL: реестр прикреплений (lock.*) и шаблон check.db ────────
PROJPATH ?=
PROJNAME ?=
PROJECT  ?=
CONFIG   ?=

.PHONY: ai-global-init ai-global-attach ai-global-list ai-global-delete \
        ai-global-recreatedb ai-global-use ai-global-detach ai-global-apply \
        ai-proj-use ai-proj-detach ai-proj-reset ai-projapply
ai-global-init:       ## create project: dirs + DB + empty lock (PROJNAME=)
	@$(AI_RUN) src/proj.py init "$(PROJNAME)"
ai-global-attach:     ## init + point lock at PROJPATH + current + scan
	@$(AI_RUN) src/proj.py attach "$(PROJPATH)" "$(PROJNAME)"
ai-global-list:       ## all attached projects, current marked
	@$(AI_RUN) src/proj.py list-all
ai-global-delete:     ## wipe project dirs + DB + lock (PROJNAME=)
	@$(AI_RUN) src/proj.py delete "$(PROJNAME)"
ai-global-recreatedb: ## rebuild template check.db from check.sql (+ CONFIG=)
	@$(AI_RUN) src/proj.py recreatedb $(if $(CONFIG),"$(abspath $(CONFIG))",)
ai-global-use:  ## switch current attachment (PROJNAME=; verifies DB↔repo, FORCE=1 overrides)
	@$(AI_RUN) src/proj.py use "$(PROJNAME)" $(if $(call ai-true,$(FORCE)),--force,)
ai-global-detach:     ## drop attachment (PROJNAME=, empty = current); DB kept
	@$(AI_RUN) src/proj.py detach "$(PROJNAME)"
ai-global-apply:      ## carry template into project DBs (PROJECT=, empty=all)
	@$(AI_RUN) src/projapply.py $(if $(PROJECT),--project $(PROJECT),)

LLM_API_URL ?=

ai-global-models:  ## list models loaded by the LLM server
	@cd "$(AI_CHECKER_DIR)" && LLM_API_URL="$(LLM_API_URL)" \
	  uv run python src/check.py --models

# РАСШИРЯЕТСЯ В ПАРСЕ: строка $(require_actor) в mk/config.mk не рецепт,
# поэтому define обязан стоять ВЫШЕ include.
define require_actor
@test -n "$(ACTOR)" || { \
  echo "ERROR: ACTOR is required for $@"; \
  echo "usage: make $@ ACTOR=<name> [STATUS=<src> NEW_STATUS=<dst>]"; \
  echo "       actors/transitions: make ai-config-transitions"; \
  exit 1; \
}
endef

# ── булева истинность для всех knobs (единственное определение) ──
# 1/true/yes/on/y в любом обычном регистре = истина.
# Пусто, 0/false/no/off и всё прочее = ложь.
AI_TRUE_WORDS := 1 true True TRUE yes Yes YES on On ON y Y
ai-true = $(filter $(AI_TRUE_WORDS),$(strip $(1)))

include $(AI_CHECKER_DIR)/mk/check.mk
include $(AI_CHECKER_DIR)/mk/fix.mk
include $(AI_CHECKER_DIR)/mk/merge.mk
include $(AI_CHECKER_DIR)/mk/status.mk
include $(AI_CHECKER_DIR)/mk/decide.mk
include $(AI_CHECKER_DIR)/mk/config.mk
include $(AI_CHECKER_DIR)/mk/git.mk
include $(AI_CHECKER_DIR)/mk/tracker.mk
include $(AI_CHECKER_DIR)/mk/proj.mk
include $(AI_CHECKER_DIR)/mk/ast.mk
include $(AI_CHECKER_DIR)/mk/doxy.mk
include $(AI_CHECKER_DIR)/mk/db.mk
include $(AI_CHECKER_DIR)/mk/test.mk
include $(AI_CHECKER_DIR)/mk/misc.mk

.PHONY: ai-help _ai_targets _ai_knobs_for

ai-help:  ## full AI help (knobs, examples, env vars)
	@echo "ai-checker — AI review / fix / status pipeline"
	@echo ""
	@grep -hE '^ai-[a-zA-Z0-9_-]+:.*##' $(MAKEFILE_LIST) | \
	    sed 's/:.*## /\t/' | sort -u | \
	    awk -F'\t' '{gsub(/%/,"<n>",$$1); printf "  make %-28s %s\n",$$1,$$2}'
	@echo ""
	@echo "Knobs:"
	@echo "  FIXLIST=\"1/1, 1/7\"       only these findings"
	@echo "  AI_FIX_LIMIT=N           cap (default 50)"
	@echo "  AI_FIX_REFETCH=1         ignore cached proposal"
	@echo "  AI_FIX_REPROCESS=1       revisit terminal statuses"
	@echo "  AI_STATUS_ARGS='--status fixed --list'"
	@echo "  AI_CONFIG_ARGS=--long"
	@echo "  FORCE=1 DRY_RUN=1        (ai-del-branches)"
	@echo "  LLM_API_URL=...          env-override для params llm.url"
	@echo "  PROJNAME=<name>          ai-global-init/attach/use/delete"
	@echo "  FORCE=1                  ai-global-use: switch despite DB/repo drift"
	@echo "  example: make ai-global-use PROJNAME=prj1"

# Machine-readable target list for shell completion.
# Concrete ai-* targets + per-project expansion. 
_ai_targets:
	@grep -hE '^ai-[a-zA-Z0-9_-]+:' $(MAKEFILE_LIST) | sed 's/:.*//' | sort -u
	@stems=$$(grep -hE '^ai-[a-zA-Z0-9_-]+-%:' $(MAKEFILE_LIST) \
	          | sed 's/-%:.*//' | sort -u | grep -v '^ai-proj-split$$'); \
	 mods=$$(cd "$(AI_CHECKER_DIR)" && PYTHONPATH=src uv run python -c \
	   "import db; print(' '.join(m['name'] for m in db.proj_modules() \
	                              if m['name'] != '.'))" 2>/dev/null); \
	 for m in $$mods; do for t in $$stems; do echo "$$t-$$m"; done; done
	 
_ai_knobs:
	@grep -hE '^[A-Z][A-Z0-9_]*[[:space:]]*\?=' $(MAKEFILE_LIST) \
	  | sed 's/[[:space:]]*\?=.*//' | sort -u | awk '{print $$1 "="}'

_ai_knobs_for:
	@$(AI_RUN) src/completion.py "$(TARGET)"
	