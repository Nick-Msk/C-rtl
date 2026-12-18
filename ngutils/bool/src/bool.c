/**
 * @file bool.c
 * @brief Version array and functions.
 */

#include "bool.h"
#include <stddef.h>

/** @brief Array of version strings indexed by component, terminated with a NULL sentinel. */
static const char *const versions[] = {
    BOOL_VERSION,
    "0.1.0",
    NULL
};

const char *const *bool_versions(void) {
    return versions;
}

const char *bool_version(void) {
    return versions[0];
}
