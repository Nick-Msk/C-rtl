/**
 * @file checker.h
 * @brief Provides utilities for checking invariants on values of various types,
 *        including argument-count validation, type-generic equality comparison,
 *        boolean invariant checking, and version reporting.
 */

#ifndef CHECKER_H
#define CHECKER_H
// ---------------------------------------------------------------------------------
// --------------------------- Public Checker API ----------------------------------
// ---------------------------------------------------------------------------------

#include <stdio.h>
#include <stdbool.h>

#include "log.h"
#include "error.h"

/* ─────────────────────────────────────────────────────────────────────────
 * Version
 * ───────────────────────────────────────────────────────────────────────── */

#define CHECKER_VERSION_MAJOR 0
#define CHECKER_VERSION_MINOR 1
#define CHECKER_VERSION_PATCH 0

#define CHECKER_STRINGIFY_(x) #x
#define CHECKER_STRINGIFY(x)  CHECKER_STRINGIFY_(x)

/**
 * @brief Current version as a string literal, e.g. @c "0.1.0" .
 */
#define CHECKER_VERSION \
    CHECKER_STRINGIFY(CHECKER_VERSION_MAJOR) "." \
    CHECKER_STRINGIFY(CHECKER_VERSION_MINOR) "." \
    CHECKER_STRINGIFY(CHECKER_VERSION_PATCH)

/**
 * @brief Current version string, e.g. @c "0.1.0" .
 *
 * Equivalent to @c *checker_versions() .
 *
 * @return Pointer to a static string literal; do not free.
 */
extern const char *checker_version(void);

/**
 * @brief Published versions, newest first, terminated by @c NULL .
 *
 * @c versions[0] is always the current version. Array and elements are
 * read-only; do not free.
 *
 * @return Pointer to a static, NULL-terminated array of strings.
 */
extern const char *const *checker_versions(void);

// -------------- ACCESS AND MODIFICATION ----------

/**
 * @brief Print the fact that an invariant was violated.
 *
 * Only handles the "skeleton" of the failure. Values are printed by the
 * per-type converters below (inv_int_bool, inv_double_bool, ...).
 *
 * @param out   Destination stream (may be NULL — then only logs).
 * @param expr  Stringified invariant expression.
 * @param res   Result of the invariant (false = violated).
 * @param msg   printf-style message.
 * @param ...   Args for @p msg.
 * @return      Number of characters written to @p out (0 if @p out is NULL, @p res is true, or on I/O error).
 */
int inv_fprintf_int(FILE *restrict out, const char *restrict expr,
                    bool res, const char *restrict msg, ...)
    __attribute__((format(printf, 4, 5)));

// ----------------- PRINTERS ----------------------


// ------------- PER-TYPE CONVERTERS ---------------

/**
 * @brief Equality converter for @c int pairs.
 * @return true if equal; otherwise prints both values and returns false.
 */
bool inv_char_bool(FILE *out, char res, char val);

/** @brief Inverts a boolean result, returning true when the integer result is non-zero. */
bool inv_int_bool(FILE *out, int res, int val);

/**
 * @brief Inverts a boolean condition on an unsigned value and writes the result to a file.
 *
 * @param out  Output stream to which the result is written.
 * @param res  The unsigned value to be tested or used as the condition operand.
 * @param val  The unsigned value to compare against or use as the second operand.
 * @return     @c true if the inversion operation succeeded, @c false otherwise.
 */
bool inv_uint_bool(FILE *out, unsigned res, unsigned val);

/** @brief Inverts a boolean value stored as a long integer.
 *  @param out File stream to write the result to.
 *  @param res The result value (unused).
 *  @param val The boolean value to invert.
 *  @return The inverted boolean value as a long.
 */
bool inv_long_bool(FILE *out, long res, long val);

/** @brief Inverts a boolean result derived from an unsigned long comparison.
 *  @param out   Output stream for reporting the result.
 *  @param res   The result value to compare.
 *  @param val   The reference value to compare against.
 *  @return      @c true if the inversion holds, @c false otherwise.
 */
bool inv_ulong_bool(FILE *out, unsigned long res, unsigned long val);

/**
 * @brief Inverts a boolean result for an unsigned long long value, writing the outcome to the specified output stream.
 *
 * @param out   File stream to which the result is written.
 * @param res   The current result value (unsigned long long).
 * @param val   The value to invert against.
 * @return      @c true if the inversion succeeded, @c false otherwise.
 */
bool inv_ulonglong_bool(FILE *out, unsigned long long res, unsigned long long val);

/**
 * @brief Inverts a boolean result stored as a double.
 *
 * Writes the inverted value to @p out and returns the new boolean state.
 *
 * @param out  File stream to which the result is written.
 * @param res  Current result value to be inverted.
 * @param val  Value used in the inversion operation.
 * @return     The inverted boolean result.
 */
bool inv_double_bool(FILE *out, double res, double val);

/** @brief Writes a boolean value as a string to the specified output stream.
 *  @param out   Pointer to the FILE stream to write the result into.
 *  @param res   String representing the boolean result (e.g. "true"/"false").
 *  @param val   String value to compare or use for the boolean output.
 *  @return      true on success, false on failure.
 */
