"""Self-test bootstrap map: which params the runner writes into the
TEST db and where each value comes from. Pure data — no imports, so
db.py and tests/runner.py both read it without cycles.

value source: "name" -> MAIN params test.<name>; None -> literal.
MAIN track.* credentials (link/token/owner) are carried as-is.
"""
CARRY_MODULES = ("test", "track", "llm")

OVERRIDES: dict[tuple[str, str], tuple[str | None, str]] = {
    ("llm",   "url"):                  (None, ""),        # runner: stub URL
    ("llm",   "model_name"):           ("stub_model", "emulated"),
    ("track", "mode"):                 (None, "live"),
    ("track", "backend"):              (None, "gitea"),
    ("track", "gitea_dry_run"):        (None, "0"),
    ("track", "autoupload"):           (None, "1"),
    ("track", "gitea_repo"):           ("track_repo", "test-sandbox"),
    ("fix",   "verify_on_commit"):     (None, "1"),
    ("fix",   "verify_on_merge"):      (None, "1"),
    ("fix",   "verify_targets"):       ("verify_targets", "all-{project},run-{project}"),
    ("fix",   "keep_failed_worktree"): (None, "0"),
    # Applied twice: at init (llm.url skipped, stub not up yet) and per
    # case (stub url substituted). Single source for every TEST-db pin.
    ("test", "emulate"):             (None, "1"),
}

