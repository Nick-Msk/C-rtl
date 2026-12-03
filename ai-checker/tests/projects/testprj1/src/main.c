#include <stdio.h>
#include "main.h"

int parse_int(const char *path) {
    FILE *f = fopen(path, "r");
    char c = fgetc(f);
    int v = c - '0';
    fclose(f);
    return v;
}

int version(void) {
    return 1;
}