bool inv_str_bool(FILE *out, const char *res, const char *val);

/** @brief Compares a pointer stored in a result against an expected value, returning whether they match.
 *  @param out   Output stream for diagnostic messages, or NULL to suppress them.
 *  @param res   Pointer to the stored result value to compare.
 *  @param val   Pointer to the expected value to compare against.
 *  @return      @c true if the pointers are equal, @c false otherwise.
 */
bool inv_ptr_bool(FILE *out, const void *res, const void *val);

/**
 * @brief _Generic dispatcher: picks a converter by the static type of @p a .
 *
 * Both arguments must have compatible types; the dispatcher looks at @p a .
 */
#define inv_any_bool(out, a, b) _Generic((a),     \
    _Bool:              inv_int_bool,             \
    char:               inv_char_bool,            \
    short:              inv_int_bool,             \
    int:                inv_int_bool,             \
    long:               inv_long_bool,            \
    long long:          inv_long_bool,            \
    unsigned:           inv_uint_bool,            \
    unsigned short:     inv_uint_bool,            \
    unsigned long:      inv_ulong_bool,           \
    unsigned long long: inv_ulonglong_bool,       \
    float:              inv_double_bool,          \
    double:             inv_double_bool,          \
    char *:             inv_str_bool,             \
    const char *:       inv_str_bool,             \
    void *:             inv_ptr_bool,             \
    const void *:       inv_ptr_bool,              \
    default:            inv_ptr_bool              \
)(out, (a), (b))

// ------------------ ETC. -------------------------

/** @internal Boolean invariant engine (inv / invraise). */
#define _invraise(exception, do_raise, expr, msg, ...)                \
    ({  bool _INV_RES = (expr);                                       \
        if (!_INV_RES) {                                              \
            inv_fprintf_int(stderr, #expr, _INV_RES,                  \
                            msg, ##__VA_ARGS__);                      \
            if (do_raise) {                                           \
                fflush(stderr);                                       \
                fflush(stdout);                                       \
                abort();                                              \
            }                                                         \
        }                                                             \
        _INV_RES; })

/** @internal Two-value invariant engine (inv2 / inv2raise). */
#define _inv2raise(exception, do_raise, a, b, msg, ...)               \
    ({  bool _INV_OK = inv_any_bool(stderr, (a), (b));                \
        if (!_INV_OK) {                                               \
            inv_fprintf_int(stderr, #a " == " #b, _INV_OK,            \
                            msg, ##__VA_ARGS__);                      \
            if (do_raise) {                                           \
                fflush(stderr);                                       \
                fflush(stdout);                                       \
                abort();                                              \
            }                                                         \
        }                                                             \
        _INV_OK; })

#ifndef NOINVARIANT

/**
 * @brief Boolean check; on failure log and return false.
 *
 * @code
 *   if (!inv(ptr != NULL, "ptr is NULL in %s", __func__))
 *       return -1;
 * @endcode
 */
#define inv(expr, msg, ...)      _invraise(ERR_GENERAL_ERROR, false, (expr), (msg), ##__VA_ARGS__)

/**
 * @brief Boolean check; on failure log and raise (err_raise).
 */
#define invraise(expr, msg, ...) _invraise(ERR_GENERAL_ERROR, true, (expr), (msg), ##__VA_ARGS__)

/**
 * @brief Two-value check; on mismatch log and return false.
 *
 * @code
 *   if (!inv2(count, expected, "count mismatch"))
 *       return -1;
 * @endcode
 */
#define inv2(a, b, msg, ...)      _inv2raise(ERR_GENERAL_ERROR, false, (a), (b), (msg), ##__VA_ARGS__)

/**
 * @brief Two-value check; on mismatch log and raise.
 */
#define inv2raise(a, b, msg, ...) _inv2raise(ERR_GENERAL_ERROR, true, (a), (b), (msg), ##__VA_ARGS__)


#else /* NOINVARIANT */

#define inv(expr, msg, ...)       (expr)
#define invraise(expr, msg, ...)  (expr)
#define inv2(a, b, msg, ...)      ((a) == (b))
#define inv2raise(a, b, msg, ...) ((a) == (b))

#endif /* NOINVARIANT */

// ── Argument-count validators ────────────────────────────────────────

/**
 * @brief Check that `argc >= min_argc`.
 *
 * @precondition argc must be in scope (typically inside main()).
 * Returns 1 if enough arguments were provided, 0 otherwise (and prints
 * the message to stderr).
 */
#define check_arg(min_argc, msg, ...)                                 \
    ( (argc) < (min_argc)                                             \
        ? (fprintf(stderr, msg, ##__VA_ARGS__), 0)                    \
        : 1 )

/**
 * @brief Boolean check; on failure log and abort.
 *
 * The @p exception parameter is accepted for API compatibility but is
 * currently unused; the process is always terminated via abort().
 * Use for *expected* failure conditions (user error, bad state).
 * See error.h for details about exception.
 */
#define invfatal(exception, expr, msg, ...)      _invraise(exception, true, (expr), (msg), ##__VA_ARGS__)

#endif /* !CHECKER_H */
