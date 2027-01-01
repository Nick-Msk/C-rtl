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
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

import db
from common import acquire_lock, handle_error, rel_display, release_lock
from paths import MODULE_ROOT, ProjectPaths

GIT_NAMESPACE = "ai-baseline"
_IDENT = ".fixtree.json"
_IDENT_FIELDS = ("module", "runid", "chunk_id", "local_id",
                 "fix_runid", "seq", "ticket_id", "engine", "ref_override")


@dataclass(frozen=True)
class FixTreeId:
    """Идентичность узла дерева git-артефактов + операции над ним.
    Идентичность передаётся параметрами; из имён НЕ восстанавливается."""
    pp: ProjectPaths
    module: str = MODULE_ROOT
    runid: int = 0
    chunk_id: int = 0
    local_id: int = 0
    fix_runid: int = 0
    seq: int = 0
    ticket_id: int | None = None
    engine: str = ""
    has_git: bool = True

    # ── идентичность ─────────────────────────────────────────
    @property
    def project(self) -> str:
        return self.pp.name

    @property
    def level(self) -> str:
        """fix опознаётся по fix_runid, НЕ по chunk/local: fix.py
        ставит 0,0 при битом ключе — и узел молча стал бы baseline."""
        if not self.runid:
            return "root"
        return "fix" if self.fix_runid else "baseline"

    @property
    def isgittree(self) -> bool:
        return self.level != "root"

    @property
    def _seg(self) -> str:
        return "" if self.module == MODULE_ROOT else f"{self.module}-"

    ref_override: str | None = None    # ЗАПИСАННОЕ имя ветки (строка issue)
    @property
    def ref(self) -> str | None:
        if not self.isgittree:
            return None
        if self.ref_override:
            return self.ref_override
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
        if not fix_runid:
            raise ValueError("fix node needs fix_runid")
        return replace(self, chunk_id=chunk_id, local_id=local_id,
                       fix_runid=fix_runid, seq=seq, ticket_id=ticket_id)

    # ── операции ─────────────────────────────────────────────
    def _ok(self, want: str) -> str:
        if not self.has_git:
            raise RuntimeError(f"{self.project}: target is not a git repo")
        if self.level != want:
            raise ValueError(f"{want} operation on a {self.level} node")
        return self.ref

    def pin(self, sha: str, *, reset: bool = False) -> str:
        """Baseline-ветка на sha, без ворктри."""
        br = self._ok("baseline")
        if reset or not branch_exists(br):
            r = git("branch", "-f", br, sha, check=False)
            if r.returncode != 0:
                raise RuntimeError(f"cannot pin baseline: {r.stderr.strip()}")
        return br

    def mount_baseline(self, sha: str, *, reset: bool = False) -> Path:
        """Baseline-ветка + ворктри. Идемпотентно, самолечится."""
        br, wt = self.pin(sha, reset=reset), self.path
        if (wt / ".git").exists():
            if reset:
                r = git_in(wt, "checkout", "-f", br, check=False)
                if r.returncode != 0:
                    raise RuntimeError(f"cannot reset baseline: {r.stderr.strip()}")
            return wt
        wt.parent.mkdir(parents=True, exist_ok=True)
        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
        git("worktree", "prune", check=False)
        r = git("worktree", "add", str(wt), br, check=False)
        if r.returncode != 0:
            raise RuntimeError(f"baseline worktree add failed: {r.stderr.strip()}")
        _write_ident(wt, self)
        return wt

    def mount(self, base_sha: str | None = None) -> Path:
        br, wt = self._ok("fix"), self.path
        if (wt / ".git").exists():
            return wt
        wt.parent.mkdir(parents=True, exist_ok=True)
        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
        git("worktree", "prune", check=False)
        if branch_exists(br):
            r = git("worktree", "add", str(wt), br, check=False)
        else:
            if not base_sha:
                raise RuntimeError(f"branch {br} missing and no base_sha given")
            r = git("worktree", "add", "-b", br, str(wt), base_sha, check=False)
        if r.returncode != 0:
            raise RuntimeError(f"fix worktree add failed: {r.stderr.strip()}")
        _write_ident(wt, self)
        return wt

    def harvest(self) -> list[Path]:
        """Логи сборки из ворктри в fix/<module>/<engine>/logs.
        Best-effort: потерянный лог не должен ронять merge."""
        src_dir = self.path / work_prefix() / self.module / "logs" / "result"
        if not src_dir.is_dir():
            return []
        dst_dir = self.pp.fix_logs_path(self.module, self.engine or _engine_of(self.module))
        ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        saved: list[Path] = []
        for src in sorted(src_dir.rglob("*.log")):
            name = "_".join(src.relative_to(src_dir).parts)
            dst = dst_dir / (f"{self.runid}_{self.chunk_id}_{self.local_id}"
                             f"_{ts}_{name}")
            try:
                dst_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                saved.append(dst)
            except OSError as exc:
                handle_error(exc, f"cannot save log {src.name}")
        return saved

    def remove(self) -> list[Path]:
        """Единственный маршрут демонтажа: логи, потом unmount."""
        wt, saved = self.path, []
        if wt.exists():
            saved = self.harvest()
            for p in saved:
                print(f"  LOG      {rel_display(p)}", file=sys.stderr)
            git("worktree", "remove", "--force", str(wt), check=False)
            if wt.exists():
                shutil.rmtree(wt, ignore_errors=True)
            git("worktree", "prune", check=False)
        parent = wt.parent
        if parent.is_dir() and parent.parent == self.pp.mergearea_path:
            try:
                next(parent.iterdir())
            except StopIteration:
                parent.rmdir()
        return saved

    def quarantine(self, sha: str) -> Path:
        br, wt = self._ok("fix"), self.path
        for p in self.harvest():
            print(f"  LOG      {rel_display(p)}", file=sys.stderr)
        git_in(wt, "checkout", "--detach", check=False)
        git("branch", "-D", br, check=False)
        dst, i = wt.with_name(wt.name + "-failed"), 1
        while dst.exists():
            dst = wt.with_name(f"{wt.name}-failed.{i}")
            i += 1
        r = git("worktree", "move", "--force", str(wt), str(dst), check=False)
        if r.returncode != 0:
            print(f"  warn: worktree move failed ({r.stderr.strip()}); removing",
                  file=sys.stderr)
            self.remove()
            return wt
        _write_ident(dst, self)          # идентичность переезжает вместе с каталогом
        print(f"  KEPT     {rel_display(dst)} @ {sha or '?'}", file=sys.stderr)
        return dst

    def discard(self, *, force: bool = False) -> bool:
        br = self._ok("fix")
        self.remove()                    # git не удалит ветку под ворктри
        return delete_branch(br, force=force)

    @classmethod
    def discard_recorded(cls, branch: str, *, force: bool = True) -> bool:
        """Демонтаж по ЗАПИСАННОМУ имени ветки (строка issue из БД).
        Идентичность не пересобирается: ворктри — по факту (worktree_map),
        логи — через манифест. Нет манифеста — голый демонтаж (legacy)."""
        by_branch, _ = worktree_map()
        wt = by_branch.get(branch)
        if wt is not None:
            node = _read_ident(wt)
            if node is not None:
                node.remove()
            else:
                print(f"  warn: {wt.name}: no {_IDENT} — unmount, no harvest",
                      file=sys.stderr)
                git("worktree", "remove", "--force", str(wt), check=False)
                if wt.exists():
                    shutil.rmtree(wt, ignore_errors=True)
                git("worktree", "prune", check=False)
        if not branch_exists(branch):
            return True                      # уже чисто — идемпотентно
        return delete_branch(branch, force=force)


    def verifier(self, targets: list[str], *, log_dir: Path | None = None):
        sub, module = work_prefix(), self.module
        def verify(wt: Path) -> None:
            for tpl in targets:
                target = verify_target(tpl, module)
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

    def commit(self, 
               edits: list[tuple[Path, str, str]], 
               msg: str,
               *, 
               base_sha: str,
               verify=None) -> tuple[str, Path]:
        br = self._ok("fix")
        wt = self.mount(base_sha)
        ok, prefix, sha = False, work_prefix(), ""
        try:
            targets: list[Path] = []
            for path, old, new in edits:
                rel = path.relative_to(self.pp.repo_path)
                target = wt / prefix / rel
                targets.append(target)
                if not target.is_file():
                    raise RuntimeError(f"file missing in worktree: {prefix / rel}")
                if not _apply_edit(target, old, new):
                    raise RuntimeError(f"apply_edit failed on {prefix / rel}")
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
                    verify(wt)
                except RuntimeError as exc:
                    raise RuntimeError(f"commit {sha} on {br}: {exc}") from None
            ok = True
            return sha, wt
        finally:
            if not ok:
                if _keep_failed():
                    self.quarantine(sha)
                else:
                    self.remove()
                    git("branch", "-D", br, check=False)

    def remove_baseline(self) -> None:
        """Удалить все дочерние fix-ворктри, контейнер и baseline-ветку."""
        br = self._ok("baseline")
        container = self.path
        if container.is_dir():
            for child in sorted(container.iterdir()):
                if child.is_dir():
                    tid = _read_ident(child)
                    if tid is not None:
                        tid.remove()
                    else:
                        # Осиротевший каталог без манифеста
                        print(f"  warn: {child.name}: no {_IDENT} — removing",
                              file=sys.stderr)
                        git("worktree", "remove", "--force", str(child), check=False)
                        if child.exists():
                            shutil.rmtree(child, ignore_errors=True)
            shutil.rmtree(container, ignore_errors=True)
            git("worktree", "prune", check=False)
        git("branch", "-D", br, check=False)

    @classmethod
    def from_issue(cls, row: dict, pp: ProjectPaths | None = None) -> FixTreeId:
        """Узел из ПЕРСИСТИРОВАННОЙ идентичности. ref не пересобирается:
        имя ветки взято из БД как есть (seq/ticket_id не нужны)."""
        pp = pp or ProjectPaths.current()
        runid = row.get("runid") or row.get("check_runid")
        if not row.get("fix_branch"):
            raise RuntimeError(f"issue {row.get('id')}: no fix_branch recorded")
        if not row.get("fix_runid"):
            raise RuntimeError(f"issue {row.get('id')}: fix_runid not recorded")
        return cls(pp, row["module"], runid,
                   row["chunk_id"], row["local_id"],
                   fix_runid=row["fix_runid"],
                   engine=row.get("engine") or "",
                   ref_override=row["fix_branch"])

    def relabel(self, sha: str) -> str:
        """Восстановить метку на известном коммите (ветку удалили,
        объект жив). Идемпотентно."""
        br = self._ok("fix")
        if not branch_exists(br):
            r = git("branch", br, sha, check=False)
            if r.returncode != 0:
                raise RuntimeError(f"cannot relabel {br} at {sha}: "
                                   f"{r.stderr.strip()}")
        return br

    def merge(self, *, base: str, verify=None,
              delete: bool = True) -> tuple[str, bool]:
        """Тесты в изолированном ворктри, затем вливание в base.
        (sha, was_merged). Уже влитая — (sha, False)."""
        br = self._ok("fix")
        if not branch_exists(br):
            raise RuntimeError(f"no such branch: {br}")
        if is_merged(br, into=base):
            self.remove()
            if delete:
                delete_branch(br)
            return git("rev-parse", "--short", "HEAD").stdout.strip(), False
        overlap = merge_touched_files(br) & dirty_files()
        if overlap:
            raise RuntimeError("local changes overlap the merge — stash them: "
                               + ", ".join(sorted(overlap)))
        wt = self.mount()
        if verify is not None:
            verify(wt)
        r = git("merge", "--no-ff", "-m",
                f"Merge {br}\n\nAI-Branch: {br}", br, check=False)
        if r.returncode != 0:
            git("merge", "--abort", check=False)
            raise RuntimeError(f"merge conflict: {(r.stderr or r.stdout).strip()}")
        sha = git("rev-parse", "--short", "HEAD").stdout.strip()
        self.remove()
        if delete:
            delete_branch(br)
        return sha, True


