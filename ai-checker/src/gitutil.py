"""List and delete ai-checker fix branches.

Safety model:
  - By default, only branches already merged into HEAD are deleted
    (git branch -d). Unmerged branches are listed but preserved.
  - --force / FORCE=1 flips to git branch -D (delete regardless).
  - --dry-run / DRY_RUN=1 prints the plan without touching git.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

import db
from common import handle_error, rel_display
from paths import MODULE_ROOT, ProjectPaths

GIT_NAMESPACE = "ai-baseline"
_IDENT = ".fixtree.json"

@dataclass(frozen=True)
class FixTreeId:
    """Идентичность узла дерева git-артефактов.
    Передаётся параметрами; из имён каталогов НЕ восстанавливается."""
    pp: ProjectPaths
    module: str = MODULE_ROOT
    runid: int = 0
    chunk_id: int = 0
    local_id: int = 0
    fix_runid: int = 0
    seq: int = 0
    ticket_id: int | None = None
    engine: str = ""
    has_git: bool = True        # ФИЗИЧЕСКИЙ: в целевом репо есть .git

    @property
    def project(self) -> str:
        return self.pp.name

    @property
    def level(self) -> str:
        if not self.runid:
            return "root"
        return "fix" if (self.chunk_id or self.local_id) else "baseline"

    @property
    def isgittree(self) -> bool:
        """СТРУКТУРНЫЙ: узел отображается в ref. Корень — только namespace."""
        return self.level != "root"

    @property
    def _seg(self) -> str:
        return "" if self.module == MODULE_ROOT else f"{self.module}-"

    @property
    def ref(self) -> str | None:
        if not self.isgittree:
            return None
        stem = f"{GIT_NAMESPACE}/{self.project}-{self._seg}c{self.runid}"
        if self.level == "baseline":
            return stem
        t = f"t{self.ticket_id}-" if self.ticket_id else ""
        return (f"{stem}-{t}f{self.fix_runid}-{self.seq}"
                f"/{self.chunk_id}-{self.local_id}")

    @property
    def path(self) -> Path:
        if self.level == "root":
            return self.pp.mergearea_path
        if self.level == "baseline":
            return self.pp.baseline_container(self.module, self.runid)
        return self.pp.fix_worktree_path(
            self.module, self.runid, self.chunk_id, self.local_id)

    @property
    def parent(self) -> FixTreeId | None:
        if self.level == "root":
            return None
        if self.level == "baseline":
            return FixTreeId(self.pp, engine=self.engine, has_git=self.has_git)
        return FixTreeId(self.pp, self.module, self.runid,
                         engine=self.engine, has_git=self.has_git)

    def child(self, chunk_id: int, local_id: int, *,
              fix_runid: int, seq: int,
              ticket_id: int | None = None) -> FixTreeId:
        if self.level != "baseline":
            raise ValueError("fix nodes hang off a baseline")
        return replace(self, chunk_id=chunk_id, local_id=local_id,
                       fix_runid=fix_runid, seq=seq, ticket_id=ticket_id)

def _write_ident(wt: Path, tid: FixTreeId) -> None:
    try:
        (wt / _IDENT).write_text(json.dumps(asdict(tid)), encoding="utf-8")
    except OSError:
        pass

def _read_ident(wt: Path) -> FixTreeId | None:
    p = wt / _IDENT
    if not p.is_file():
        return None
    try:
        return FixTreeId(**json.loads(p.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, TypeError, KeyError):
        return None


def _keep_failed() -> bool:
    try:
        import db
        return bool(db.get_param("fix", "keep_failed_worktree", False))
    except Exception:  # noqa: BLE001
        return False


def quarantine_fix_worktree(tid: FixTreeId, 
                            wt: Path,
                            branch: str, 
                            sha: str) -> Path:
    """Keep a failed fix worktree for inspection: harvest logs, detach
    HEAD (failed commit stays reachable inside the quarantine), move
    the dir aside so retries recreate the original path and reuse the
    branch. Drop later: git worktree remove --force <path>."""

    for p in harvest_fix_logs(tid, wt):
        print(f"  LOG      {rel_display(p)}", file=sys.stderr)
    git_in(wt, "checkout", "--detach", check=False)
    git("branch", "-D", branch, check=False)   # label free for retry
    if branch_exists(branch):
        print(f"  warn: branch {branch} still holds the failed commit; "
              f"delete manually: git branch -D {branch}", file=sys.stderr)
        
    dst = wt.with_name(wt.name + "-failed")
    i = 1
    while dst.exists():
        dst = wt.with_name(f"{wt.name}-failed.{i}")
        i += 1
    r = git("worktree", "move", "--force", str(wt), str(dst), check=False)
    if r.returncode != 0:
        print(f"  warn: worktree move failed ({r.stderr.strip()}); "
              f"removing instead", file=sys.stderr)
        remove_fix_worktree(wt)
        git("branch", "-D", branch, check=False)
        return wt
    print(f"  KEPT     {rel_display(dst)} @ {sha or '?'} — "
          f"inspect: git show {sha or '?'}; "
          f"drop: git worktree remove --force \"{dst}\"",
          file=sys.stderr)
    return dst

def _area() -> Path:
    """mergearea ТЕКУЩЕГО проекта. instance property, не ClassVar."""
    return ProjectPaths.current().mergearea_path

def baseline_branch_name(module: str, runid: int) -> str:
    """MODULE_ROOT не может быть компонентом git-ref: git запрещает
    компонент, начинающийся с '.'. Одиночный модуль = ОТСУТСТВИЕ
    сегмента, а не подстановка: '-c9' с ведущим дефисом git съест
    как флаг."""
    seg = "" if module == MODULE_ROOT else f"{module}-"
    return f"ai-baseline/{seg}c{runid}"

def mergearea_path(module: str, runid: int) -> Path:
    return ProjectPaths.current().baseline_container(module, runid)

def git_in(cwd: Path, *args: str, input: str | None = None,
           check: bool = True) -> subprocess.CompletedProcess:
    """git в конкретном воркдереве (не в ROOT)."""
    return subprocess.run(["git", *args], cwd=cwd, text=True, input=input,
                          capture_output=True, check=check)

def repo_root() -> Path:
    r = git("rev-parse", "--show-toplevel", check=False)
    if r.returncode != 0:
        raise RuntimeError("not a git repository")
    return Path(r.stdout.strip()).resolve()


def work_prefix() -> Path:
    """ROOT relative to the git toplevel. Worktrees mirror the TOPLEVEL,
    not ROOT, so every ROOT-relative path needs this prefix inside a
    worktree."""
    return (ProjectPaths.current().repo_path.resolve()
            .relative_to(repo_root()))

def head_sha() -> str:
    r = git("rev-parse", "HEAD", check=False)
    if r.returncode != 0:
        raise RuntimeError("not a git repository (or no commits yet)")
    return r.stdout.strip()


def _engine_of(module: str) -> str:
    try:
        return db.project_engine(module)
    except Exception:  # noqa: BLE001
        return ""

def harvest_fix_logs(
    wt: Path, 
    module: str, 
    engine: str
) -> list[Path]:
    """
    Copy build/test logs from worktree to persistent location.
    
    Args:
        wt: worktree path
        module: module name (for destination path)
        engine: engine type (for destination path)
    """
    pp = ProjectPaths.current()
    dst_dir = pp.fix_logs_path(module, engine)
    try:
        dst_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        handle_error(exc, f"  warn: ccreate dir {dst_dir.name}");
        return []
    saved: list[Path] = []
    log_subdir = wt / "logs"
    if log_subdir.is_dir():
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        for log in log_subdir.glob("*.log"):
            dst = dst_dir / f"{ts}_{log.name}"
            try:
                shutil.copy2(log, dst)
                saved.append(dst)
            except OSError as exc:
                handle_error(exc, f"  warn: cannot save log {log.name}: {exc}")
                return []
    return saved


def fix_worktree_path(tid: FixTreeId) -> Path:
    return ProjectPaths.current().fix_worktree_path(
        tid.module, tid.runid, tid.chunk_id, tid.local_id)


def ensure_baseline_branch(module: str, runid: int, sha: str,
                           *, reset: bool = False) -> str:
    """Pin baseline branch at `sha` without checking out a worktree."""
    branch = baseline_branch_name(module, runid)
    if reset or not branch_exists(branch):
        r = git("branch", "-f", branch, sha, check=False)
        if r.returncode != 0:
            raise RuntimeError(f"cannot pin baseline: {r.stderr.strip()}")
    return branch


def ensure_fix_worktree(tid: FixTreeId, 
                        branch_name: str,
                        base_sha: str | None = None) -> Path:
    """Mount an isolated worktree for a single fix branch."""

    wt = fix_worktree_path(tid)
    if (wt / ".git").exists():
        return wt
    wt.parent.mkdir(parents=True, exist_ok=True)
    if wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
    git("worktree", "prune", check=False)

    if branch_exists(branch_name):
        r = git("worktree", "add", str(wt), branch_name, check=False)
    else:
        if not base_sha:
            raise RuntimeError(f"branch {branch_name} missing and no base_sha given")
        r = git("worktree", "add", "-b", branch_name, str(wt), base_sha, check=False)
    if r.returncode != 0:
        raise RuntimeError(f"fix worktree add failed: {r.stderr.strip()}")
    return wt


def remove_fix_worktree(wt: Path, tid: FixTreeId | None = None) -> list[Path]:
    """Harvest logs, then unmount and delete one fix worktree. Returns
    saved log paths. THE single teardown route — merge, reject and clean
    all get log preservation for free."""

    tid = tid or _read_ident(wt)
    saved: list[Path] = []
    if wt.exists():
        saved = harvest_fix_logs(tid, wt) if tid else []
        for p in saved:
            print(f"  LOG      {rel_display(p)}", file=sys.stderr)
    git("worktree", "remove", "--force", str(wt), check=False)
    if wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
    git("worktree", "prune", check=False)
    parent = wt.parent
    if parent.is_dir() and parent.parent == _area():
        try:
            next(parent.iterdir())
        except StopIteration:
            parent.rmdir()
    return saved


def remove_baseline(module: str, runid: int) -> None:
    """Remove all child fix worktrees, container dir, and baseline branch."""

    container = mergearea_path(module, runid)
    branch = baseline_branch_name(module, runid)
    if container.is_dir():
        for child in tuple(container.iterdir()):
            if child.is_dir():
                remove_fix_worktree(child)
        shutil.rmtree(container, ignore_errors=True)
        git("worktree", "prune", check=False)
    git("branch", "-D", branch, check=False)


def ensure_baseline(module: str, 
                    runid: int, 
                    sha: str,
                    reset: bool = False) -> tuple[str, Path]:
    """Pin the reviewed state: branch at `sha` + worktree. Idempotent and
    self-healing: reuses the branch, re-adds a missing worktree.
    Called by ai-check (sha=HEAD) and lazily by ai-fix for adopted reports
    (sha=report.base_sha)."""

    branch = baseline_branch_name(module, runid)
    path = mergearea_path(module, runid)
    wt_exists = (path / ".git").exists()

    if wt_exists and reset:
        r = git_in(path, "checkout", "-f", "-B", branch, sha, check=False)
        if r.returncode != 0:
            raise RuntimeError(f"cannot reset baseline worktree: {r.stderr.strip()}")
        return branch, path

    if reset or not branch_exists(branch):
        r = git("branch", "-f", branch, sha, check=False)
        if r.returncode != 0:
            raise RuntimeError(f"cannot pin baseline: {r.stderr.strip()}")
    if not (path / ".git").exists():
        _area().mkdir(parents=True, exist_ok=True)
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        git("worktree", "prune", check=False)
        r = git("worktree", "add", str(path), branch, check=False)
        if r.returncode != 0:
            raise RuntimeError(f"worktree add failed: {r.stderr.strip()}")
    elif reset:
        git_in(path, "checkout", "-f", branch, check=False)
    return branch, path


def dirty_files() -> set[str]:
    r = git("status", "--porcelain", check=False)
    out: set[str] = set()
    for line in r.stdout.splitlines():
        if len(line) <= 3:
            continue
        p = line[3:].strip()
        if " -> " in p:
            p = p.split(" -> ", 1)[1]
        out.add(p.strip('"'))
    return out


def merge_touched_files(branch: str) -> set[str]:
    r = git("diff", "--name-only", f"HEAD...{branch}", check=False)
    return {ln.strip() for ln in r.stdout.splitlines() if ln.strip()}

def git(*args: str, 
        input: str | None = None,
        check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], 
        cwd=ProjectPaths.current().repo_path, 
        text=True,
        input=input, 
        capture_output=True, 
        check=check)

def list_branches(prefix: str, 
                  check_run: int | None = None
          ) -> tuple[list[str], list[str]]:
    """Return (merged, unmerged) branches matching '<prefix>*'.

    check_run filters by the '-c<N>-' marker in the branch name
    (new format `ai-checker-<proj>-c<check>-f<fix>-<seq>/<chunk>-<local>`).
    Old branches (`ai-checker-<proj>-fix<N>-<seq>/...`) have no
    `-c<N>-` and are only listed when check_run is None.
    """
    current_r = git("rev-parse", "--abbrev-ref", "HEAD", check=False)
    current = current_r.stdout.strip() if current_r.returncode == 0 else ""
    if current == "HEAD":
        print("warn: detached HEAD; all branches treated as unmerged",
              file=sys.stderr)
        current = ""

    r = git("for-each-ref", "--format=%(refname:short)",
             "refs/heads/", check=False)
    if r.returncode != 0:
        print(f"warn: for-each-ref failed: {r.stderr.strip()}",
              file=sys.stderr)
        return [], []

    branches = [b.strip() for b in r.stdout.splitlines() if b.strip()]
    branches = [b for b in branches
                if b != current and b.startswith(prefix)]
    if check_run is not None:
        marker = f"-c{check_run}-"
        branches = [b for b in branches if marker in b]

    merged: list[str] = []
    unmerged: list[str] = []
    for b in branches:
        mb = git("merge-base", "--is-ancestor", b, "HEAD", check=False)
        if mb.returncode == 0:
            merged.append(b)
        else:
            unmerged.append(b)
    return merged, unmerged


def _print_list(label: str, branches: list[str]) -> None:
    if not branches:
        return
    print(f"\n{label} ({len(branches)}):")
    for b in branches:
        print(f"  {b}")

# ── clean-tree check ─────────────────────────────────────────────────
def git_clean_check() -> tuple[str, str]:
    """Verify we're in a git repo with a clean tree. Return (branch, HEAD sha)."""
    r = git("rev-parse", "--verify", "HEAD", check=False)
    if r.returncode != 0:
        sys.exit("ERROR: not a git repository (or no commits yet)")
    branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch == "HEAD":
        sys.exit("ERROR: detached HEAD, checkout a branch first")
    status = git("status", "--porcelain").stdout.strip()
    if status:
        sys.exit("ERROR: working tree is dirty. Commit or stash before "
                 "running with --apply.\n"
                 f"       Uncommitted changes:\n{status}")
    sha = git("rev-parse", "HEAD").stdout.strip()
    return branch, sha


