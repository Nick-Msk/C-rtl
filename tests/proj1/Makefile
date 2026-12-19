CC       ?= cc
CFLAGS   ?= -std=c11 -Wall -Wextra -Wpedantic -O2
CPPFLAGS += -Iinclude

BUILD   := build
LIB     := $(BUILD)/libsort.a
SRCS    := src/shellsort.c src/util.c
OBJS    := $(SRCS:src/%.c=$(BUILD)/%.o)
TESTBIN := $(BUILD)/test_sort

.PHONY: all test clean analyze
all: $(LIB)

$(BUILD):
	mkdir -p $(BUILD)

$(BUILD)/%.o: src/%.c | $(BUILD)
	$(CC) $(CPPFLAGS) $(CFLAGS) -c $< -o $@

$(LIB): $(OBJS)
	ar rcs $@ $(OBJS)

$(TESTBIN): test/test_sort.c $(LIB) | $(BUILD)
	$(CC) $(CPPFLAGS) $(CFLAGS) $< $(LIB) -o $@

test: $(TESTBIN)
	./$(TESTBIN)

analyze:
	$(CC) $(CPPFLAGS) $(CFLAGS) -fsyntax-only $(SRCS) test/test_sort.c

clean:
	rm -rf $(BUILD)