def cleanup_project_baselines(module: str, keep_runid: int) -> None:
    """Удалить старые baseline-ветки модуля, оставить только keep_runid.
    Вызывается check.py после успешного прогона."""
    pp = ProjectPaths.current()
    for b in db.all_baselines():
        if b["module"] == module and b["run_id"] != keep_runid:
            tid = FixTreeId(pp, module, b["run_id"])
            tid.remove_baseline()


def _write_ident(wt: Path, tid: FixTreeId) -> None:
    data = {k: getattr(tid, k) for k in _IDENT_FIELDS}
    data["project"] = tid.project
    try:
        (wt / _IDENT).write_text(json.dumps(data), encoding="utf-8")
    except OSError as exc:
        handle_error(exc, f"cannot write {_IDENT}")


def _read_ident(wt: Path) -> FixTreeId | None:
    p = wt / _IDENT
    if not p.is_file():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        pp = ProjectPaths.by_name(d.pop("project"))
        return FixTreeId(pp=pp, has_git=_is_git_repo(pp.repo_path), **d)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return None


def _keep_failed() -> bool:
    try:
        import db
        return bool(db.get_param("fix", "keep_failed_worktree", False))
    except Exception:  # noqa: BLE001
        return False


def _area() -> Path:
    """mergearea ТЕКУЩЕГО проекта. instance property, не ClassVar."""
    return ProjectPaths.current().mergearea_path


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
        remove_worktree_at(wt)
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
    remove_worktree_at(wt)
    if delete:
        git("branch", "-d", branch, check=False)

    return sha, True


