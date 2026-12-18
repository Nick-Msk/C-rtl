/**
 * @file log.c
 * @brief Implementation of the file-based logging engine declared in @ref log.h.
 *
 * Thread-safe by design: all mutable state (FILE*, offset, module table,
 * format) is per-thread (__thread).  A shared inode registry (dev_t+ino_t,
 * mutex-protected) prevents the same file from being opened by two threads —
 * handles symlinks and hardlinks transparently.  The mutex is only held
 * during log_init / log_close (cold path); the hot path (log_msg) is lock-free.
 */

#include "log.h"

#include <stdio.h>
#include <time.h>
#include <string.h>
#include <stdarg.h>
#include <stdlib.h>
#include <ctype.h>
#include <pthread.h>
#include <sys/stat.h>
#include <errno.h>
#include <unistd.h>

/* ---------------------------------------------------------------------------------

					GENERAL LOGGING MODULE
API:
	loginit
	logclose
	logenter
	logret
	logerr
---------------------------------------------------------------------------------- */

// ── Tunables ─────────────────────────────────────────────────────────────────

/** Format string for the module-count line in saved files. */
#define 		TOTAL_MOD		"Total modules[%d]\n"

/** Format string for one module entry in saved files (output). */
#define 		MODULE_DESC		"Modname(%d) %63s : level[%d]\n"

/** Input variant with width-limited %19s to prevent buffer overflow on read. */
#define 		MODULE_DESC_IN	"Modname(%d) %63s : level[%d]\n"

/** Maximum length of the log file name buffer. */
enum { LOG_MAX_SZ = 4096 };			// better to use POSIX or SC limitation instead of this constant

/** Buffer size for the time string. */
enum { LOG_TIME_SZ = 100 };

/** Spaces added per indent level. */
static			const int		OFFSET_INC			= 4;

/** @brief Maximum offset value used for log-related calculations or limits. */
static			const int		LOG_MAX_OFFSET		= 1024;

/** @brief Maximum number of modules allowed in the system. */
static 			const int 		LOG_MAXMODS 		= 4096;

// ── File registry (prevents same-inode double-open across threads) ──────────

#define LOG_MAX_REGISTRY 64

/** @brief Tracks a single log file, recording its device, inode, file descriptor, and path for identification and lifecycle management. */
typedef struct {
    dev_t   st_dev;
    ino_t   st_ino;
    int     fd;             /* open stream fd; read as fallback key in log_close if fstat fails */
    char    path[LOG_MAX_SZ];
} LogFileEntry;

/** @brief Global registry array storing log file entries. */
static LogFileEntry       g_file_registry[LOG_MAX_REGISTRY];

/** @brief Tracks the number of currently registered file objects. */
static int                g_file_registry_count = 0;

/** @brief Mutex protecting the file registry. */
static pthread_mutex_t    g_file_registry_mtx = PTHREAD_MUTEX_INITIALIZER;

/**
 * @brief Check if inode is already registered. Must hold g_file_registry_mtx.
 */
static bool
registry_contains(const struct stat *st)
{
	for (int i = 0; i < g_file_registry_count; i++) {
		if (g_file_registry[i].st_dev == st->st_dev
		 && g_file_registry[i].st_ino == st->st_ino)
			return true;
	}
	return false;
}

/**
 * @brief Add entry to registry. Must hold g_file_registry_mtx.
 */
static bool
registry_add(const struct stat *st, int fd, const char *path)
{
	if (g_file_registry_count >= LOG_MAX_REGISTRY) {
		fprintf(stderr, "log: registry full (%d), cannot track %s\n",
		        LOG_MAX_REGISTRY, path);
		return false;
	}
	LogFileEntry *e = &g_file_registry[g_file_registry_count++];
	e->st_dev = st->st_dev;
	e->st_ino = st->st_ino;
	e->fd     = fd;
	strncpy(e->path, path, LOG_MAX_SZ - 1);
	e->path[LOG_MAX_SZ - 1] = '\0';
	return true;
}

