# mk/misc.mk — всё, что не влезло в стадии пайплайна.
# ai-arch — проектный (архив отчётов), install-completion — инфра
# инструмента; имя без ai- префикса сохранено намеренно.
REPORTS_TAR ?=
SHELL_KIND  ?=

ai-arch:  ## pack CURRENT project's reports into <proj>-reports.tar.zst
	@$(AI_RUN) src/proj.py arch $(if $(REPORTS_TAR),"$(abspath $(REPORTS_TAR))",)

install-completion:  ## install shell completion (auto-detects zsh/bash)
	@bash "$(AI_CHECKER_DIR)/scripts/install-completion.sh" \
	  $(if $(SHELL_KIND),--shell=$(SHELL_KIND),)

