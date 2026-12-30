# mk/git.mk — git-артефакты целевого репо: ветки фиксов, базлайны,
# mergearea (src/gitutil.py). Категория проектная: gitutil.git()
# привязан к ROOT = репозиторий текущего проекта.
# Knob категории: AI_GIT_EXTRA. DRY_RUN остаётся в корне:
# его потребляют ещё merge.mk и tracker.mk.
AI_GIT_EXTRA ?=  extra CLI flags passed to src/gitutil.py

AI_GIT_ARGS = $(AI_GIT_EXTRA) \
              $(if $(call ai-true,$(FORCE)),--force,) \
              $(if $(call ai-true,$(DRY_RUN)),--dry-run,)

ai-git-del-branches:  ## delete ai-checker-* branches (FORCE=1 also unmerged, DRY_RUN=1 plan)
	@$(AI_RUN) src/gitutil.py --all $(AI_GIT_ARGS)

ai-git-del-branches-%:  ## same, one module
	@$(AI_RUN) src/gitutil.py --module $* $(AI_GIT_ARGS)

ai-git-clean:  ## nuke mergearea + branches of EVERY module (logs preserved)
	@$(AI_RUN) src/gitutil.py --clean --all $(if $(call ai-true,$(DRY_RUN)),--dry-run,)

ai-git-clean-%:  ## nuke mergearea + branches of one module (logs preserved)
	@$(AI_RUN) src/gitutil.py --clean --module $* $(if $(call ai-true,$(DRY_RUN)),--dry-run,)

ai-git-mergearea-clean:  ## remove baselines with no pending work
	@$(AI_RUN) src/gitutil.py --clean-baselines $(if $(call ai-true,$(DRY_RUN)),--dry-run,)