/**
 * @brief Remove entry by (dev, ino). Must hold g_file_registry_mtx.
 *
 * Uses inode as the key (not fd) because the kernel reuses fd numbers:
 * a thread that called fclose() may have its fd reassigned to another
 * thread's open() before it calls remove — removing by fd would then
 * delete the *other* thread's entry.
 */
static void
registry_remove_by_inode(dev_t d, ino_t i)
{
	for (int k = 0; k < g_file_registry_count; k++) {
		if (g_file_registry[k].st_dev == d
		 && g_file_registry[k].st_ino == i) {
			g_file_registry[k] = g_file_registry[--g_file_registry_count];
			return;
		}
	}
}

// ── Global (per thread) state ─────────────────────────────────────────────────────────────

/** Current indentation offset (in spaces). */
static			__thread int			g_offset			= 0;			// current logging offset (per-thread)

/** Increment per indent level. */
static			__thread int			g_offset_inc		= OFFSET_INC;	// current offset increment (per-thread)

/** Current log file name (heap; 8 B pointer in TLS instead of 4 KiB array). */
static			__thread char		   *g_logname			= NULL;		// current logging file name (per-thread)

/** Open log stream (NULL = not initialised). */
static			__thread FILE		   *g_logfile			= 0;			// current logging file (per-thread)

/** Reusable time-string buffer (avoids malloc per call). */
static			__thread char			g_time_buf[LOG_TIME_SZ]; // buffer for time print (per-thread)

/** Number of entries in g_modules (including the sentinel). */
static			__thread int			g_modcount			= 1;			// count of registered modules (per-thread)

/** Fallback module used when no explicit list is loaded (shared, read-only). */
static          LogModlevel		def_mod				= MOD(DEFAULT_MOD, LOGALL); // structure for default module

/** Pointer to the active module array (either &def_mod or heap). */
static			__thread LogModlevel   *g_modules			= &def_mod;		// array of registered modules (per-thread)

/** Global on/off switch. */
static			__thread bool			g_logon_mode		= true;			// program switch on/off mode (per-thread)

/** Current preambule format (TODO: should be per-module). */
static			__thread LogFormat		g_format_schema		= LOG_FORMAT_ALL; // preambule format (per-thread)

/* ─────────────────────────────────────────────────────────────────────────
 * Version
 * ───────────────────────────────────────────────────────────────────────── */

/** @brief Array of historical version strings, with the current version (computed from macros) at index 0 and a NULL terminator. */
static const char *const versions[] = {
	LOG_VERSION,   /* current — always computed from macros */
	"0.1.0",
	NULL
};

const char *const *log_versions(void) {
    return versions;
}

const char *log_version(void) {
    return versions[0];
}

// ── Internal utilities ───────────────────────────────────────────────────────

/**
 * @brief Fill @a g_time_buf with "HH:MM:SS" and return it.
 * @return Pointer to the internal buffer (valid until next call).
 */
static __thread time_t g_cached_time = 0;

/** @brief Returns the current local time as a static "HH:MM:SS" string, caching repeated calls within the same second.
 *
 * @return A pointer to a static buffer containing the formatted local time,
 *         or "--:--:--" if the time could not be determined.
 */
static inline const char *
print_time(void)
{
	time_t t = time(0);
	if (t == g_cached_time)
		return g_time_buf;
	g_cached_time = t;
	struct tm now;
	if (!localtime_r(&t, &now)) {
		snprintf(g_time_buf, LOG_TIME_SZ, "--:--:--");
		return g_time_buf;
	}
	strftime(g_time_buf, LOG_TIME_SZ, "%H:%M:%S", &now);
	return g_time_buf;
}

/**
 * @brief Comparator for bsearch/qsort on LogModlevel by module name.
 * @return <0, 0, or >0 in strcmp fashion.
 */
static int
cmp(const void *v1, const void *v2)
{
	const LogModlevel *m1 = v1, *m2 = v2;
	return strcmp(m1->module, m2->module);
}

/**
 * @brief Comparator for bsearch/qsort on LogModlevel by module name.
 * @return <0, 0, or >0 in strcmp fashion.
 */
