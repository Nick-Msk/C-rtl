# mk/decide.mk — решения человека по находкам (src/decide.py):
# reject / no-action / reopen. Knobs категории: REASON, ALL_PROJECTS,
# AI_COMMENT (потребляется только AI_DECIDE_ARGS), сам AI_DECIDE_ARGS.
# FIXLIST приходит из корня: его также потребляют fix.mk и status.mk.
REASON       ?=
ALL_PROJECTS ?=
AI_COMMENT   ?=

AI_DECIDE_ARGS = $(if $(FIXLIST),--only "$(FIXLIST)",) \
                 $(if $(REASON),--reason "$(REASON)",) \
                 $(if $(AI_COMMENT),--comment "$(AI_COMMENT)",) \
                 $(if $(ALL_PROJECTS),--all-projects,)

ai-reject:  ## reject issues: FIXLIST=93/1/2 [REASON=...]
	@$(AI_RUN) src/decide.py --status rejected $(AI_DECIDE_ARGS)

ai-reject-%:  ## reject issues of one project
	@$(AI_RUN) src/decide.py --status rejected --project $* $(AI_DECIDE_ARGS)

ai-no-action:  ## mark not-a-defect: FIXLIST=...
	@$(AI_RUN) src/decide.py --status no-action $(AI_DECIDE_ARGS)

ai-no-action-%:  ## same, one project
	@$(AI_RUN) src/decide.py --status no-action --project $* $(AI_DECIDE_ARGS)

ai-reopen:  ## reopen issues (-> added): FIXLIST=...
	@$(AI_RUN) src/decide.py --status added $(AI_DECIDE_ARGS)

ai-reopen-%:  ## same, one project
	@$(AI_RUN) src/decide.py --status added --project $* $(AI_DECIDE_ARGS)

