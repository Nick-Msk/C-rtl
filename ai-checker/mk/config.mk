# mk/config.mk — конфигурация ТЕКУЩЕГО проекта (src/params.py):
# реестр params, политика переходов, дампы. Данные живут в
# check-<projname>.db, поэтому категория проектная, не global.
ACTOR      ?=
STATUS     ?=
NEW_STATUS ?=
ENABLED    ?=
VALUE      ?=
FILENAME   ?=

AI_CONFIG_ARGS ?=
AI_TRANS_ARGS = $(if $(ACTOR),--actor "$(ACTOR)",) \
                $(if $(STATUS),--status "$(STATUS)",) \
                $(if $(NEW_STATUS),--new-status "$(NEW_STATUS)",) \
                $(if $(ENABLED),--enabled-only,)

# раскрывается В ПАРСЕ в строках-пререквизитах disable/enable,
# поэтому define обязан стоять выше них в ЭТОМ файле
define require_actor
@test -n "$(ACTOR)" || { \
  echo "ERROR: ACTOR is required for $@"; \
  echo "usage: make $@ ACTOR=<name> [STATUS=<src> NEW_STATUS=<dst>]"; \
  echo "       actors/transitions: make ai-config-transitions"; \
  exit 1; \
}
endef

ai-config:  ## list tunable params from check.db
	@$(AI_RUN) src/params.py $(AI_CONFIG_ARGS)

ai-config-set:  ## set param: MODULE= NAME= VALUE=
	@$(AI_RUN) src/params.py set $(MODULE) $(NAME) $(if $(VALUE),"$(VALUE)")

ai-config-transitions:  ## show status machine (ACTOR=, STATUS=, ENABLED=1)
	@$(AI_RUN) src/params.py --transitions $(AI_TRANS_ARGS)

ai-config-disable:  ## disable an actor or one transition (ACTOR=, STATUS=, NEW_STATUS=)
	$(require_actor)
	@$(AI_RUN) src/params.py $(if $(STATUS),--set-allowed n $(AI_TRANS_ARGS),--actor-off "$(ACTOR)")

ai-config-enable:  ## enable an actor or one transition
	$(require_actor)
	@$(AI_RUN) src/params.py $(if $(STATUS),--set-allowed y $(AI_TRANS_ARGS),--actor-on "$(ACTOR)")

ai-config-save:  ## dump DB-owned config as SQL inserts (FILENAME=...)
	@$(AI_RUN) src/params.py --save $(if $(FILENAME),"$(abspath $(FILENAME))",)

ai-config-restore:  ## apply a config dump (FILENAME=...)
	@$(AI_RUN) src/params.py --restore $(if $(FILENAME),"$(abspath $(FILENAME))",)

ai-config-reset-transitions:  ## restore every allowed='y'
	@$(AI_RUN) src/params.py --reset-transitions