def make_fix_branch_name(module: str, 
                         fix_runid: int, 
                         seq: int,
                         chunk_id: int, 
                         local_id: int,
                         check_runid: int = 0,
                         ticket_id: int | None = None) -> str:
    """ai-checker-<proj>-c<check>-f<fix>-<seq>/<chunk>-<local>

    - c<check>        = check-run (llmruns.runid, kind='check'),
                        which report this fix belongs to
    - f<fix>          = fix-run (llmruns.runid, kind='fix'),
                        which ai-fix invocation created it
    - <seq>           = per-fix-run sequence (1, 2, ...)
    - <chunk>-<local> = the finding key

    Filtering by check-run: `git branch --list 'ai-checker-<p>-c<N>-*'`.
    Filtering by fix-run:   `git branch --list 'ai-checker-<p>-*-f<N>-*'`.

    `check_runid=0` falls back to omitting the `c<N>` part
    (legacy reports with no llmruns entry).
    """
    parts = [f"ai-checker-{module}"]
    if ticket_id:
        parts.append(f"t{ticket_id}")
    if check_runid:
        parts.append(f"c{check_runid}")
    parts.append(f"f{fix_runid}-{seq}/{chunk_id}-{local_id}")
    return "-".join(parts)


# ── apply + commit ───────────────────────────────────────────────────
def _apply_edit(path: Path, old: str, new: str) -> bool:
    """Replace ALL occurrences of old with new (uniform-fix support).

    Callers (fix.validate_edits) already verified the count matches
    the LLM's expectation, so replace-all is safe here.
    """
    try:
        src = path.read_text(encoding="utf-8")
        if old not in src:
            return False
        path.write_text(src.replace(old, new), encoding="utf-8")
        return True
    except OSError:
        return False

