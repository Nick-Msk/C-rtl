#include "sort.h"

void shellsort(int *v, size_t n)
{
    for (size_t gap = n / 2; gap > 0; gap /= 2) {
        for (size_t i = gap; i < n; i++) {
            for (size_t j = i; j >= gap && v[j - gap] > v[j]; j -= gap) {
                int tmp = v[j];
                v[j] = v[j - gap];
                v[j - gap] = tmp;
            }
        }
    }
}

