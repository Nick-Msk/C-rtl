/**
 * @file common.c
 * @brief Implementation of the minimal common helpers.
 */

#include <errno.h>
#include <limits.h>
#include <stdlib.h>

#include "common.h"
#include "log.h"

/* ─────────────────────────────────────────────────────────────────────────
 * Version
 * ───────────────────────────────────────────────────────────────────────── */

/** @brief Array of version strings, terminated by a NULL sentinel. */
static const char *const versions[] = {
    COMMON_VERSION,   /* current — always computed from macros */
    NULL
};

const char *const *
common_versions(void)
{
    return versions;
}

const char *
common_version(void)
{
    return versions[0];
}

/* -------------------------------------------------------------------------
 * Size growth
 * ------------------------------------------------------------------------- */

long
calcnewsize(Tincrease t, long n)
{
    if (n < 0)
        return -1;

    long sz = n;

    switch (t) {
        case SIZE_NONE:
            break;

        case SIZE_MIN10:
            if (sz < 10)
                sz = 10;
            break;

        case SIZE_POWER2:
            sz = (long)round_up_2((unsigned long)sz);
            break;

        default:
            logsimple("Unknown size growth type %d", (int)t);
            sz = -1;
            break;
    }
    return sz;
}

/* -------------------------------------------------------------------------
 * C-string helpers
 * ------------------------------------------------------------------------- */

char *
reverse(char *s, int len)
{
    if (!s || len <= 1)
        return s;

    for (int i = 0; i < len / 2; i++) {
        char c          = s[i];
        s[i]            = s[len - 1 - i];
        s[len - 1 - i]  = c;
    }
    return s;
}

/* -------------------------------------------------------------------------
 * try_parse_*
 *
 * All use strtoX with full input consumption validation.
 * ------------------------------------------------------------------------- */

/** @brief Attempts to parse a string as a base-10 integer and stores the result if valid.
 *  @param str  The null-terminated input string to parse; must not be NULL.
 *  @param res  Pointer to an int in which the parsed value is stored on success; must not be NULL.
 *  @return @c true if the entire string was successfully parsed as a valid @c int, @c false otherwise
 *          (e.g., NULL arguments, empty string, non-numeric content, trailing characters, or overflow).
 */
bool
try_parse_int(const char *restrict str, int *restrict res)
{
    if (!str || !res || *str == '\0')
        return false;

    errno = 0;
    char *end = NULL;
    long v = strtol(str, &end, 10);

    if (errno != 0 || end == str || *end != '\0')
        return false;
    if (v < INT_MIN || v > INT_MAX)
        return false;

    *res = (int)v;
    return true;
}

/** @brief Parses a string as a base-10 long integer, storing the result on success.
 *  @param str  The NUL-terminated input string to parse; must not be NULL.
 *  @param res  Pointer to a long where the parsed value is stored on success; must not be NULL.
 *  @return @c true if the entire string was consumed as a valid base-10 long, @c false otherwise.
 *  @note Sets @c errno to 0 before calling @c strtol; a non-zero @c errno after the call
 *        (e.g. overflow) causes the function to return @c false.
 */
bool
try_parse_long(const char *restrict str, long *restrict res)
{
    if (!str || !res || *str == '\0')
        return false;

    errno = 0;
    char *end = NULL;
    long v = strtol(str, &end, 10);

    if (errno != 0 || end == str || *end != '\0')
        return false;

    *res = v;
    return true;
}

/** @brief Strictly parses a string as a base-10 unsigned long, rejecting leading whitespace, negative signs, and trailing characters.
 *
 * @param str  The NUL-terminated input string to parse; must not be NULL.
 * @param res  On success, receives the parsed value; must not be NULL.
 * @retval true  The entire string was consumed as a valid non-negative unsigned long.
 * @retval false The input was NULL, empty, contained a leading minus sign, or had trailing characters after the numeric portion.
 */
