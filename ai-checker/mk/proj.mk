# mk/proj.mk — инвентарь и модули ТЕКУЩЕГО проекта (src/proj.py).
# Реестр прикреплений и шаблон — не здесь: они ai-global-* в корне.
ai-proj-refresh:   ## re-scan project paths -> projfiles
	@$(AI_RUN) src/proj.py refresh $(if $(call ai-true,$(FORCE)),--force,)

ai-proj-list:      ## current project + per-type file counts
	@$(AI_RUN) src/proj.py list

ai-proj-modulelist:  ## modules of the current project (working set)
	@$(AI_RUN) src/proj.py list-modules

ai-proj-splitbydir:  ## simplest split: one module per top-level directory
	@$(AI_RUN) src/proj.py split bydir

ai-proj-split-%:     ## custom strategy: src/split_$*.py (propose contract)
	@$(AI_RUN) src/proj.py split $*

ai-proj-list-split-strategies:      ## list available split strategies
	@$(AI_RUN) src/proj.py splits