def commit_one_fix(module: str, 
                   runid: int, 
                   chunk_id: int, 
                   local_id: int,
                   base_sha: str, 
                   branch_name: str,
                   edits: list[tuple[Path, str, str]], 
                   msg: str,
                   *, 
                   verify=None) -> tuple[str, Path]:
    """Create an isolated worktree at `base_sha`, commit edits, then run
    `verify(wt)` INSIDE that worktree. A patch that fails verification
    never survives: the finally-block removes the worktree and deletes
    the branch, so only green fix branches exist."""

    wt = ensure_fix_worktree(module, 
                             runid, 
                             chunk_id, 
                             local_id,
                             branch_name, 
                             base_sha=base_sha)
    ok = False
    prefix = work_prefix()
    sha = ""
    try:
        targets: list[Path] = []
        for path, old, new in edits:
            rel = str(str(path.relative_to(ProjectPaths.current().repo_path)))
            target = wt / prefix / rel
            targets.append(target)
            if not target.is_file():
                raise RuntimeError(f"file missing in worktree: {prefix / rel}")
            if not _apply_edit(target, old, new):
                raise RuntimeError(
                    f"apply_edit failed on {prefix / rel} "
                    f"(snippet not found at {base_sha[:7]})")
        r = git_in(wt, "add", "--", *[str(t) for t in targets], check=False)
        if r.returncode != 0:
            raise RuntimeError(f"git add failed: {r.stderr.strip()}")
        r = git_in(wt, "commit", "-F", "-", input=msg, check=False)
        if r.returncode != 0:
            raise RuntimeError(f"git commit failed: {r.stderr.strip()}")
        sha = git_in(wt, "rev-parse", "--short", "HEAD").stdout.strip()
        if not sha:
            raise RuntimeError("commit made but cannot resolve sha")
        if verify is not None:
            try:
                verify(wt)          # Raises -> ok stays False -> rollback
            except RuntimeError as exc:
                raise RuntimeError(
                    f"commit {sha} on {branch_name}: {exc}") from None
        ok = True
        return sha, wt
    finally:
        if not ok:
            if _keep_failed():
                quarantine_fix_worktree(wt, branch_name, sha)
            else:
                remove_fix_worktree(wt)
                git("branch", "-D", branch_name, check=False)