static bool
modlist_has_duplicates(const LogModlevel *list, int cnt)
{
	for (int i = 1; i < cnt; i++)
			if (strcmp(list[i].module, list[i - 1].module) == 0)
				return true;
	return false;
}

/**
 * @brief Look up a module's level by name.
 * @param module  Module name to search for.
 * @return The module's Loglevel, or -1 if not found.
 * @note Requires g_modules to be initialised and sorted.
 */
static int
getlevel(const char *module)
{
	if (strlen(module) >= MAX_MODULE)
		return -1;
	LogModlevel tmp;
	memset(&tmp, 0, sizeof(tmp));
	strncpy(tmp.module, module, MAX_MODULE - 1);
	LogModlevel *m = bsearch(&tmp, g_modules, g_modcount, sizeof(LogModlevel), cmp);
	if (m)
		return (int)m->level;
	else
		return -1;
}

/**
 * @brief Reset the module table to the built-in default.
 * @note Does NOT free g_modules — caller must call log_modclear() first
 *       if the array is heap-allocated.
 */
static void
resetmod(void)
{
	g_modules = &def_mod;		//  what about free???
	g_modcount = 1;
}

/**
 * @brief Emit the preambule (indent + file/func/line + action tag + time).
 *
 * Also adjusts @a g_offset based on @a act (ENTER increments,
 * LEAVE/ERR decrements). Returns false (and skips the message) when
 * the module level is insufficient or logging is switched off.
 *
 * @param act       LogAction flags (LOG_SIMPLE / LOG_NONEWLINE already stripped).
 * @param lv        Level multiplier (interpreted per act type).
 * @param msglevel  Minimum level required (currently always LOGALL).
 * @param modname   Module name.
 * @param filename  Source file.
 * @param funcname  Function name.
 * @param lineno    Line number.
 * @return true if the message should be printed, false to suppress.
 */
