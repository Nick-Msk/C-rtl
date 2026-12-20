# mk/ast.mk — захват compile-флагов из реальной сборки (src/astcfg.py).
# Категория проектная: ast_projparams живёт в check-<projname>.db.
# Knob категории: AST_CMD. MODULE остаётся в корне — его потребляет
# ещё config.mk (ai-config-set MODULE= NAME= VALUE=).
AST_CMD ?= make test

ai-ast-init:   ## capture compile flags from a build command (AST_CMD="make test", MODULE=".")
	@$(AI_RUN) src/astcfg.py init --cmd "$(AST_CMD)" \
		$(if $(MODULE),--module $(MODULE),)

ai-ast-show:   ## show captured per-project AST params (MODULE=".")
	@$(AI_RUN) src/astcfg.py show $(if $(MODULE),--module $(MODULE),)

