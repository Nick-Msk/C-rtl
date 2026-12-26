# mk/status.mk — инспекция: статусы находок, статистика, прогоны, токены, show.
# Knob категории: AI_STATUS_ARGS. FIXLIST приходит из корня (его также
# потребляют fix.mk и decide.mk).
# ПОРЯДОК ПРАВИЛ НЕ МЕНЯТЬ: ai-status-unmerged-% специфичнее ai-status-%,
# а ai-status-% специфичнее ai-stat-% — иначе 'ai-status-common' уйдёт
# в ветку stat ('--module us-common'… нет, просто не туда).
AI_STATUS_ARGS = $(if $(FIXLIST),--only "$(FIXLIST)")

ai-status-unmerged:  ## fixed findings awaiting merge, every module
	@$(AI_RUN) src/status.py --unmerged

ai-status-unmerged-%:  ## fixed findings awaiting merge, one module
	@$(AI_RUN) src/status.py --module $* --unmerged

ai-status:  ## per-module status summary from check.db
	@$(AI_RUN) src/status.py $(AI_STATUS_ARGS)

ai-status-%:  ## list issues of one module
	@$(AI_RUN) src/status.py --module $* --list $(AI_STATUS_ARGS)

ai-list-statuses:  ## status dictionary (name, terminal, resolved, descr)
	@$(AI_RUN) src/status.py --list-statuses	

ai-stat:  ## per-baseline token/volume stats, every module
	@$(AI_RUN) src/status.py --stats

ai-stat-%:  ## per-baseline stats of one module (stats.count baselines)
	@$(AI_RUN) src/status.py --module $* --stats

ai-runs:  ## recent LLM runs (llmruns table)
	@$(AI_RUN) src/status.py --runs $(AI_STATUS_ARGS)

ai-tokens:  ## token spend per module: check baseline + all fix runs
	@$(AI_RUN) src/status.py --tokens $(AI_STATUS_ARGS)

ai-tokens-%:  ## token spend of one module
	@$(AI_RUN) src/status.py --module $* --tokens $(AI_STATUS_ARGS)

ai-show-proposed-%:  ## validated patch ready to commit: cached diff + subject
	@$(AI_RUN) src/show.py --module $* --status proposed-to-fix

ai-show-merged-%:    ## merged patches: fix/merge commits + inspect hint
	@$(AI_RUN) src/show.py --module $* --status merged

ai-show-failed-%:    ## failed findings: full reason + next step
	@$(AI_RUN) src/show.py --module $* --status failed

