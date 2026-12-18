/**
 * @file checker.c
 * @brief Implementation of a type-generic invariant checking module that provides
 *        equality comparison and mismatch reporting for various data types
 *        (integers, doubles, strings, and pointers), along with version
 *        information and diagnostic output utilities.
 */

#include <stdio.h>
#include <stdarg.h>
#include <string.h>

#include "log.h"
#include "checker.h"



/********************************************************************
                 CHECK MODULE IMPLEMENTATION
********************************************************************/

/* ─────────────────────────────────────────────────────────────────────────
 * Version
 * ───────────────────────────────────────────────────────────────────────── */

static const char *const versions[] = {
    CHECKER_VERSION,   /* index 0 = current — always computed from macros */
    NULL
};

const char *const *
checker_versions(void)
{
    return versions;
}

const char *
checker_version(void)
{
    return versions[0];
}

/* -------------------------------------------------------------------------
 * Core printing
 * ------------------------------------------------------------------------- */

int
inv_fprintf_int(FILE *restrict out, const char *restrict expr,
                bool res, const char *restrict msg, ...){
    int 	cnt = 0;

    if (res)
        return 0;

    if (out) {
        cnt += fprintf(out, "ERRNUM_INVARIANT_VIOLATION: [%s] is violated\n", expr ? expr : "(null)");
    }
    logsimple("ERRNUM_INVARIANT_VIOLATION: [%s] is violated", expr ? expr: "");

    // FIXME: replace vfprintf path with err_put() once the error-logging API is finalised.
    if (msg && msg[0]) {
        va_list  ap;
        va_start(ap, msg);
        if (out) {
            cnt += vfprintf(out, msg, ap);
            cnt += fprintf(out, "\n");
        }
        va_end(ap);
    }

    return cnt < 0? 0: cnt;
}

/* -------------------------------------------------------------------------
 * Per-type converters
 *
 * Each: if equal → return true, no output. Otherwise print both values
 * to @p out (if non-NULL) and to the log, return false.
 * ------------------------------------------------------------------------- */

/**
 * @brief Prints a mismatch diagnostic showing the expected and actual values
 *        for a given format string, writing to both the specified output stream
 *        and the simple log.
 * @param fmt A printf-style format string used for both the expected and actual values.
 * @param v   The expected value, formatted according to @p fmt.
 * @param r   The actual (received) value, formatted according to @p fmt.
 * @note  The macro relies on an externally visible variable @p out (e.g. a
 *        `FILE*`) to determine whether to emit the formatted message.
 */
#define INV_MISMATCH_PRINT(fmt, r, v)                                 \
    do {                                                              \
        if (out) {                                                    \
            fprintf(out, "  expected [" fmt "], got [" fmt "]\n", (v), (r)); \
        }                                                             \
        logsimple("  expected [" fmt "], got [" fmt "]", (v), (r));   \
    } while (0)

bool
inv_char_bool(FILE *out, char res, char val)
{
    if (res == val) return true;
    INV_MISMATCH_PRINT("%d", res, val);
    return false;
}

/** @brief Compares an integer result against an expected value, printing a mismatch message on failure.
 *  @param out  Stream to which the mismatch message is written on failure.
 *  @param res  The actual integer result to check.
 *  @param val  The expected integer value.
 *  @return @c true if @p res equals @p val; @c false otherwise (a diagnostic is emitted via @p out).
 */
bool
inv_int_bool(FILE *out, int res, int val)
{
    if (res == val) return true;
    INV_MISMATCH_PRINT("%d", res, val);
    return false;
}

/** @brief Compares an unsigned integer result against an expected value and prints a mismatch message on failure. */
bool
inv_uint_bool(FILE *out, unsigned res, unsigned int val)
{
    if (res == val) return true;
    INV_MISMATCH_PRINT("%u", res, val);
    return false;
}

