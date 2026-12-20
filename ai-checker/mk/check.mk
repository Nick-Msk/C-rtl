# mk/check.mk — запуск ревью (src/check.py)
ENGINE         ?=
REFRESH        ?=
AI_CHECK_EXTRA ?=
AI_CHECK_REFRESH = $(if $(REFRESH),--no-carry,)

ai-check:  ## AI review of all projects (LM Studio)
	@$(AI_RUN) src/check.py --all $(AI_CHECK_REFRESH) \
		$(if $(ENGINE),--engine $(ENGINE),) $(AI_CHECK_EXTRA)

ai-check-%:  ## AI review of one project
	@$(AI_RUN) src/check.py --project $* $(AI_CHECK_REFRESH) \
		$(if $(ENGINE),--engine $(ENGINE),) $(AI_CHECK_EXTRA)

ai-check-notest:  ## AI review, skip test/ dirs
	@$(AI_RUN) src/check.py --all --exclude-dir=test $(AI_CHECK_EXTRA)

ai-check-notest-%:  ## AI review of one project, skip test/
	@$(AI_RUN) src/check.py --project $* --exclude-dir=test $(AI_CHECK_EXTRA)

ai-check-engines:  ## list available review engines
	@$(AI_RUN) -c "import sys; sys.path.insert(0,'$(AI_CHECKER_DIR)/src'); \
		import engines; print(', '.join(engines.available()) or '(none)')"