def branch_exists(name: str) -> bool:
    r = git("rev-parse", "--verify", "--quiet", f"refs/heads/{name}",
            check=False)
    return r.returncode == 0


def is_merged(name: str, into: str = "HEAD") -> bool:
    """True if branch is an ancestor of `into` (already merged)."""
    if not branch_exists(name):
        return False
    return git("merge-base", "--is-ancestor", name, into,
               check=False).returncode == 0

def commit_exists(sha: str) -> bool:
    """Object is in the object DB. Says nothing about reachability."""
    return git("cat-file", "-e", f"{sha}^{{commit}}",
               check=False).returncode == 0


def is_ancestor(sha: str, into: str = "HEAD") -> bool:
    """True if sha is already in `into` history — the merge FACT.

    Unlike is_merged(), does NOT require a branch label: works after
    _cleanup_old_branches deleted the merged branch. Call
    commit_exists() first — merge-base returns >1 for a bad object.
    """
    return git("merge-base", "--is-ancestor", sha, into,
               check=False).returncode == 0


def merge_fix(branch: str, 
              *, 
              wt: Path, 
              delete: bool = False,
              verify=None) -> tuple[str, bool]:
    """Verify the merge result in an isolated worktree (tests run THERE,
    never in the user's tree), then land it on base in ROOT via ff-only.

    A dirty tree is fine unless it overlaps the files the merge touches.
    """

    if not branch_exists(branch):
        raise RuntimeError(f"no such branch: {branch}")
    if is_merged(branch):
        remove_fix_worktree(wt)
        if delete:
            git("branch", "-d", branch, check=False)
        return git("rev-parse", "--short", "HEAD").stdout.strip(), False

    overlap = merge_touched_files(branch) & dirty_files()
    if overlap:
        raise RuntimeError("local changes overlap the merge — stash them: "
                           + ", ".join(sorted(overlap)))

    # 1. Гоняем тесты в полной изоляции прямо на ветке фикса (поверх baseline)
    if verify is not None:
        verify(wt)

    # 2. Вливаем проверенную ветку фикса в текущую ветку основного репозитория
    r = git("merge", "--no-ff", "-m",
            f"Merge {branch}\n\nAI-Branch: {branch}", branch, check=False)
    if r.returncode != 0:
        git("merge", "--abort", check=False)
        raise RuntimeError(f"merge conflict: {(r.stderr or r.stdout).strip()}")

    sha = git("rev-parse", "--short", "HEAD").stdout.strip()
    remove_fix_worktree(wt)
    if delete:
        git("branch", "-d", branch, check=False)

    return sha, True

def branches_exist(names: list[str]) -> set[str]:
    """Return the subset of `names` that exist as local branches.

    Fail-safe: if `git for-each-ref` fails, returns `set(names)` so
    we don't hide information due to a transient git error.
    """
    if not names:
        return set()
    r = git("for-each-ref", "--format=%(refname:short)",
            "refs/heads/", check=False)
    if r.returncode != 0:
        return set(names)
    existing = {b.strip() for b in r.stdout.splitlines() if b.strip()}
    return set(names) & existing