static bool
log_preambule(
	LogAction            act,
	int                  lv,                // current indentation offset in spaces (used directly as print width)
	Loglevel             msglevel,          // level of logging type, always = LOGALL now
	const char *restrict modname,
	const char *restrict filename,
	const char *restrict funcname,
	int                  lineno
)
{
	const char *act_msg;
	// parse action to determine what to do
	bool    	simple          = act & LOG_SIMPLE;     // simple means just flat message
	bool    	no_preambule    = act & LOG_NOPREAMBULE;

	act &= ~LOG_SIMPLE;
	act &= ~LOG_NOPREAMBULE;

	if (g_logfile == NULL) {
		fprintf(stderr, "log: not initialized\n");
		return false;
	}
	if (!modname)  modname  = DEFAULT_MOD;
	if (!funcname) funcname = "";
	if (!filename) filename = "";
	int modlevel = getlevel(modname);
	if (modlevel < 0) {
		return false;
	}
	if (modlevel < msglevel) {
		return false;
	}
	/* NOTE: msglevel is always LOGALL from public macros, so the check
	 * above only suppresses when the module level is below LOGALL (i.e.
	 * LOGOFF/LOGERR/LOGWARN all suppress).  There is no per-message
	 * severity filtering; the module level acts as a binary on/off. */

	switch(act)
	{
		case LOG_ENTER:
			lv = g_offset;  // that is why we need g_offset
			if (!simple) {
				if (g_offset < 0) {
					fprintf(stderr, "log: negative g_offset %d for ENTER\n", g_offset);
					return false;
				}
				g_offset += g_offset_inc;
				if (g_offset > LOG_MAX_OFFSET)
					g_offset = LOG_MAX_OFFSET;
			}
			act_msg = "ENTER";
		break;
		case LOG_LEAVE: case LOG_ERR:
			if (!simple) {
				if (lv < g_offset_inc) {
					fprintf(stderr, "log: lv %d < offset_inc %d for LEAVE/ERR\n", lv, g_offset_inc);
					return false;
				}
				g_offset = lv -= g_offset_inc;
				if (g_offset < 0) g_offset = 0;
			} else
				lv = g_offset;
			act_msg = (act == LOG_LEAVE) ? "LEAVE" : "ERROR";
		break;
		case LOG_MSG:
			if (!simple)
				g_offset = lv;
			else
				lv = g_offset;
			act_msg = "";
		break;
		default:
			fprintf(stderr, "Preambule: Incorrect act = [%d]\n", act);
			return false;
	}
	if (lv < 0) {
		fprintf(stderr, "log: negative indent %d\n", lv);
		return false;
	}

	if (!g_logon_mode)
		return false;

	if (!no_preambule)
	{
		switch(g_format_schema)     // TODO: it should be for module, but not global
		{
			case LOG_FORMAT_EMPTY:
			break;
			case LOG_FORMAT_ALL:
				if (*act_msg)
					fprintf(g_logfile, "%*s[%s:%s:%s(%d)]:%s(%s): ", lv, "", (strcmp(modname, DEFAULT_MOD) == 0) ? "": modname,
						 filename, funcname, lineno, act_msg, print_time());
				else
					fprintf(g_logfile, "%*s[%s:%s:%s(%d)]:%s: ", lv, "", (strcmp(modname, DEFAULT_MOD) == 0) ? "": modname,
						 filename, funcname, lineno, print_time());
			break;
			case LOG_FORMAT_SIMPLE:
				if (*act_msg)
					fprintf(g_logfile, "%*s[%s(%s): ", lv, "", act_msg, print_time());
				else
					fprintf(g_logfile, "%*s[%s: ", lv, "", print_time());
			break;
			case LOG_FORMAT_ONLY_FUNC:
				fprintf(g_logfile, "%*s[%s(%d)]:%s%c ", lv, "", funcname, lineno, act_msg, *act_msg != '\0' ? ':' : ' ');
			break;
			case LOG_FORMAT_ONLY_TIME:
				if (*act_msg)
					fprintf(g_logfile, "%*s[%s(%d)]:%s(%s): ", lv, "", funcname, lineno, act_msg, print_time());
				else
					fprintf(g_logfile, "%*s[%s(%d)]:%s: ", lv, "", funcname, lineno, print_time());
			break;
			case LOG_FORMAT_ONLY_FILE:
				fprintf(g_logfile, "%*s[%s:%s(%d)]:%s%c ", lv, "", (strcmp(modname, DEFAULT_MOD) == 0) ? "": modname, filename, lineno, act_msg, *act_msg != '\0' ? ':' : ' ');
			break;
			default:
				fprintf(stderr, "Logger: Incorrect format schema [%d]\n", g_format_schema);
			break;
		 }
	}
	if (ferror(g_logfile))
		return false;
	return true;
}

// ── Module list management ───────────────────────────────────────────────────

/**
 * @brief Register a null-sentinel-terminated module list.
 *
 * Allocates a private copy (sorted by name). Fails if modules are already
 * loaded (call log_modclear() first) or if the list is empty.
 *
 * @param modlist  Array of LogModlevel terminated by level == _LOGSTOP.
 * @return true on success.
 */
bool
log_modinit(const LogModlevel *modlist)
{
	FILE   *out = g_logfile ? g_logfile : stderr;
	int		cnt = 0;

	if (g_modules != &def_mod)
	{
		fprintf(out, "Modules are already loaded, run log_modclear before\n");
		return false;
	}

	if (!modlist)	// no modules, use DEF_MODULE
		return true;

	// determine size (bounded to prevent OOB if sentinel is missing)
	while (cnt < LOG_MAXMODS && modlist[cnt].level >= 0) {
		if (!modlist[cnt].module[0]) {
			fprintf(out, "Empty module name in module list\n");
			return false;
		}
		cnt++;
	}

	if (cnt == 0 || cnt >= LOG_MAXMODS)	// invalid: empty or no sentinel found
		return false;

	if (!(g_modules = malloc((size_t)cnt * sizeof(LogModlevel))))
	{
		fprintf(out, "Unable to allocate memory for module list (%zu)\n", (size_t)cnt * sizeof(LogModlevel));
		return false;
	}
	// copy data
	for (int i = 0; i < cnt; i++)
		 g_modules[i] = modlist[i];

	g_modcount = cnt;

	if (modlist_has_duplicates(g_modules, g_modcount)) {
		fprintf(out, "Duplicate module name in module list\n");
		free(g_modules);
		g_modules = &def_mod;
		g_modcount = 1;
		return false;
	}

	// sort data by module name
	qsort(g_modules, g_modcount, sizeof(LogModlevel), cmp);
	return true;
}

