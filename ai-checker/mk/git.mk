# mk/git.mk — git-артефакты целевого репо: ветки фиксов, базлайны,
# mergearea (src/gitutil.py). Категория проектная: gitutil.git()
# привязан к ROOT = репозиторий текущего проекта.
# Knob категории: DEL_BRANCHES_ARGS. DRY_RUN остаётся в корне:
# его потребляют ещё merge.mk и tracker.mk.
DEL_BRANCHES_ARGS ?=

AI_GIT_ARGS = $(DEL_BRANCHES_ARGS) \
              $(if $(call ai-true,$(FORCE)),--force,) \
              $(if $(call ai-true,$(DRY_RUN)),--dry-run,)

ai-git-del-branches:  ## delete ai-checker-* branches (FORCE=1 also unmerged, DRY_RUN=1 plan)
	@$(AI_RUN) src/gitutil.py --all $(AI_GIT_ARGS)

ai-git-del-branches-%:  ## same, one project
	@$(AI_RUN) src/gitutil.py --project $* $(AI_GIT_ARGS)

ai-git-clean:  ## nuke mergearea + branches of EVERY project (logs preserved)
	@$(AI_RUN) src/gitutil.py --clean --all $(if $(call ai-true,$(DRY_RUN)),--dry-run,)

ai-git-clean-%:  ## nuke mergearea + branches of one project (logs preserved)
	@$(AI_RUN) src/gitutil.py --clean --project $* $(if $(call ai-true,$(DRY_RUN)),--dry-run,)

ai-git-mergearea-clean:  ## remove baselines with no pending work
	@$(AI_RUN) src/gitutil.py --clean-baselines $(if $(call ai-true,$(DRY_RUN)),--dry-run,)

