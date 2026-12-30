# mk/merge.mk — вливание fix-веток (src/merge.py): merge / reconcile.
# Knobs категории: KEEP. DRY_RUN остаётся в корне: его потребляют
# ещё git.mk (ai-clean) и tracker.mk (ai-push) — правило «≥2 категорий».
# ПОРЯДОК ПРАВИЛ НЕ МЕНЯТЬ: ai-merge-sync-% обязан оставаться специфичнее
# ai-merge-%, иначе 'ai-merge-sync-common' уйдёт в '--module sync-common'.

KEEP ?= ## keep the fix branch after merge (default: delete)

AI_MERGE_ARGS = $(if $(call ai-true,$(DRY_RUN)),--dry-run,) \
                $(if $(call ai-true,$(KEEP)),--keep,) \
                $(if $(FIXLIST),--only "$(FIXLIST)",)

ai-merge:  ## merge fixed branches, all modules
	@$(AI_RUN) src/merge.py --all $(AI_MERGE_ARGS)

ai-merge-sync:  ## reconcile only, every module (never git merge)
	@$(AI_RUN) src/merge.py --all --sync-only $(AI_MERGE_ARGS)

ai-merge-sync-%:  ## reconcile only, one module
	@$(AI_RUN) src/merge.py --module $* --sync-only $(AI_MERGE_ARGS)

ai-merge-%:  ## merge fixed issues of one module (FIXLIST optional)
	@$(AI_RUN) src/merge.py --module $* $(AI_MERGE_ARGS)