/** @brief Compares a long result against an expected value, printing a mismatch message on failure.
 *  @param out   Stream to which the mismatch message is written on failure.
 *  @param res   The actual long value produced by the operation.
 *  @param val   The expected long value to compare against.
 *  @return @c true if @p res equals @p val, @c false otherwise (and a diagnostic is printed to @p out).
 */
bool
inv_long_bool(FILE *out, long res, long val)
{
    if (res == val) return true;
    INV_MISMATCH_PRINT("%ld", res, val);
    return false;
}

/**
 * @brief Compares an expected unsigned long value against the result of an
 *        inverse operation, printing a mismatch message on failure.
 *
 * @param out  Stream to which the mismatch message is written on failure.
 * @param res  The actual (result) unsigned long value to compare.
 * @param val  The expected unsigned long value.
 * @retval true  If @a res equals @a val.
 * @retval false If they differ; a diagnostic message is emitted to @a out.
 */
bool
inv_ulong_bool(FILE *out, unsigned long res, unsigned long val)
{
    if (res == val) return true;
    INV_MISMATCH_PRINT("%lu", res, val);
    return false;
}

/** @brief Compares an expected and actual unsigned long long value, printing a diagnostic message on mismatch.
 *  @param out   Stream to which the mismatch message is written.
 *  @param res   The expected value.
 *  @param val   The actual value.
 *  @return @c true if the values match, @c false otherwise.
 */
bool
inv_ulonglong_bool(FILE *out, unsigned long long res, unsigned long long val)
{
    if (res == val) return true;
    INV_MISMATCH_PRINT("%llu", res, val);
    return false;
}

/** @brief Compares two double values for exact equality and reports mismatches.
 *  @param out  Stream to which mismatch diagnostics are written.
 *  @param res  The computed result value.
 *  @param val  The expected value.
 *  @return @c true if @p res and @p val are exactly equal, @c false otherwise.
 */
bool
inv_double_bool(FILE *out, double res, double val)
{
    /* Exact == is intentional: invariants compare values from the same
     * computation, so no epsilon is needed. Do NOT replace with fabs. */
    if (res == val)
        return true;
    INV_MISMATCH_PRINT("%g", res, val);
    return false;
}

/**
 * @brief Compare a result string against an expected string, reporting mismatches.
 *
 * If the strings differ (or one is NULL and the other is not), the mismatch is
 * printed to @p out (when non-NULL) and logged.
 *
 * @param out  Stream to write the mismatch message to, or NULL to suppress output.
 * @param res  The actual (result) string to compare.
 * @param val  The expected string to compare against.
 * @return     @c true if the strings are equal (or both NULL), @c false otherwise.
 */
bool
inv_str_bool(FILE *out, const char *res, const char *val)
{
    /* "expected" = val, "got" = res; do NOT swap argument order. */
    if (res == val)
        return true;                              /* both NULL */
    if (res && val && strcmp(res, val) == 0)
        return true;
    if (out)
        fprintf(out, "  expected [\"%s\"], got [\"%s\"]\n",
                val ? val : "(null)", res ? res : "(null)");
    logsimple("  expected [\"%s\"], got [\"%s\"]",
              val ? val : "(null)", res ? res : "(null)");
    return false;
}

/**
 * @brief Compare two pointer values for equality and report the result.
 *
 * If the pointers differ and @p out is non-NULL, the mismatch is printed to
 * the stream; the comparison result is also logged via @c logsimple.
 *
 * @param out  Optional output stream for reporting a mismatch; may be NULL.
 * @param res  The pointer value obtained (actual result).
 * @param val  The pointer value expected.
 * @return @c true if @p res and @p val are equal, @c false otherwise.
 */
bool
inv_ptr_bool(FILE *out, const void *res, const void *val)
{
    if (res == val)
        return true;
    if (out)
        fprintf(out, "  expected [%p], got [%p]\n", val, res);
    logsimple("  expected [%p], got [%p]", val, res);
    return false;
}
