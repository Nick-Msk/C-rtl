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
FIXLIST ?=  DRY_RUN ?=  FORCE ?=  ENGINE ?=  MODEL ?=
MODULE ?=   NAME ?=     ACTOR ?=  STATUS ?=  NEW_STATUS ?=  ENABLED ?=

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

include $(AI_CHECKER_DIR)/mk/check.mk
include $(AI_CHECKER_DIR)/mk/fix.mk
include $(AI_CHECKER_DIR)/mk/merge.mk
include $(AI_CHECKER_DIR)/mk/status.mk
# include $(AI_CHECKER_DIR)/mk/decide.mk
# include $(AI_CHECKER_DIR)/mk/config.mk
# include $(AI_CHECKER_DIR)/mk/git.mk
# include $(AI_CHECKER_DIR)/mk/tracker.mk
# include $(AI_CHECKER_DIR)/mk/proj.mk
# include $(AI_CHECKER_DIR)/mk/ast.mk
# include $(AI_CHECKER_DIR)/mk/doxy.mk
# include $(AI_CHECKER_DIR)/mk/db.mk
# include $(AI_CHECKER_DIR)/mk/test.mk
# include $(AI_CHECKER_DIR)/mk/misc.mk

.PHONY: ai-help _ai_targets

.PHONY: ai-help _ai_targets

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
	@echo "  LMSTUDIO_URL=... QWEN_MODEL=..."

# Machine-readable target list for shell completion.
# Concrete ai-* targets + per-project expansion. Projects come from
# lock.<name> files (new architecture) or known_projects() in check.db
# (legacy, no lock file).
_ai_targets:
	@grep -hE '^ai-[a-zA-Z0-9_-]+:' $(MAKEFILE_LIST) | \
	    sed 's/:.*//' | sort -u | grep -v '^_'
	@projs=""; \
	for lf in $(AI_CHECKER_DIR)/runsdata/lock.*; \
	do \
	  [ -f "$$lf" ] && projs="$$projs $$(basename $$lf | sed 's/^lock\.current\.//; s/^lock\.//')"; \
	done; \
	projs=$$(echo $$projs | tr ' ' '\n' | sort -u); \
	 if [ -z "$$projs" ]; then \
	   projs=$$(cd "$(AI_CHECKER_DIR)" && PYTHONPATH=src \
	     uv run python -c \
	     "import db; print(' '.join(db.known_projects()))" \
	     2>/dev/null); \
	 fi; \
	 for p in $$projs; do \
	   for t in ai-check ai-check-notest ai-check-reset ai-fix \
	            ai-fix-commit ai-status ai-del-branches; do \
	     echo "$$t-$$p"; \
	   done; \
	 done