bool
try_parse_ulong(const char *restrict str, unsigned long *restrict res)
{
    if (!str || !res || *str == '\0')
        return false;

    /* Reject a leading minus explicitly: strtoul accepts it as a
     * valid unsigned wrap-around, which is almost never what the
     * caller meant. */
    const char *p = str;
    while (isspace((unsigned char)*p))
        p++;
    if (*p == '-')
        return false;

    errno = 0;
    char *end = NULL;
    unsigned long v = strtoul(str, &end, 10);

    if (errno != 0 || end == str || *end != '\0')
        return false;

    *res = v;
    return true;
}

/**
 * @brief Attempts to parse a string as a double-precision floating-point number.
 *
 * Uses @c strtod internally and requires that the entire input string
 * (after leading whitespace) is consumed as a valid numeric representation.
 *
 * @param[in]  str  NUL-terminated string to parse; must not be NULL.
 * @param[out] res  On success, receives the parsed value; must not be NULL.
 * @retval true  The string was successfully parsed and stored in @p res.
 * @retval false @p str or @p res is NULL, the string is empty, or parsing failed.
 */
bool
try_parse_double(const char *restrict str, double *restrict res)
{
    if (!str || !res || *str == '\0')
        return false;

    errno = 0;
    char *end = NULL;
    double v = strtod(str, &end);

    if (errno != 0 || end == str || *end != '\0')
        return false;

    *res = v;
    return true;
}

/* -------------------------------------------------------------------------
 * Pointer comparators
 * ------------------------------------------------------------------------- */

int
pchar_cmp(const void *restrict s1, const void *restrict s2)
{
    return compare_char(*(const unsigned char *)s1, *(const unsigned char *)s2);
}

int
pchar_revcmp(const void *restrict s1, const void *restrict s2)
{
    return -compare_char(*(const unsigned char *)s1, *(const unsigned char *)s2);
}

int
pint_cmp(const void *restrict i1, const void *restrict i2)
{
    return compare_int(*(const int *)i1, *(const int *)i2);
}

int
pint_revcmp(const void *restrict i1, const void *restrict i2)
{
    return -compare_int(*(const int *)i1, *(const int *)i2);
}

int
plong_cmp(const void *restrict l1, const void *restrict l2)
{
    return compare_long(*(const long *)l1, *(const long *)l2);
}

int
plong_revcmp(const void *restrict l1, const void *restrict l2)
{
    return -compare_long(*(const long *)l1, *(const long *)l2);
}

int
pptr_cmp(const void *restrict p1, const void *restrict p2)
{
    const void *pa = *(const void **)p1;
    const void *pb = *(const void **)p2;
    return compare_ptr(pa, pb);
}

int
pptr_revcmp(const void *restrict p1, const void *restrict p2)
{
    const void *pa = *(const void **)p1;
    const void *pb = *(const void **)p2;
    return -compare_ptr(pa, pb);
}

int
pdbl_cmp(const void *restrict d1, const void *restrict d2)
{
    return compare_dbl(*(const double *)d1, *(const double *)d2);
}

int
pdbl_revcmp(const void *restrict d1, const void *restrict d2)
{
    return -compare_dbl(*(const double *)d1, *(const double *)d2);
}

int
pitem_cmp(const void *restrict p1, const void *restrict p2, size_t sz)
{
    int r = memcmp(p1, p2, sz);
    return (r > 0) - (r < 0);
}

int
pcstr_cmp(const void *restrict s1, const void *restrict s2)
{
    const char *const *str1 = (const char *const *)s1;
    const char *const *str2 = (const char *const *)s2;
    return strcmp(*str1, *str2);
}

int
pcstr_icmp(const void *restrict s1, const void *restrict s2)
{
    const char *const *str1 = (const char *const *)s1;
    const char *const *str2 = (const char *const *)s2;
    return strcasecmp(*str1, *str2);
}