/**
 * @brief Free the heap-allocated module list and restore the default.
 * Safe to call when already in default state.
 */
void
log_modclear(void)
{
	if (g_modules != &def_mod)
		free(g_modules);
	resetmod();
}

/**
 * @brief Write the current module table to a text file.
 * @param name  Destination path.
 * @return true on success.
 */
bool
log_modsave(const char *name)
{
	FILE 	*f = fopen(name, "w");
	if (!f)
	{
		fprintf(stderr, "Unable to open %s for write\n", name);
		return false;
	}

	if (fprintf(f, TOTAL_MOD, g_modcount) < 0)
	{
		fclose(f);
		return false;
	}
	for (int i = 0; i < g_modcount; i++)
		if (fprintf(f, MODULE_DESC, i, g_modules[i].module, g_modules[i].level) < 0)
		{
			fclose(f);
			return false;
		}

	if (ferror(f)) {
		fclose(f);
		return false;
	}
	return fclose(f) == 0;
}

/**
 * @brief Load a module table previously saved by log_modsave().
 *
 * Replaces any existing heap-allocated list. On parse error the table
 * is rolled back to the default.
 *
 * @param name  Source path.
 * @return true on success.
 */
bool
log_modload(const char *name)
{
	FILE * f = fopen(name, "r");
	if (!f)
	{
		fprintf(stderr, "Unable to open %s for read\n", name);
		return false;
	}

	int  modcnt = 0;
	int  cnt = fscanf(f, TOTAL_MOD, &modcnt);
	if (cnt < 1)
	{
		fprintf(stderr, "Unable to read number of modules (by pattern [%s])\n", TOTAL_MOD);
		fclose(f);
		return false;
	}

	log_modclear(); // free old heap array + reset g_modcount
	
	if (modcnt < 1 || modcnt > LOG_MAXMODS)
	{
		fprintf(stderr, "Bad module count %d\n", modcnt);
		fclose(f);
		return false;
	}
	if (!(g_modules = malloc((size_t)modcnt * sizeof(LogModlevel))))
	{

		fprintf(stderr, "Unable to allocate memory for module list (%zu)\n", (size_t)modcnt * sizeof(LogModlevel));
		fclose(f);
		return false;
	}
	for (int i = 0; i < modcnt; i++)
	{
		int	lv, idx;
		if (fscanf(f, MODULE_DESC_IN, &idx, g_modules[i].module, &lv) < 3 || idx != i || lv > (int)LOGALL || lv < (int)LOGOFF || !g_modules[i].module[0])
		{
			fprintf(stderr, "Wrong input in line %d (by pattern [%s])\n", i + 1, MODULE_DESC_IN);
			fclose(f);
			log_modclear();
			return false;
		}
		g_modules[i].level = lv;
	}
	g_modcount = modcnt;
	if (modlist_has_duplicates(g_modules, g_modcount)) {
		fprintf(stderr, "Duplicate module name in %s\n", name);
		fclose(f);
		log_modclear();
		return false;
	}
	qsort(g_modules, g_modcount, sizeof(LogModlevel), cmp);
	fclose(f);

	return true;
}

// ── Lifecycle ────────────────────────────────────────────────────────────────

/**
 * @brief Open the log file and configure buffering/format.
 *
 * Sets the stream to fully buffered (_IOFBF, 64 KiB). Safe to call multiple times —
 * subsequent calls are no-ops if already initialised.
 *
 * @param logname   File path (NULL = use current g_logname).
 * @param append    true = append mode ("a"), false = truncate ("w").
 * @param logformat Preambule format to apply.
 * @return true on success.
 */