def merged_branches(prefix: str = "ai-checker-") -> list[str]:
    """Local branches matching '<prefix>*' that are ancestors of HEAD.

    Uses `git merge-base --is-ancestor` — portable across git versions
    (unlike `git branch --merged --format`, which returns empty on
    some macOS builds).
    """
    
    r = git("for-each-ref", "--format=%(refname:short)",
            "refs/heads/", check=False)
    if r.returncode != 0:
        return []
    branches = [b.strip() for b in r.stdout.splitlines()
                if b.strip() and b.strip().startswith(prefix)]
    merged: list[str] = []
    for b in branches:
        mb = git("merge-base", "--is-ancestor", b, "HEAD", check=False)
        if mb.returncode == 0:
            merged.append(b)
    return merged

def make_verifier(module: str, 
                  targets: list[str],
                  *, 
                  log_dir: Path | None = None):
    """Return verify(wt) running `make <target>` inside the worktree."""

    pp = ProjectPaths.current()
    project = pp.name
    sub = work_prefix()
    name = "" if module == MODULE_ROOT else module

    def verify(wt: Path) -> None:
        for tpl in targets:
            target = tpl.format(module=name, project=project)
            print(f"  VERIFY   make {target}  [{wt.name}]", file=sys.stderr)
            
            cmd = ["make", target]
            if target.startswith("test-docker"):
                cmd.append(f"DOCKER_BUILD_DIR={wt / '.docker-build'}")
            r = subprocess.run(cmd, check=False, cwd=wt / sub,
                               text=True, capture_output=True)
            out = (r.stdout or "") + (r.stderr or "")
            if log_dir is not None:
                try:
                    log_dir.mkdir(parents=True, exist_ok=True)
                    (log_dir / f"{wt.name}__{target}.log").write_text(
                        out, encoding="utf-8")
                except OSError:
                    pass
            if r.returncode != 0:
                tail = "\n".join(out.splitlines()[-25:])
                raise RuntimeError(f"{target} failed:\n{tail}")
            ok = [ln for ln in out.splitlines()
                  if ln.strip() and not ln.startswith("make[")]
            if ok:
                print(f"  VERIFY   ok {target}: {ok[-1]}", file=sys.stderr)
    return verify


def discard_fix(module: str, 
                runid: int, 
                chunk_id: int, 
                local_id: int,
                branch: str, 
                *, 
                force: bool = False) -> bool:
    """Unmount the fix worktree FIRST — git refuses branch deletion
    while any worktree holds the branch — then delete the branch.
    Logs are harvested by remove_fix_worktree on the way out."""

    wt = fix_worktree_path(module, runid, chunk_id, local_id)
    remove_fix_worktree(wt)
    return delete_branch(branch, force=force)


_BASE_PREFIX = "ai-baseline/"

def _baseline_re(module: str) -> re.Pattern:
    """Членство + runid в ОДНОМ месте. Якорь обязателен: 'c\\d+$' не
    должен ловить 'checker-c9', когда module == MODULE_ROOT."""
    if module == MODULE_ROOT:
        return re.compile(r"^ai-baseline/c(?P<rid>\d+)$")
    return re.compile(rf"^ai-baseline/{re.escape(module)}-c(?P<rid>\d+)$")


def _area_dir_re(module: str) -> re.Pattern[str]:
    # Проверьте по вашему коду создания worktree: если для '.' папка называется
    # просто '<runid>' (без префикса '.-'), используйте r"^(\d+)$"
    if module == MODULE_ROOT:
        return re.compile(r"^(\d+)$")
    return re.compile(rf"^{re.escape(module)}-(\d+)$")


def cleanup_project_baselines(module: str, 
                              keep_runid: int) -> None:
    # glob расширен до всего семейства: per-module glob '…/.-c*' под
    # новым именем не находит ничего. Членство решает Python.
    pat = _baseline_re(module)
    r = git("for-each-ref", "--format=%(refname:short)",
            "refs/heads/ai-baseline/*", check=False)
    if r.returncode == 0:
        for br in r.stdout.splitlines():
            m = pat.match(br.strip())
            if not m:
                continue
            rid = int(m.group(1))
            if rid != keep_runid:
                remove_baseline(module, rid)

    # На случай осиротевших папок в mergearea/<project>-<N> без ветки
    if _area().is_dir():
        dir_pat = _area_dir_re(module)
        for p in _area().iterdir():
            if not p.is_dir():
                continue
            m = dir_pat.match(p.name)
            if m and int(m.group(1)) != keep_runid:
                git("worktree", "remove", "--force", str(p), check=False)
                if p.exists():
                    shutil.rmtree(p, ignore_errors=True)
        git("worktree", "prune", check=False)


def worktree_map() -> tuple[dict[str, Path], list[Path]]:
    """(branch -> путь, detached-пути). Единственный авторитет о том,
    куда смонтирована ветка; имя каталога ничего не решает."""

    r = git("worktree", "list", "--porcelain", check=False)
    if r.returncode != 0:
        return {}, []
    by_branch: dict[str, Path] = {}
    detached: list[Path] = []
    cur: Path | None = None
    for ln in r.stdout.splitlines():
        if ln.startswith("worktree "):
            cur = Path(ln[len("worktree "):])
            detached.append(cur)        # пока не увидели branch — detached
        elif ln.startswith("branch refs/heads/") and cur is not None:
            by_branch[ln[len("branch refs/heads/"):]] = cur
            detached.pop()
    return by_branch, detached


def module_worktree_dirs(module: str) -> list[Path]:
    """Контейнеры модуля — из git. Контейнер = сам baseline-worktree,
    либо родитель fix-worktree (baseline-ветка могла быть удалена
    раньше, а фиксы ещё смонтированы)."""

    area = _area().resolve()
    rx, fixp = _baseline_re(module), f"ai-checker-{module}-"
    out: set[Path] = set()
    for br, wt in worktree_map()[0].items():
        if not (rx.match(br) or br.startswith(fixp)):
            continue
        out.add(wt if wt.parent.resolve() == area else wt.parent)
    return sorted(p for p in out if p.parent.resolve() == area)


