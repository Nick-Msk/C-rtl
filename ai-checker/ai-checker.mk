_AI_MK := $(lastword $(MAKEFILE_LIST))
AI_CHECKER_DIR    ?= $(abspath $(dir $(_AI_MK)))
AI_CHECKER_ROOT   ?= $(CURDIR)
AI_CHECKER_PROJECTS ?=
AI_RUN = cd "$(AI_CHECKER_DIR)" && \
	AI_CHECKER_ROOT="$(AI_CHECKER_ROOT)" \
	AI_CHECKER_PROJECTS="$(AI_CHECKER_PROJECTS)" \
	PYTHONPATH="$(AI_CHECKER_DIR)/src" \
	uv run python

AI_RUNS_DIR  ?= $(AI_CHECKER_DIR)/runsdata

# knobs, используемые ДВУМЯ и более категориями — поэтому global:
FIXLIST    ?=  ## finding keys, e.g. '1/1, 1/3-5', '1/*' or '*'
DRY_RUN    ?=  ## preview actions without applying changes (1)
FORCE      ?=  ## force action / override safety & drift checks (1)
ENGINE     ?=  ## review engine: chunk (default) | ast_libclang
MODEL      ?=  ## override LLM model name
MODULE     ?=  ## target module name (default: '.' or all)
NAME       ?=  ## parameter or entity name
ACTOR      ?=  ## workflow actor (reviewer, fixer, dev, etc.)
STATUS     ?=  ## current finding status filter
NEW_STATUS ?=  ## destination status for transition
ENABLED    ?=  ## enable (1/y) or disable (0/n) rule/transition
VERS       ?=  ## target schema version for ai-global-promote (default: latest)


# ── GLOBAL: реестр прикреплений (lock.*) и шаблон check.db ────────
PROJPATH   ?=  ## path to target repository (for ai-global-attach)
PROJNAME   ?=  ## project attachment name (e.g. prj1, ngutils)
CONFIG     ?=  ## path to SQL config dump (for ai-global-recreatedb)
LLM_API_URL ?= ## override LLM endpoint URL (e.g. http://127.0.0.1:8000)
GLOBAL 	   ?=  ## target template check.db instead of current project (1)

.PHONY: ai-global-init ai-global-attach ai-global-list ai-global-delete \
        ai-global-recreatedb ai-global-promote \
		ai-global-use ai-global-detach ai-global-apply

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
ai-global-apply:      ## carry template into project DBs (PROJNAME=, empty=all)
	@$(AI_RUN) src/projapply.py $(if $(PROJNAME),--project $(PROJNAME),)
ai-global-models:  ## list models loaded by the LLM server
	@LLM_API_URL="$(LLM_API_URL)" $(AI_RUN) src/check.py --models

ai-global-promote:    ## promote DB schema via migration/*.py (GLOBAL=1, PROJNAME=, VERS=)
	@$(AI_RUN) src/autopromote.py \
	  $(if $(call ai-true,$(GLOBAL)),--init,$(if $(PROJNAME),--db "$(PROJNAME)",--all)) \
	  $(if $(VERS),--vers $(VERS),)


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

.PHONY: ai-help ai-help-all _ai_targets _ai_knobs_for

ai-help:  ## compact help: core targets + categories (use 'make ai-<cat>-help')
	@echo "ai-checker — AI review / fix / status pipeline"
	@echo ""
	@echo "Core & global targets:"
	@grep -hE '^(ai-global-|ai-help|ai-install|ai-arch|install-completion)[a-zA-Z0-9_-]*:.*##' \
	    "$(_AI_MK)" "$(AI_CHECKER_DIR)/mk/misc.mk" | \
	    sed 's/:.*## /\t/' | sort -u | \
	    awk -F'\t' '{printf "  make %-26s %s\n",$$1,$$2}'
	@echo ""
	@echo "Categories (run 'make ai-<category>-help' for targets & knobs):"
	@for f in "$(AI_CHECKER_DIR)"/mk/*.mk; do \
	    cat=$$(basename "$$f" .mk); \
	    [ "$$cat" = "misc" ] && continue; \
	    desc=$$(head -n 1 "$$f" | sed -E 's/^#[[:space:]]*mk\/[a-z]+\.mk[[:space:]]*—[[:space:]]*//; s/^#[[:space:]]*//'); \
	    printf "  make ai-%-18s %s\n" "$$cat-help" "$$desc"; \
	done
	@echo ""
	@echo "Full flat list: make ai-help-all"

ai-help-all:  ## full flat list of all targets
	@grep -hE '^ai-[a-zA-Z0-9_-]+:.*##' $(MAKEFILE_LIST) | \
	    sed 's/:.*## /\t/' | sort -u | \
	    awk -F'\t' '{gsub(/%/,"<n>",$$1); printf "  make %-28s %s\n",$$1,$$2}'

AI_CATEGORIES   := $(basename $(notdir $(wildcard $(AI_CHECKER_DIR)/mk/*.mk)))
AI_HELP_TARGETS := $(addprefix ai-,$(addsuffix -help,$(AI_CATEGORIES)))
.PHONY: $(AI_HELP_TARGETS)

$(AI_HELP_TARGETS): ai-%-help:  ## detailed help for category (e.g. make ai-check-help, ai-fix-help)
	@mkfile="$(AI_CHECKER_DIR)/mk/$*.mk"; \
	if [ ! -f "$$mkfile" ]; then \
	    echo "Unknown category '$*'. Available:"; \
	    ls "$(AI_CHECKER_DIR)/mk/" | sed 's/\.mk$$/  (make ai-&-help)/'; \
	    exit 1; \
	fi; \
	echo "Category: $*"; \
	head -n 3 "$$mkfile" | grep '^#' | sed 's/^#[[:space:]]*/  /'; \
	echo ""; \
	echo "Targets:"; \
	grep -hE '^ai-[a-zA-Z0-9_%-]+:.*##' "$$mkfile" | \
	    sed 's/:.*## /\t/' | \
	    awk -F'\t' '{gsub(/%/,"<module>",$$1); printf "  make %-28s %s\n",$$1,$$2}'; \
	echo ""; \
	echo "Knobs:"; \
	tgts=$$(grep -hE '^ai-[a-zA-Z0-9_-]+:' "$$mkfile" | sed 's/:.*//'); \
	$(AI_RUN) scripts/completion.py describe $$tgts

# Machine-readable target list for shell completion.
# Concrete ai-* targets + per-project expansion. 
_ai_targets:
	@grep -hE '^ai-[a-zA-Z0-9_-]+:' $(MAKEFILE_LIST) | sed 's/:.*//' | sort -u
	@stems=$$(grep -hE '^ai-[a-zA-Z0-9_-]+-%:' $(MAKEFILE_LIST) \
	          | sed 's/-%:.*//' | sort -u | grep -v '^ai-proj-split$$'); \
	 mods=$$(cd "$(AI_CHECKER_DIR)" && PYTHONPATH=src uv run --quiet python src/proj.py list-modules 2>/dev/null); \
	 for m in $$mods; do for t in $$stems; do echo "$$t-$$m"; done; done

_ai_knobs_for:
	@$(AI_RUN) scripts/completion.py knobs "$(TARGET)"

install: ai-install
