#ifndef SORT_H
#define SORT_H

#include <stdbool.h>
#include <stddef.h>

/**
 * @brief Sort an int array in ascending order (K&R 3.5, shellsort).
 *
 * @param[in,out] v  array to sort; NULL is allowed only when n == 0
 * @param[in]     n  number of elements
 */
void shellsort(int *v, size_t n);

bool is_sorted(const int *v, size_t n);

void reverse(int *v, size_t n);

#endif /* SORT_H */