def project_branches(module: str) -> tuple[list[str], list[str]]:
    """(fix branches, baseline branches) of one module."""

    r = git("for-each-ref", "--format=%(refname:short)",
            "refs/heads/", check=False)
    if r.returncode != 0:
        return [], []
    names = [b.strip() for b in r.stdout.splitlines() if b.strip()]
    rx = _baseline_re(module)
    return ([b for b in names if b.startswith(f"ai-checker-{module}-")],
            [b for b in names if rx.match(b)])


def clean_module(module: str, 
                  *, 
                  dry_run: bool = False) -> dict:
    """Nuke EVERY git artifact of one module. Logs are harvested first;
    reports/ and the DB are NOT touched. Branches go with -D: 'clean'
    means clean, an unmerged fix is exactly what is being thrown away."""
    stats = {"logs": 0, "worktrees": 0, "branches": 0, "dirs": 0}
    fix_br, base_br = project_branches(module)
    containers = module_worktree_dirs(module)
    print(f"[ai-clean] {module}: {len(containers)} mergearea dir(s), "
          f"{len(fix_br)} fix branch(es), {len(base_br)} baseline branch(es)")

    # Children FIRST: a fix worktree lives inside the container, and the
    # parent must not be torn down while a child is still mounted.
    for container in containers:
        for child in sorted(container.iterdir()):
            if not child.is_dir():
                continue
            if dry_run:
                print(f"  WOULD    harvest + remove {child.name}")
            else:
                stats["logs"] += len(remove_fix_worktree(child))
            stats["worktrees"] += 1
        if dry_run:
            print(f"  WOULD    remove {container.name}/")
        else:
            # Legacy: the container itself may be a baseline worktree.
            git("worktree", "remove", "--force", str(container), check=False)
            if container.exists():
                shutil.rmtree(container, ignore_errors=True)
        stats["dirs"] += 1

    if not dry_run:
        git("worktree", "prune", check=False)

    for b in fix_br + base_br:
        if dry_run:
            print(f"  WOULD    git branch -D {b}")
            stats["branches"] += 1
        elif delete_branch(b, force=True):
            print(f"  deleted  {b}")
            stats["branches"] += 1
        else:
            print(f"  FAILED   {b}", file=sys.stderr)
    return stats


def _warn_orphan_issues(module: str) -> None:
    """Branches are gone, but DB rows may still say 'fixed'. merge.py
    recreates a missing branch from fix_commit, so until gc collects the
    object ai-merge would RESURRECT what clean just deleted."""
    import db
    rows = db.fixed_issues(module)
    if not rows:
        return
    keys = " ".join(f"{r['runid']}/{r['chunk_id']}/{r['local_id']}" for r in rows)
    print(f"[ai-clean] warn: {len(rows)} issue(s) still 'fixed' in DB — "
          f"ai-merge can resurrect them from sha until gc runs.\n"
          f"           close them:  make ai-reject-{module} FIXLIST=\"{keys}\"",
          file=sys.stderr)

def run_branch_cleanup(args) -> int:
    """Delete ai-checker-* branches by prefix: merged ones, plus
    unmerged with --force. Worktrees are NOT touched here."""
    prefix = f"ai-checker-{args.project}-" if args.project else "ai-checker-"
    merged, unmerged = list_branches(prefix, args.check_run)
    if not merged and not unmerged:
        msg = f"no branches match '{prefix}*'"
        if args.check_run is not None:
            msg += f" with check-run c{args.check_run}"
        print(msg)
        return 0

    scope = f"'{prefix}*'"
    if args.check_run is not None:
        scope += f" filtered to check-run c{args.check_run}"
    print(f"pattern: {scope}")
    _print_list("merged (safe to delete)", merged)
    _print_list("unmerged (preserved unless FORCE=1)", unmerged)

    to_delete = merged + (unmerged if args.force else [])
    if not to_delete:
        print("\nnothing to delete (use FORCE=1 to also delete unmerged)")
        return 0
    if args.dry_run:
        print(f"\n[dry-run] would delete {len(to_delete)} branch(es)")
        return 0

    deleted = failed = 0
    print()
    for b in to_delete:
        if delete_branch(b, force=args.force):
            print(f"  deleted: {b}")
            deleted += 1
        else:
            print(f"  FAILED:  {b}", file=sys.stderr)
            failed += 1
    print(f"\n{deleted} deleted, {failed} failed")
    return 0 if failed == 0 else 1


def run_clean(args) -> int:
    """Nuke mergearea dirs + ALL branches (fix and baseline) per project.
    Logs are harvested first; reports/ and the DB are untouched."""
    from common import acquire_lock, discover_projects, release_lock
    projects = ([args.project] if args.project
                else [p.name for p in discover_projects()])
    rc = 0
    lock = acquire_lock()
    try:
        for name in projects:
            st = clean_module(name, dry_run=args.dry_run)
            print(f"[ai-clean] {name}: {st['logs']} log(s) saved, "
                  f"{st['worktrees']} worktree(s), "
                  f"{st['branches']} branch(es), {st['dirs']} dir(s)")
            if not args.dry_run:
                _warn_orphan_issues(name)
    finally:
        release_lock(lock)
    return rc


