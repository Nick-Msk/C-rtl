# mk/doxy.mk — генерация Doxygen-комментариев (src/doxy.py).
# Категория проектная: работает в AST-checkout текущего проекта.
# Knobs категории: DOXYLANG, MODEL. FORCE остаётся в корне — его
# потребляет ещё tracker.mk (ai-push).
DOXYLANG ?= ## Doxygen comment language: ru/en

ai-doxy-update:  ## generate Doxygen comments, all modules (FORCE=true regenerates)
	@$(AI_RUN) src/doxy.py $(if $(call ai-true,$(FORCE)),--force,) \
		$(if $(MODEL),--model $(MODEL),) $(if $(DOXYLANG),--lang $(DOXYLANG),)

ai-doxy-update-%:  ## generate Doxygen comments, one module
	@$(AI_RUN) src/doxy.py --module $* $(if $(call ai-true,$(FORCE)),--force,) \
		$(if $(MODEL),--model $(MODEL),) $(if $(DOXYLANG),--lang $(DOXYLANG),)

ai-doxy-cleanup:  ## delete ai-doxy-<module>-d* branches, all modules
	@$(AI_RUN) src/doxy.py --cleanup

ai-doxy-cleanup-%:  ## delete ai-doxy-<module>-d* branches, one module
	@$(AI_RUN) src/doxy.py --module $* --cleanup