bool
log_init(const char *restrict logname
	   , bool 				  append
	   , LogFormat			  logformat
	   )
{
	if (log_isinit()) {
		if (logname && g_logname && strcmp(g_logname, logname) == 0) {
			log_format(logformat);
			return true;
		}
		log_close();
	}

	if (logname) {
		free(g_logname);
		g_logname = NULL;
		size_t len = strlen(logname);
		if (len >= LOG_MAX_SZ)
			len = LOG_MAX_SZ - 1;
		g_logname = malloc(len + 1);
		if (!g_logname) {
			fprintf(stderr, "log: unable to allocate name buffer\n");
			return false;
		}
		memcpy(g_logname, logname, len);
		g_logname[len] = '\0';
	}
	
	const char *path = g_logname ? g_logname : "default.log";

/*
 * TOCTOU-safe registry check:
 *  1. fopen under mutex (creates the file if needed — no separate stat/open).
 *  2. fstat the opened fd to get the *real* inode.
 *  3. registry_contains on the real inode — catches races with other threads.
 *  4. registry_add only after the check passes.
 */
	pthread_mutex_lock(&g_file_registry_mtx);

	FILE *f = fopen(path, append ? "a" : "w");
	if (!f) {
		pthread_mutex_unlock(&g_file_registry_mtx);
		return false;
	}

	struct stat st;
	if (fstat(fileno(f), &st) < 0) {
		fclose(f);
		pthread_mutex_unlock(&g_file_registry_mtx);
		return false;
	}

	if (registry_contains(&st)) {
		fclose(f);
		pthread_mutex_unlock(&g_file_registry_mtx);
		fprintf(stderr, "log: file %s (dev=%lu ino=%lu) already open by another thread\n",
		        path, (unsigned long)st.st_dev, (unsigned long)st.st_ino);
		return false;
	}

	if (!registry_add(&st, fileno(f), path)) {
		fclose(f);
		pthread_mutex_unlock(&g_file_registry_mtx);
		return false;
	}

	g_logfile = f;
	pthread_mutex_unlock(&g_file_registry_mtx);

	/* Outside mutex: per-thread write + possible fprintf(stderr). */
	if (!log_format(logformat)) {
		log_close();
		return false;
	}

	if (setvbuf(g_logfile, NULL, _IOFBF, 65536) != 0)		// unable to setup buffered mode, put warning
		fprintf(g_logfile, "WARNING: unable to setup buffered mode!\n");
	return true;
}

bool
log_mkdir(const char *dir)
{
    if (!dir || !*dir)
        return false;
    if (mkdir(dir, 0755) == 0)
        return true;
    if (errno != EEXIST)
        return false;
    struct stat st;
    return stat(dir, &st) == 0 && S_ISDIR(st.st_mode);
}

bool
log_initf(bool append, LogFormat typ,
          const char *restrict dir,
          const char *restrict filename_fmt, ...)
{
    char    filename[LOG_MAX_SZ];
    va_list ap;

    va_start(ap, filename_fmt);
    int nf = vsnprintf(filename, sizeof filename, filename_fmt, ap);
    va_end(ap);

    if (nf < 0 || nf >= (int)sizeof filename) {
        fprintf(stderr, "log_initf: filename too long or format error\n");
        return false;
    }

    char path[LOG_MAX_SZ];
    int  np;
    if (dir && *dir)
        np = snprintf(path, sizeof path, "%s/%s", dir, filename);
    else
        np = snprintf(path, sizeof path, "%s", filename);

    if (np < 0 || np >= (int)sizeof path) {
        fprintf(stderr, "log_initf: path too long\n");
        return false;
    }

    return log_init(path, append, typ);
}

bool
log_init_bypid(const char *restrict dir, const char *restrict base,
              bool append, LogFormat typ)
{
    if (base && *base && strchr(base, '/')) {
        fprintf(stderr, "log_init_bypid: base must not contain '/'\n");
        return false;
    }
    return log_initf(append, typ, dir,
                     "%s_%d.log",
                     (base && *base) ? base : "log",
                     (int) getpid());
}