def run_clean_baselines(args) -> int:
    """Remove baselines whose issues no actor can act on anymore.
    Eligibility comes from transition_status via db.open_baselines()."""
    import db
    from common import acquire_lock, release_lock
    live = {(b["module"], b["run_id"]) for b in db.open_baselines()}
    lock = acquire_lock()
    try:
        removed = 0
        for b in db.all_baselines():
            if (b["module"], b["run_id"]) in live:
                continue
            if args.dry_run:
                print(f"  WOULD    {b['baseline_branch']} + mergearea dir")
            else:
                remove_baseline(b["module"], b["run_id"])
                print(f"  removed  {b['baseline_branch']}")
            removed += 1
        print(f"[ai-clean-baselines] {removed} baseline(s)"
              f"{' would be removed' if args.dry_run else ' removed'}")
    finally:
        release_lock(lock)
    return 0


def remote_web_url(remote: str = "origin") -> str:
    """https://github.com/owner/repo from the origin URL, or ''."""

    r = git("remote", "get-url", remote, check=False)
    url = r.stdout.strip()
    if not url:
        return ""
    m = re.match(r"git@([^:]+):(.+?)(?:\.git)?$", url)
    if m:
        return f"https://{m.group(1)}/{m.group(2)}"
    return re.sub(r"\.git$", "", url)

def commit_patch(sha: str) -> str:
    """The actual committed diff, without commit metadata."""
    r = git("show", "--format=", "--no-color", sha, check=False)
    return r.stdout.strip() if r.returncode == 0 else ""

def git_toplevel() -> Path:
    """Absolute repo root (git root, NOT the workspace ROOT)."""
    return Path(git("rev-parse", "--show-toplevel").stdout.strip())


def blob_text(sha: str, path: Path) -> str | None:
    """File content at commit `sha`, or None if unreadable.
    `path` must be absolute (or git-root-relative); resolved
    against the git root internally, so workspace-relative
    'log/src/log.c' never reaches `git show` bare."""
    
    p = Path(path).resolve()
    try:
        rel = p.relative_to(git_toplevel())
    except ValueError:
        return None
    r = git("show", f"{sha}:{rel}", check=False)
    return r.stdout if r.returncode == 0 else None

def delete_branch(name: str, 
                  force: bool = False) -> bool:
    """True iff the branch is gone after this call.
    Already-absent counts as success: cleanup is idempotent —
    decide/merge may run the removal twice (db_status.decide +
    decide.py; merge_fix(delete=True) + discard_fix), and the
    second pass must not look like a failure."""

    if not branch_exists(name):
        return True
    git("branch", "-D" if force else "-d", name, check=False)
    return not branch_exists(name)


def fetch_base(base: str = "master") -> str | None:
    """Best-effort fetch of the remote `base` tracks; returns the
    upstream ref ('origin/master') or None. Never raises: offline
    means sync falls back to local refs, as before."""
    try:
        up = git("rev-parse", "--abbrev-ref",
                 f"{base}@{{upstream}}").stdout.strip()
    except Exception:  # noqa: BLE001
        return None
    if not up or "/" not in up:
        return None
    try:
        git("fetch", "--quiet", up.split("/", 1)[0])
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-merge] warn: fetch failed ({exc}); "
              f"checking local refs only", file=sys.stderr)
    return up


def merged_ref(fix_commit: str, 
               base: str = "master",
               upstream: str | None = None) -> str | None:
    """Which ref already contains the fix: local base first, then
    its upstream. None = still pending everywhere we can see."""

    for ref in (base, upstream):
        if not ref:
            continue
        try:
            if is_ancestor(fix_commit, ref):
                return ref
        except Exception as e:  # noqa: BLE001
            print("Failed to check if %s is an ancestor of %s: %s", fix_commit, ref, e, file=sys.stderr)
    return None


def merge_info(fix_commit: str, ref: str) -> tuple[str, str]:
    """(merge_sha, full message) of the commit that brought the fix
    into ref. Oldest merge on the ancestry path = the introducing
    merge; ff/direct commits fall back to the fix commit itself."""
    try:
        merges = git("rev-list", "--ancestry-path", "--merges",
                     f"{fix_commit}..{ref}").stdout.split()
    except Exception:  # noqa: BLE001
        merges = []
    sha = merges[-1] if merges else fix_commit
    msg = git("log", "-1", "--format=%B", sha).stdout.strip()
    return sha, msg


def ast_checkout_path(projname: str) -> Path:
    """runsdata/ast-checkout/<projname>/ — имя РЕПОЗИТОРИЯ (ngutils),
    не модуля (checker): модуль лежит внутри как подкаталог."""

    return ProjectPaths.by_name(projname).astcheckout_path



def ast_follow_branch(orig_root: Path) -> str:
    """ast.branch if set, else origin/HEAD, else the current branch.
    No invented 'main'/'master'."""

    b = str(db.get_param("ast", "branch", "") or "").strip()
    if b:
        return b
    r = git_in(orig_root, "symbolic-ref", "--short",
               "refs/remotes/origin/HEAD", check=False)
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip().removeprefix("origin/")
    r = git_in(orig_root, "rev-parse", "--abbrev-ref", "HEAD", check=False)
    v = r.stdout.strip()
    if r.returncode == 0 and v and v != "HEAD":
        return v
    sys.exit(f"ERROR: cannot detect branch for {orig_root}; "
             f"set params ast.branch")


def _is_git_repo(path: Path) -> bool:
    return git_in(path, "rev-parse", "--is-inside-work-tree",
                  check=False).returncode == 0



