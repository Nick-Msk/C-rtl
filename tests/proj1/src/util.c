#include "sort.h"

bool is_sorted(const int *v, size_t n)
{
    for (size_t i = 1; i < n; i++) {
        if (v[i - 1] > v[i]) {
            return false;
        }
    }
    return true;
}

void reverse(int *v, size_t n)
{
    for (size_t i = 0; i < n / 2; i++) {
        size_t j = n - 1 - i;
        int tmp = v[i];
        v[i] = v[j];
        v[j] = tmp;
    }
}