/** @return true if the log file is currently open. */
bool
log_isinit(void)
{
	return g_logfile != 0;
}

/** @return The active FILE* stream, or NULL if not initialised. */
FILE *
log_file(void)
{
	return g_logfile;
}

/**
 * @brief Close the log file, reset format, and free the module table.
 * Safe to call when not initialised.
 */
void
log_close(void)
{
	// close logfile
	if (g_logfile) {
		/* fstat BEFORE fclose — the fd is valid while the stream is open.
		 * After fclose the fd number can be reused by another thread,
		 * so we capture the inode first, close, then remove by inode. */
		struct stat st;
		if (fstat(fileno(g_logfile), &st) == 0) {
			fclose(g_logfile);
			pthread_mutex_lock(&g_file_registry_mtx);
			registry_remove_by_inode(st.st_dev, st.st_ino);
			pthread_mutex_unlock(&g_file_registry_mtx);
		} else {
			int fd = fileno(g_logfile);
			pthread_mutex_lock(&g_file_registry_mtx);
			for (int k = 0; k < g_file_registry_count; k++) {
				if (g_file_registry[k].fd == fd) {
					g_file_registry[k] = g_file_registry[--g_file_registry_count];
					break;
				}
			}
			pthread_mutex_unlock(&g_file_registry_mtx);
			fclose(g_logfile);
		}
	}
	g_logfile = NULL;			// must be NULL when not initialized
	g_format_schema = LOG_FORMAT_ALL;
	g_offset = 0;			// reset indentation
	g_offset_inc = OFFSET_INC;
	g_logon_mode = true;		// reset on/off switch
	// free modules
	log_modclear();
	free(g_logname);
	g_logname = NULL;
}

/**
 * @brief Current indentation offset (in spaces).
 * @return Number of spaces to prefix the next message.
 */
int
log_offset(void)
{
	return g_offset;
}

/**
 * @brief Globally enable or disable all logging.
 * @param logon_mode  true = on, false = off.
 * @return The previous state (as int).
 */
int
log_prog_switch(bool logon_mode)
{
	int prev = g_logon_mode;
	g_logon_mode = logon_mode;
	return prev;}

/**
 * @brief Set the global preambule format.
 * @param lf  Desired LogFormat.
 * @return true if accepted, false if out of range.
 */
bool
log_format(LogFormat lf)
{
	if (lf < LOG_FORMAT_EMPTY || lf > LOG_FORMAT_ONLY_TIME)
	{
		fprintf(stderr, "Logger: Unable to setup log format to %d\n", lf);
		return false;
	}
	g_format_schema = lf;
	return true;
}


// ── Core message functions ───────────────────────────────────────────────────

/**
 * @brief Emit one formatted log message (printf-style variadic).
 *
 * Convenience wrapper around @ref log_msg_ap that starts and ends the
 * va_list automatically.
 *
 * @param act       LogAction flags.
 * @param lv        Level / indent hint.
 * @param msglevel  Minimum level (always LOGALL for now).
 * @param modname   Module name.
 * @param filename  `__FILE__`.
 * @param funcname  `__func__`.
 * @param lineno    `__LINE__`.
 * @param msg       printf format string.
 * @param ...       Format arguments.
 * @return Current g_offset on success, -1 on I/O failure.
 */
int
log_msg(LogAction            act,
        int                  lv,                // offset of logging (must be mutlipied to g_offset_inc to make effective level)
        Loglevel             msglevel,          // level of logging type, always = LOGALL now
        const char *restrict modname,
        const char *restrict filename,
        const char *restrict funcname,
        int                  lineno,
        const char *restrict msg,
        ...
       )
{
	va_list		ap;
	va_start(ap, msg);
	int ret = log_msg_ap(act, lv, msglevel, modname, filename, funcname, lineno, msg, ap);
	va_end(ap);
	return ret;
}

