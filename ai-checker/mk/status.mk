# mk/status.mk — инспекция: статусы находок, статистика, прогоны, токены, show.
# Knob категории: AI_STATUS_ARGS. FIXLIST приходит из корня (его также
# потребляют fix.mk и decide.mk).
# ПОРЯДОК ПРАВИЛ НЕ МЕНЯТЬ: ai-status-unmerged-% специфичнее ai-status-%,
# а ai-status-% специфичнее ai-stat-% — иначе 'ai-status-common' уйдёт
# в ветку stat ('--project us-common'… нет, просто не туда).
AI_STATUS_ARGS = $(if $(FIXLIST),--only "$(FIXLIST)")

ai-status-unmerged:  ## fixed findings awaiting merge, every project
	@$(AI_RUN) src/status.py --unmerged

ai-status-unmerged-%:  ## fixed findings awaiting merge, one project
	@$(AI_RUN) src/status.py --project $* --unmerged

ai-status:  ## per-project status summary from check.db
	@$(AI_RUN) src/status.py $(AI_STATUS_ARGS)

ai-status-%:  ## list issues of one project
	@$(AI_RUN) src/status.py --project $* --list $(AI_STATUS_ARGS)

ai-stat:  ## per-baseline token/volume stats, every project
	@$(AI_RUN) src/status.py --stats

ai-stat-%:  ## per-baseline stats of one project (stats.count baselines)
	@$(AI_RUN) src/status.py --project $* --stats

ai-runs:  ## recent LLM runs (llmruns table)
	@$(AI_RUN) src/status.py --runs $(AI_STATUS_ARGS)

ai-tokens:  ## token spend per project: check baseline + all fix runs
	@$(AI_RUN) src/status.py --tokens $(AI_STATUS_ARGS)

ai-tokens-%:  ## token spend of one project
	@$(AI_RUN) src/status.py --project $* --tokens $(AI_STATUS_ARGS)

ai-show-proposed-%:  ## validated patch ready to commit: cached diff + subject
	@$(AI_RUN) src/show.py --project $* --status proposed-to-fix

ai-show-merged-%:    ## merged patches: fix/merge commits + inspect hint
	@$(AI_RUN) src/show.py --project $* --status merged

ai-show-failed-%:    ## failed findings: full reason + next step
	@$(AI_RUN) src/show.py --project $* --status failed