def project_refs(pp: ProjectPaths) -> list[str]:
    r = git("for-each-ref", "--format=%(refname:short)",
            f"refs/heads/{GIT_NAMESPACE}/", check=False)
    if r.returncode != 0:
        return []
    pref = f"{GIT_NAMESPACE}/{pp.name}-"
    return [b.strip() for b in r.stdout.splitlines()
            if b.strip().startswith(pref)]


def remove_worktree_at(wt: Path) -> list[Path]:
    """Осиротевший каталог: идентичность из манифеста, не из имени."""
    tid = _read_ident(wt)
    if tid is None:
        print(f"  warn: {wt.name}: no {_IDENT} — logs not attributable",
              file=sys.stderr)
        git("worktree", "remove", "--force", str(wt), check=False)
        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
        git("worktree", "prune", check=False)
        return []
    return tid.remove()


def clean_project(pp: ProjectPaths, *, dry_run: bool = False) -> dict:
    stats = {"logs": 0, "worktrees": 0, "branches": 0}
    by_branch, _ = worktree_map()
    for br in project_refs(pp):
        wt = by_branch.get(br)
        if dry_run:
            print(f"  WOULD    {br}" + (f"  @ {wt}" if wt else ""))
            continue
        if wt is not None:
            stats["logs"] += len(remove_worktree_at(wt))
            stats["worktrees"] += 1
        if delete_branch(br, force=True):
            stats["branches"] += 1
    area = pp.mergearea_path
    if not dry_run and area.is_dir():
        for p in sorted(area.iterdir()):
            if p.is_dir():
                remove_worktree_at(p)
        git("worktree", "prune", check=False)
    return stats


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

    from common import acquire_lock, release_lock
    pps = ([ProjectPaths.by_name(args.project)] if args.project
           else ProjectPaths.all())
    lock = acquire_lock()
    try:
        for pp in pps:
            st = clean_project(pp, dry_run=args.dry_run)
            print(f"[ai-clean] {pp.name}: {st['logs']} log(s) saved, "
                  f"{st['worktrees']} worktree(s), "
                  f"{st['branches']} branch(es)")
            if not args.dry_run:
                _warn_orphan_issues(pp.name)
    finally:
        release_lock(lock)
    return 0


def run_clean_baselines(args) -> int:
    """Remove baselines whose issues no actor can act on anymore.
    Eligibility comes from transition_status via db.open_baselines()."""

    import db
    live = {(b["module"], b["run_id"]) for b in db.open_baselines()}
    lock = acquire_lock()
    pp = ProjectPaths.current()

    try:
        removed = 0
        for b in db.all_baselines():
            if (b["module"], b["run_id"]) in live:
                continue
            tid = FixTreeId(pp, b["module"], b["run_id"])
            if args.dry_run:
                print(f"  WOULD    {b['baseline_branch']} + mergearea dir")
            else:
                tid.remove_baseline()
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


def _run(args) -> int:
    from db.bootstrap import load_db

    pp = ProjectPaths.current_or_none()
    if pp is None:
        sys.exit("ERROR: no current project; git artifacts live in the "
                 "attached repo (make ai-global-attach …)")
    load_db(pp.db_path)
    if args.clean:
        return run_clean(args)
    if args.clean_baselines:
        return run_clean_baselines(args)
    return run_branch_cleanup(args)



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
    
    return _run(ap.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())

