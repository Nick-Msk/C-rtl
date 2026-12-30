# mk/ast.mk — захват compile-флагов из реальной сборки (src/astcfg.py).
# Категория проектная: ast_projparams живёт в check-<projname>.db.
# Knob категории: AST_CMD. MODULE остаётся в корне — его потребляет
# ещё config.mk (ai-config-set MODULE= NAME= VALUE=).

AST_CMD ?= make test	## build command to capture compiler flags from

ai-ast-init:  ## init AST params: MODULE= AST_CMD="make lib-checker"
	@$(AI_RUN) src/astcfg.py init --module "$(MODULE)" --build-cmd "$(AST_CMD)"

ai-ast-show:  ## show AST params for MODULE= (default: '.')
	@$(AI_RUN) src/astcfg.py show --module "$(MODULE)"

# ai-ast-init-global:  ## init template check.db (not supported)
# 	@echo "ERROR: --global not supported for init (needs a repo)" && exit 1

ai-ast-show-global:  ## show AST params from template check.db
	@$(AI_RUN) src/astcfg.py --global show --projname "$(PROJNAME)" --module "$(MODULE)"
