"""Владелец промптов: файлы, подстановки, композиция.
Репозитория не знает — тексты приходят прочитанными.
Все входы явные (lang, subs), поэтому кэш на экземпляре безопасен."""
from __future__ import annotations

import re
import sys
from pathlib import Path


class PromptBuilder:
    # <<module>> — литерал <module>; <name> — переменная; <name?> — необязательная
    _TOKEN_RE = re.compile(r"<<(.*?)>>|<([A-Za-z_]\w*)(\?)?>", re.DOTALL)

    def __init__(self, root: Path, 
                 strict: bool = True):
        self._root = Path(root)
        self._strict = strict
        self._text: dict[tuple[str, str], str] = {}   # (name, lang) -> сырой текст

    def path(self, name: str, lang: str) -> Path:
        return self._root / f"{name}.{lang}.md"

    def _check_unused(self, name: str, subs: dict,
                      used: set[str], strict: bool | None) -> None:
        unused = sorted(set(subs) - used)
        if not unused:
            return
        msg = (f"parameter(s) not matched to the template {name}: "
               f"{', '.join(unused)}")
        on = self._strict if strict is None else strict
        if on:
            raise RuntimeError(f"prompt {name}: {msg}")
        print(f"WARNING: {msg}", file=sys.stderr)

    def text(self, name: str, 
             lang: str) -> str:
        k = (name, lang)
        if k not in self._text:
            p = self.path(name, lang)
            try:
                self._text[k] = p.read_text(encoding="utf-8").rstrip("\n")
            except FileNotFoundError as exc:
                raise RuntimeError(f"prompt file not found: {p}") from exc
        return self._text[k]

    def render(self, name: str, subs: dict, *, lang: str,
               strict: bool | None = None, _used: set[str] | None = None) -> str:
        used = set() if _used is None else _used
        missing: list[str] = []

        def repl(m: re.Match) -> str:
            lit, key, opt = m.group(1), m.group(2), m.group(3)
            if lit is not None:
                return f"<{lit}>"
            if key in subs:
                used.add(key)
                return str(subs[key])
            if opt:
                return ""
            missing.append(key)
            return ""

        out = self._TOKEN_RE.sub(repl, self.text(name, lang))
        if missing:
            raise RuntimeError(f"prompt {name}.{lang}: unresolved variables: "
                               f"{', '.join(sorted(set(missing)))}")
        if _used is None:                 # одиночный render — проверяем сразу
            self._check_unused(name, subs, used, strict)
        return out

    # ── рецепты ────────────────────────────────────────────────────
    def classify_system(self, *, 
                        propose: bool, lang: str, data: dict,
                        strict: bool | None = None) -> str:
        used: set[str] = set()
        mode = self.render("fix/mode_propose" if propose else "fix/mode_strict",
                           {}, lang=lang, _used=used)
        rules = self.render("fix/rule_free" if propose else "fix/rule_strict",
                            data, lang=lang, _used=used)
        out = self.render("fix/classify_system",
                          {**data, "CLASS_MODE": mode, "LOCAL_RULES": rules},
                          lang=lang, _used=used)
        self._check_unused("fix/classify_system", data, used, strict)
        return out

    def fix_user(self, *, module: str, finding: dict,
                 files: list[tuple[str, str]], types_text: str | None,
                 budget: int, lang: str) -> str:
        blocks: list[str] = []
        if types_text is not None:
            b = self.render("fix/types_block", {"text": types_text},
                            lang=lang) + "\n"
            blocks.append(b)
            budget -= len(b)
        for rel, text in files:
            if budget <= 0:
                break
            b = self.render("fix/file_block", {"relpath": rel, "text": text},
                            lang=lang) + "\n"
            if len(b) > budget:
                b = (b[:budget] + "\n"
                     + self.render("fix/truncated", {}, lang=lang)
                     + "\n```\n")
            blocks.append(b)
            budget -= len(b)
        return self.render("fix/user", {
            "project": module,
            "blocks": "".join(x + "\n" for x in blocks),
            "section": finding["section"],
            "finding": finding["text"],
        }, lang=lang)

    def build_retry(self, *, lang: str, data: dict,
                    strict: bool | None = None) -> str:
        return self.render("fix/build_retry", data, lang=lang, strict=strict)

    def retry_user(self, *, finding: dict,
                   prev: list[tuple[str, str, str]],
                   test_out: str,
                   blobs: list[tuple[str, str]],
                   lang: str,
                   output_lines: int = 80,
                   strict: bool | None = None) -> str:
        """prev: [(relpath, old, new)]; blobs: [(relpath, baseline_text)]."""
        patches = "\n\n".join(
            self.render("fix/retry_patch",
                        {"relpath": r, "old": o, "new": n}, lang=lang)
            for r, o, n in prev)
        baseline = "\n\n".join(
            self.render("fix/file_block", {"relpath": r, "text": t}, lang=lang)
            for r, t in blobs)
        return self.render("fix/retry_user", {
            "finding": finding["text"],
            "patches": patches,
            "output": "\n".join(test_out.splitlines()[:output_lines]),
            "blobs": baseline,
        }, lang=lang, strict=strict)

# TODO: rework to attach it to pp
_builder: PromptBuilder | None = None


def builder() -> PromptBuilder:
    global _builder
    if _builder is None:
        from paths import ProjectPaths
        _builder = PromptBuilder(ProjectPaths.global_prompt_path)
    return _builder