def ensure_ast_checkout_updated(orig_root: Path, 
                                projname: str,
                                *, pinned: str | None = None) -> Path:
    """Create or REFRESH runsdata/ast-checkout/<projname>/.
    pinned = this run's baseline sha -> stay there (reproducible re-runs).
    pinned None -> follow ast.branch, because the baseline is not fixed yet."""
    checkout = ast_checkout_path(projname)

    if not _is_git_repo(orig_root):
        if checkout.exists() and pinned:
            return checkout
        if checkout.exists():
            shutil.rmtree(checkout, ignore_errors=True)
        checkout.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(orig_root, checkout,
                        ignore=shutil.ignore_patterns(".git", "build",
                                                      "*.o", "*.a"))
        print(f"[ast] checkout refreshed (copy, non-git): {checkout}",
              file=sys.stderr)
        return checkout

    toplevel = Path(git_in(orig_root, "rev-parse", "--show-toplevel").stdout.strip()).resolve()
    rel_sub = orig_root.resolve().relative_to(toplevel)

    target = pinned or ast_follow_branch(orig_root)
    if not checkout.exists():
        checkout.parent.mkdir(parents=True, exist_ok=True)
        git_in(orig_root, "worktree", "prune", check=False)
        r = git_in(orig_root, "worktree", "add", "--detach",
                   str(checkout), target, check=False)
        if r.returncode != 0:
            sys.exit(f"ERROR: worktree add failed: {r.stderr.strip()}")
        print(f"[ast] checkout created @ {target}: {checkout}", file=sys.stderr)
        return checkout / rel_sub

    if not pinned and git_in(orig_root, "remote", check=False).stdout.strip():
        git_in(checkout, "fetch", "--quiet", "origin", check=False)
    want = git_in(checkout, "rev-parse", "--verify",
                  f"{target}^{{commit}}", check=False)
    if want.returncode != 0:
        sys.exit(f"ERROR: cannot resolve {target}: {want.stderr.strip()}")
    sha = want.stdout.strip()
    head = git_in(checkout, "rev-parse", "HEAD", check=False).stdout.strip()
    if head == sha:
        print(f"[ast] checkout up to date @ {sha[:7]} ({target})",
              file=sys.stderr)
        return checkout / rel_sub
    
    r = git_in(checkout, "checkout", "--detach", "--force", sha, check=False)
    if r.returncode != 0:
        sys.exit(f"ERROR: checkout failed: {r.stderr.strip()}")
    git_in(checkout, "clean", "-fd", check=False)
    print(f"[ast] checkout {head[:7]} -> {sha[:7]} ({target})", file=sys.stderr)

    return checkout / rel_sub


def remove_ast_checkout(orig_root: Path, projname: str) -> None:
    checkout = ast_checkout_path(projname)
    if not checkout.exists():
        return
    if _is_git_repo(orig_root):
        git_in(orig_root, "worktree", "remove", "--force",
               str(checkout), check=False)
        git_in(orig_root, "worktree", "prune", check=False)
    if checkout.exists():
        shutil.rmtree(checkout, ignore_errors=True)


def cleanup_doxy_branches(projname: str, module: str, keep: str | None = None) -> int:
    """Delete old ai-doxy-<module>-d* branches in the AST checkout.
    Works in runsdata/ast-checkout/<projname>/, NOT in ROOT.
    
    projname: repository name (e.g. 'ngutils')
    module: module name for the branch prefix (e.g. 'checker', 'common')
    keep: branch to preserve (typically the just-created one)
    """
    checkout = ProjectPaths.by_name(projname).astcheckout_path
    if not _is_git_repo(checkout):
        return 0
    prefix = f"ai-doxy-{module}-d"
    r = git_in(checkout, "for-each-ref", "--format=%(refname:short)",
               f"refs/heads/{prefix}*", check=False)
    if r.returncode != 0:
        return 0
    n = 0
    for b in r.stdout.splitlines():
        b = b.strip()
        if not b.startswith(prefix) or b == keep:
            continue
        git_in(checkout, "branch", "-D", b, check=False)
        n += 1
    return n


def current_commit() -> tuple[str | None, str | None]:
    """(sha40, branch) или (None, None) вне git. МЯГКИЙ вариант
    head_sha(): ingest не должен ронять прогон на не-git каталоге."""
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], 
            cwd=ProjectPaths.current().repo_path, 
            text=True,
            stderr=subprocess.DEVNULL, 
            timeout=2).strip()
        branch = subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], 
            cwd=ProjectPaths.current().repo_path,
            text=True, 
            stderr=subprocess.DEVNULL, 
            timeout=2).strip()
        if sha and sha != "HEAD":
            return sha, branch
    except (OSError, subprocess.SubprocessError):
        pass
    return None, None


def verify_target(tpl: str, module: str) -> str:
    """Единая подстановка для make_verifier и _is_verify_failure."""
    pp = ProjectPaths.current()
    name = "" if module == MODULE_ROOT else module
    return tpl.format(module=name, project=pp.name)


def main() -> int:
    ap = argparse.ArgumentParser(
        description="ai-checker git artifacts: branch cleanup and worktree teardown")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--module", help="only this module")
    g.add_argument("--all", action="store_true",
                   help="every project (default)")
    ap.add_argument("--check-run", type=int, default=None,
                    help="only branches from this check-run ('-c<N>-')")
    ap.add_argument("--force", action="store_true",
                    help="also delete unmerged branches (-D instead of -d)")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the plan, change nothing")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--clean", action="store_true",
                      help="nuke mergearea + ALL branches (logs harvested first)")
    mode.add_argument("--clean-baselines", action="store_true",
                      help="remove baselines with no pending work")
    args = ap.parse_args()

    if args.clean:
        return run_clean(args)
    if args.clean_baselines:
        return run_clean_baselines(args)
    return run_branch_cleanup(args)


if __name__ == "__main__":
    raise SystemExit(main())

