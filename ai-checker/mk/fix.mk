# mk/fix.mk — fix-пайплайн (src/fix.py): classify / propose / commit / force.
# Knobs категории — лимиты и флаги фиксера. FIXLIST и AI_RUN приходят из
# корня: FIXLIST потребляют ещё decide.mk и status.mk.
# ПОРЯДОК ПРАВИЛ НЕ МЕНЯТЬ: ai-fix-commit-% / ai-fix-propose-% обязаны
# оставаться специфичнее ai-fix-%, иначе 'ai-fix-commit-common' уйдёт
# в '--module commit-common'.
AI_FIX_LIMIT     ?=	## max findings per run (default: params fix.default_limit)
AI_FIX_REFETCH   ?=	## ignore cached proposal and re-query LLM (1)
AI_FIX_REPROCESS ?=	## revisit already processed findings (1)
AI_FIX_CONFIRM   ?=	## pause for [Y/n] confirmation before LLM call (1)

AI_FIX_BASE   = $(if $(FIXLIST),--only "$(FIXLIST)",) \
                $(if $(AI_FIX_LIMIT),--limit $(AI_FIX_LIMIT),) \
                $(if $(call ai-true,$(AI_FIX_REFETCH)),--refetch,) \
                $(if $(call ai-true,$(AI_FIX_REPROCESS)),--reprocess,) \
                $(if $(call ai-true,$(AI_FIX_CONFIRM)),--confirm,)
AI_FIX_ARGS   = $(AI_FIX_BASE)
AI_FIX_COMMIT = $(AI_FIX_BASE) --apply

ai-fix:  ## dry-run: propose local fixes, all modules
	@$(AI_RUN) src/fix.py --all $(AI_FIX_ARGS)

ai-fix-%:  ## dry-run, one module
	@$(AI_RUN) src/fix.py --module $* $(AI_FIX_ARGS)

ai-fix-commit:  ## apply + one branch per fix, all modules
	@$(AI_RUN) src/fix.py --all $(AI_FIX_COMMIT)

ai-fix-commit-%:  ## apply + commit, one module
	@$(AI_RUN) src/fix.py --module $* $(AI_FIX_COMMIT)

ai-fix-propose:  ## force-patch analyze-by-dev/no-action, all modules
	@test -n "$(FIXLIST)" || { \
	  echo "ERROR: FIXLIST is required for ai-fix-propose"; \
	  echo "usage: make ai-fix-propose FIXLIST=<runid>/<chunk>/<local>"; \
	  echo "       (see 'make ai-status-<proj>' for eligible keys)"; \
	  exit 1; \
	}
	@$(AI_RUN) src/fix.py --all --propose $(AI_FIX_ARGS)

ai-fix-propose-%:  ## dry-run force-patch for one module
	@test -n "$(FIXLIST)" || { \
	  echo "ERROR: FIXLIST is required for ai-fix-propose-$*"; \
	  echo "usage: make ai-fix-propose-$* FIXLIST=<runid>/<chunk>/<local>"; \
	  echo "       (see 'make ai-status-$*' for eligible keys)"; \
	  exit 1; \
	}
	@$(AI_RUN) src/fix.py --module $* --propose $(AI_FIX_ARGS)

ai-fix-propose-commit-%:  ## force-patch + commit for one module
	@test -n "$(FIXLIST)" || { \
	  echo "ERROR: FIXLIST is required for ai-fix-propose-commit-$*"; \
	  echo "usage: make ai-fix-propose-commit-$* FIXLIST=<runid>/<chunk>/<local>"; \
	  exit 1; \
	}
	@$(AI_RUN) src/fix.py --module $* --propose --apply $(AI_FIX_ARGS)

ai-fix-forcepropose:  ## force-propose every module (analyze-by-dev + no-action)
	@$(AI_RUN) src/fix.py --all --propose --force-propose $(AI_FIX_ARGS)

ai-fix-forcepropose-%:  ## force-propose one module (analyze-by-dev + no-action)
	@$(AI_RUN) src/fix.py --module $* --propose --force-propose $(AI_FIX_ARGS)

