#include <stdio.h>

#include "sort.h"

static int failures;

#define CHECK(cond)                                                \
    do {                                                           \
        if (!(cond)) {                                             \
            printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
            failures++;                                            \
        }                                                          \
    } while (0)

static void test_empty(void)
{
    shellsort(NULL, 0);
    CHECK(is_sorted(NULL, 0));
    reverse(NULL, 0);
}

static void test_single(void)
{
    int v[] = {42};
    shellsort(v, 1);
    CHECK(v[0] == 42);
    reverse(v, 1);
    CHECK(v[0] == 42);
}

static void test_mixed(void)
{
    int v[] = {5, 3, 9, 1, 7, 1, 0, -2, 8, 3};
    const size_t n = sizeof v / sizeof v[0];

    CHECK(!is_sorted(v, n));
    shellsort(v, n);
    CHECK(is_sorted(v, n));
    CHECK(v[0] == -2);
    CHECK(v[n - 1] == 9);

    reverse(v, n);
    CHECK(!is_sorted(v, n));
    CHECK(v[0] == 9);

    reverse(v, n);
    CHECK(is_sorted(v, n));
}

static void test_duplicates(void)
{
    int v[] = {4, 4, 4, 4};
    shellsort(v, 4);
    CHECK(is_sorted(v, 4));
}

int main(void)
{
    test_empty();
    test_single();
    test_mixed();
    test_duplicates();

    if (failures) {
        printf("test_sort: %d check(s) failed\n", failures);
        return 1;
    }
    printf("test_sort: all checks passed\n");
    return 0;
}

