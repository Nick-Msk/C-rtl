# mk/misc.mk — всё, что не влезло в стадии пайплайна.
# ai-arch — проектный (архив отчётов), install-completion — инфра
# инструмента; имя без ai- префикса сохранено намеренно.

REPORTS_TAR ?= 	## output archive path (default: <proj>-reports.tar.zst)
SHELL_KIND ?= 	## target shell for completion: zsh | bash

.PHONY: ai-install ai-arch install-completion

ai-arch:  ## pack CURRENT project's reports into <proj>-reports.tar.zst
	@$(AI_RUN) src/proj.py arch $(if $(REPORTS_TAR),"$(abspath $(REPORTS_TAR))",)

install-completion:  ## install shell completion (auto-detects zsh/bash)
	@bash "$(AI_CHECKER_DIR)/scripts/install-completion.sh" \
	  $(if $(SHELL_KIND),--shell=$(SHELL_KIND),)

ai-install:  ## setup venv (uv sync), template DB, and shell completion
	@command -v uv >/dev/null 2>&1 || { \
	  echo "ERROR: 'uv' is not installed."; \
	  echo "Install it with: curl -LsSf https://astral.sh | sh"; \
	  exit 1; \
	}
	@echo "[ai-install] syncing Python environment via uv..."
	@cd "$(AI_CHECKER_DIR)" && uv sync --frozen
	@echo "[ai-install] ensuring template DB..."
	@test -f "$(AI_CHECKER_DIR)/runsdata/check.db" || $(AI_RUN) src/proj.py recreatedb
	@echo "[ai-install] installing shell completion..."
	@bash "$(AI_CHECKER_DIR)/scripts/install-completion.sh"
	@echo "[ai-install] done! Run 'exec zsh' (or 'source ~/.bashrc') and attach a project via 'make ai-global-attach PROJPATH=<dir> PROJNAME=<name>'."

