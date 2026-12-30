# mk/tracker.mk — публикация находок во внешний трекер (src/tracker_common.py).
# Knobs категории: отсутствуют; DRY_RUN и FORCE приходят из корня,
# т.к. потребляются также merge.mk, git.mk и doxy.mk.
ai-tracker-push:  ## push findings of EVERY project to the tracker
	@$(AI_RUN) src/tracker_common.py --all $(if $(call ai-true,$(DRY_RUN)),--dry-run) $(if $(call ai-true,$(FORCE)),--force,)

ai-tracker-push-%:  ## push findings of one project (DRY_RUN=1, FORCE=1)
	@$(AI_RUN) src/tracker_common.py --project $* $(if $(call ai-true,$(DRY_RUN)),--dry-run) $(if $(call ai-true,$(FORCE)),--force,)
