CC     ?= cc
CFLAGS ?= -std=c11 -Wall -Wextra -Werror -g -O0
BUILD  := build

all: $(BUILD)/testprj1

$(BUILD)/testprj1: src/main.c include/main.h test/test_main.c
	@mkdir -p $(BUILD)
	$(CC) $(CFLAGS) -Iinclude -o $@ src/main.c test/test_main.c

run: all
	./$(BUILD)/testprj1

test: run

clean:
	rm -rf $(BUILD)

.PHONY: all test run clean

