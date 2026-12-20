# mk/test.mk — self-test песочница (tests/runner.py).
# Скоуп ПЕСОЧНИЦА: не текущий проект (свой test.db/test.repo из
# параметров test.*), и не реестр прикреплений (поэтому не
# ai-global-*). Префикс ai-test- = третий скоуп инструмента.
# Knob категории: CASE.
CASE ?=

.PHONY: ai-test-init ai-test-run ai-init-selftest ai-selftest
ai-test-init:  ## create/reset the self-test sandbox (repo + test DB + seeds)
	@$(AI_RUN) tests/runner.py --init

ai-test-run:  ## run DB-driven self-test cases (CASE=testprj1 optional)
	@$(AI_RUN) tests/runner.py $(CASE)

# старые имена — алиасы
ai-init-selftest: ai-test-init
ai-selftest: ai-test-run

