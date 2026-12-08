#include <stdio.h>
#include "main.h"

static int failures;

#define CHECK(cond) do { if (!(cond)) { \
    fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
    failures++; } } while (0)

int main(void) {
    FILE *f = fopen("build/probe.txt", "w");
    CHECK(f != NULL);
    if (f) { fputc('7', f); fclose(f); }
    CHECK(parse_int("build/probe.txt") == 7);
    /* контракт фикса: отсутствующий файл -> -1, а не разыменование NULL */
    CHECK(parse_int("build/definitely-missing.txt") == -1);
    remove("build/probe.txt");
    if (failures) {
        fprintf(stderr, "%d check(s) failed\n", failures);
        return 1;
    }
    printf("testprj1: all checks passed\n");
    return 0;
}

