# mk/merge.mk — вливание fix-веток (src/merge.py): merge / reconcile.
# Knobs категории: KEEP, KEY. DRY_RUN остаётся в корне: его потребляют
# ещё git.mk (ai-clean) и tracker.mk (ai-push) — правило «≥2 категорий».
# ПОРЯДОК ПРАВИЛ НЕ МЕНЯТЬ: ai-merge-sync-% обязан оставаться специфичнее
# ai-merge-%, иначе 'ai-merge-sync-common' уйдёт в '--project sync-common'.
KEEP ?=
KEY  ?=
AI_MERGE_ARGS = $(if $(call ai-true,$(DRY_RUN)),--dry-run,) $(if $(KEEP),--keep,) \
                $(if $(KEY),--key "$(KEY)",) \
		$(if $(FIXLIST),--only "$(FIXLIST)",)

ai-merge:  ## merge fixed branches, all projects
	@$(AI_RUN) src/merge.py --all $(AI_MERGE_ARGS)

ai-merge-sync:  ## reconcile only, every project (never git merge)
	@$(AI_RUN) src/merge.py --all --sync-only $(AI_MERGE_ARGS)

ai-merge-sync-%:  ## reconcile only, one project
	@$(AI_RUN) src/merge.py --project $* --sync-only $(AI_MERGE_ARGS)

ai-merge-%:  ## merge fixed issues of one project (FIXLIST optional)
	@$(AI_RUN) src/merge.py --project $* $(AI_MERGE_ARGS)