/**
 * @brief Emit one formatted log message (va_list variant).
 *
 * This is the single real log-output function. It:
 *  1. Auto-initialises the log file if not yet open (returns -1 when no log name is known).
 *  2. Calls @ref log_preambule (which may suppress the message).
 *  3. Calls vfprintf with the user format.
 *  4. Appends a newline unless LOG_NONEWLINE is set.
 *
 * @param act       LogAction flags.
 * @param lv        Level / indent hint.
 * @param msglevel  Minimum level (always LOGALL for now).
 * @param modname   Module name.
 * @param filename  `__FILE__`.
 * @param funcname  `__func__`.
 * @param lineno    `__LINE__`.
 * @param msg       printf format string (may be NULL).
 * @param ap        Pre-started va_list; caller is responsible for va_end().
 * @return Current g_offset on success, -1 on failure.
 */
int
log_msg_ap(
		LogAction            act,
		int					 lv,				// offset of logging (must be mutlipied to g_offset_inc to make effective level)
		Loglevel			 msglevel,			// level of logging type, always = LOGALL now
		const char *restrict modname,
		const char *restrict filename,
		const char *restrict funcname,
		int 				 lineno,
		const char *restrict msg,
		va_list				 ap
	   )
{
	if (!g_logfile && !g_logname)
		return -1;
	if (!g_logfile && !log_init(0, false, g_format_schema))
		return -1;

	bool    no_newline 		= (act & LOG_NONEWLINE) != 0;
	act	&= ~LOG_NONEWLINE;

	if (!log_preambule(act, lv, msglevel, modname, filename, funcname, lineno)) {
		if (g_logfile && ferror(g_logfile)) {
			clearerr(g_logfile);
			return -1;
		}
		return g_offset;
	}

	if (msg) // print user message if any
		if (vfprintf(g_logfile, msg, ap) < 0)
			return -1;

	if (!no_newline)
		if (fputc('\n', g_logfile) == EOF)
			return -1;

	fflush(g_logfile);
	return g_offset;
}

/**
 * @brief Dump a raw byte buffer to the log (hex-ish printable dump).
 *
 * Prints digits as-is, other bytes as characters. Always appends a newline.
 *
 * @note Uses a range check (c <= 9) for a simple printable-digit filter.
 *
 * @param act       LogAction flags.
 * @param lv        Level / indent hint.
 * @param msglevel  Minimum level.
 * @param modname   Module name.
 * @param filename  `__FILE__`.
 * @param funcname  `__func__`.
 * @param lineno    `__LINE__`.
 * @param bytes     Pointer to the buffer to dump.
 * @param sz        Number of bytes.
 * @return sz+1 on success, -1 if preambule suppressed the output.
 */
int
log_numbers(LogAction            act,
            int                  lv,         		// level of logging (must be mutlipied to g_offset_inc to make effective level)
            Loglevel             msglevel,          // level of logging type, always = LOGALL now
            const char *restrict modname,
            const char *restrict filename,
            const char *restrict funcname,
            int                  lineno,
            const char *restrict bytes,
            int                  sz
            )
{
	act &= ~LOG_NONEWLINE;
	if (!g_logfile && !g_logname)
		return -1;
	if (!g_logfile && !log_init(0, false, g_format_schema))
		return -1;
	if (!log_preambule(act, lv, msglevel, modname, filename, funcname, lineno)) {
		if (g_logfile && ferror(g_logfile))
			clearerr(g_logfile);
		return -1;
	}

	// print only valuable data for now
	if (sz < 0 || (!bytes && sz > 0))
		return -1;
	for (int i = 0; i < sz; i++)
	{
		unsigned char 	c = bytes[i];
		if (c <= 9) {
			if (putc(c + '0', g_logfile) == EOF)
				return -1;
		} else {
			if (putc(c, g_logfile) == EOF)
				return -1;
		}
	}
	if (fputc('\n', g_logfile) == EOF)
		return -1;
	if (fflush(g_logfile) != 0)
		return -1;
	return sz + 1;
}
