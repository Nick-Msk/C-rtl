# mk/decide.mk — решения человека по находкам (src/decide.py):
# reject / no-action / reopen. Knobs категории: REASON, ALL_PROJECTS,
# AI_COMMENT (потребляется только AI_DECIDE_ARGS), сам AI_DECIDE_ARGS.
# FIXLIST приходит из корня: его также потребляют fix.mk и status.mk.
REASON       ?=	## decision reason text
ALL_MODULES  ?= ## apply decision across all modules
AI_COMMENT   ?=	## additional comment stored in history

AI_DECIDE_ARGS = $(if $(FIXLIST),--only "$(FIXLIST)",) \
                 $(if $(REASON),--reason "$(REASON)",) \
                 $(if $(or $(COMMENT),$(AI_COMMENT)),--comment "$(or $(COMMENT),$(AI_COMMENT))",) \
                 $(if $(call ai-true,$($(ALL_MODULES))),--all-modules,)

ai-reject:  ## reject issues: FIXLIST=93/1/2 [REASON=...]
	@$(AI_RUN) src/decide.py --status rejected $(AI_DECIDE_ARGS)

ai-reject-%:  ## reject issues of one module
	@$(AI_RUN) src/decide.py --status rejected --module $* $(AI_DECIDE_ARGS)

ai-no-action:  ## mark not-a-defect: FIXLIST=...
	@$(AI_RUN) src/decide.py --status no-action $(AI_DECIDE_ARGS)

ai-no-action-%:  ## same, one module
	@$(AI_RUN) src/decide.py --status no-action --module $* $(AI_DECIDE_ARGS)

ai-reopen:  ## reopen issues (-> added): FIXLIST=...
	@$(AI_RUN) src/decide.py --status added $(AI_DECIDE_ARGS)

ai-reopen-%:  ## same, one module
	@$(AI_RUN) src/decide.py --status added --module $* $(AI_DECIDE_ARGS)

