"""Commit + verify with model retries after a failed build/test.

fix.py::_apply_or_report stays linear: one call, one dict back,
RuntimeError on failure (the caller's existing except handles it).
The retry loop, the re-ask prompt and the commit-message builder
live here; this module never imports fix.py.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import db
import llm
from common import ROOT
from gitutil import blob_text, commit_one_fix
from paths import ProjectPaths
from report import add_chunk_usage, measure

RETRY_SYSTEM = """
You proposed a patch for a C/C++ finding; applying it to the pristine
baseline broke `make test`. You receive: the finding, your previous
patch, the compiler/test output, and the BASELINE content of every
file you edited. Each retry starts again from the pristine baseline:
your previous patch is NOT present in these files.
Produce a COMPLETE replacement patch against the baseline text shown.
old_snippet: EXACT verbatim lines from the baseline content below,
including all tabs/spaces. new_snippet must differ.
Fix the compile/test errors (missing return, undeclared symbol, wrong
arity, test asserting the old API) while still addressing the finding.
If a test asserts the old buggy behaviour the finding corrects, update
that test too; never delete assertions just to silence errors.
Output one JSON object, no prose, no fences:
{"commit_subject": "English imperative <= 60 chars",
 "edits": [{"file": "...", "old_snippet": "...", "new_snippet": "...",
            "explanation": "one line"}]}
If unrecoverable from what you see: {"class": "needs_review",
 "reason": "..."} instead.
"""


def build_commit_msg(finding: dict, 
                     rel: str, 
                     reason: str,
                     explanation: str, *,
                     commit_subject: str = "",
                     module: str = "",
                     branch: str = "") -> str:
    """fix(ngutils/<proj>): <english subject> (<branch>)."""
    subject = (commit_subject or explanation).splitlines()[0].strip()
    subject = subject.rstrip(" .,;:!?()[]")
    if len(subject) > 60:
        subject = subject[:57].rstrip(" .,;:!?()[]") + "..."
    if not subject:
        subject = "auto-fix"
    scope = f"ngutils/{module}" if module else "ngutils"
    header = f"fix({scope}): {subject}"
    if branch:
        header += f" ({branch})"
    body = (f"Section: {finding['section']}\n"
            f"Finding: {finding.get('id', '?')}\n"
            f"File:    {rel}\n"
            f"Reason:  {reason}\n"
            f"Change:  {explanation}\n")
    return (f"{header}\n\n{body}\n"
            f"Full finding:\n{finding['text']}\n\n"
            f"Applied by ai-checker/fix.py\n")


def _retry_model(args, ctx: dict) -> str | None:
    """Model for post-verify retries; '(cached)' means classification
    never called the LLM, but the endpoint is up — exactly the case
    retries exist for. Resolved once per run; None if unreachable."""
    if "retry_model" in ctx:
        return ctx["retry_model"]
    m = ctx.get("model") or ""
    if m and m != "(cached)":
        ctx["retry_model"] = m
        return m
    
    try:
        llm.check_health(args.base_url)
        m = llm.resolve_model(args.base_url, args.model)
        db.llmrun_set_model(ctx["fix_runid"], m)
    except (Exception, SystemExit) as exc:  # noqa: BLE001
        print(f"  warn: retry model unavailable: {exc}", file=sys.stderr)
        m = None
    ctx["retry_model"] = m
    return m


def _retry_edits(finding: dict, 
                 module: str,
                 prev: list[tuple[Path, dict]], 
                 test_out: str,
                 args, 
                 model: str, 
                 ctx: dict):
    """ONE re-ask after a verify failure.
    Contract: (parsed_pairs, commit_subject, None) | (None, "", error).
    EVERY return below is a 3-tuple — this is the only 3-valued
    function in the pipeline."""
    parts = [f"# Finding\n{finding['text']}",
             "# Your previous patch (broke tests)"]
    parts += [f"--- {p.relative_to(ROOT)}\nOLD:\n{e['old_snippet']}\n"
              f"NEW:\n{e['new_snippet']}" for p, e in prev]
    parts.append("# Compiler/test output\n"
                 + "\n".join(test_out.splitlines()[:80]))
    parts.append("# Baseline content (pristine; the retry applies here)")
    for p, _ in prev:
        blob = blob_text(ctx["base_sha"], p)
        if blob is None:
            return None, "", f"cannot read baseline {p.relative_to(ROOT)}"
        parts.append(f"### {p.relative_to(ROOT)}\n```\n{blob}\n```")
    user = "\n\n".join(parts)

    c, l = measure(RETRY_SYSTEM, user)
    ctx["usage"]["chars"] += c
    ctx["usage"]["lines"] += l
    try:
        db.llmrun_add_volume(ctx["fix_runid"], 0, 0, c, l)
    except Exception as exc:  # noqa: BLE001
        print(f"  warn: volume stats write failed: {exc}", file=sys.stderr)

    chunk_usage: dict = {}
    try:
        raw = llm.chat_once(args.base_url, model,
                            [{"role": "system", "content": RETRY_SYSTEM},
                             {"role": "user",   "content": user}],
                            temperature=ctx["fix_temp"],
                            usage_out=chunk_usage)
    except llm.RequestException as exc:
        return None, "", f"LLM: {exc}"
    add_chunk_usage(ctx["usage"], chunk_usage)

    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw)
    try:
        verdict = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, "", f"bad JSON: {exc}"
    if verdict.get("class") == "needs_review":
        return None, "", f"model gave up: {verdict.get('reason', '')}"
    edits = verdict.get("edits") or []
    if not edits:
        return None, "", "no edits"
    parsed: list[tuple[Path, dict]] = []
    for e in edits:
        rel, old, new = (e.get("file", ""), e.get("old_snippet", ""),
                         e.get("new_snippet", ""))
        if not rel or not old or not new or old == new:
            return None, "", f"missing/identical snippet in {rel}"
        p = (ROOT / rel).resolve()
        try:
            pp = ProjectPaths.current()
            module_root = pp.module_root(module).resolve()
            #TODO: rework.  p.relative_to(project.resolve())
            p.relative_to(module_root) 
        except ValueError:
            return None, "", f"outside module: {rel}"
        blob = blob_text(ctx["base_sha"], p)
        if blob is None or old not in blob:
            return None, "", f"old_snippet not in baseline: {rel}"
        parsed.append((p, e))
    return parsed, verdict.get("commit_subject", ""), None

def _is_verify_failure(msg: str, module: str,
                       targets: list[str]) -> bool:
    """Only build/test/analyze failures are retryable; snippet/apply
    errors are not (they need a refetch, not a rebuild).
    Substring, not prefix: commit_one_fix wraps verify errors as
    'commit <sha> on <branch>: <target> failed:'."""
    first = msg.splitlines()[0] if msg else ""
    return any(f"{t.format(module=module)} failed" in first
               for t in targets)


def commit_with_retries(*, 
                        module: str, 
                        finding: dict, 
                        args, 
                        ctx: dict,
                        chunk_id: int, 
                        local_id: int, 
                        branch: str,
                        edits: list[tuple[Path, dict]],
                        subject: str, 
                        reason: str, 
                        explanation: str,
                        verify) -> dict:
    """Commit; on verify failure re-ask the model and retry from the
    pristine baseline, up to llm.retry_rebuild_count extra attempts.
    Returns final bookkeeping; raises RuntimeError on any failure."""
    retries = int(db.get_param("llm", "retry_rebuild_count", 2))
    targets = ctx.get("verify_targets") or []
    files = [str(p.relative_to(ROOT)) for p, _ in edits]
    commit_msg = build_commit_msg(
        finding, 
        ", ".join(files), 
        reason, explanation,
        commit_subject=subject, 
        module=module,
        branch=branch)

    for attempt in range(retries + 1):
        triples = [(p, e["old_snippet"], e["new_snippet"])
                   for p, e in edits]
        try:
            sha, _ = commit_one_fix(module, 
                                    ctx["check_runid"],
                                    chunk_id, 
                                    local_id, 
                                    ctx["base_sha"],
                                    branch, 
                                    triples, 
                                    commit_msg,
                                    verify=verify)
        except RuntimeError as exc:
            msg = str(exc)
            if (attempt >= retries
                    or not _is_verify_failure(msg, module, targets)):
                raise
            model = _retry_model(args, ctx)
            if not model:
                raise
            print(f"  retry {attempt + 1}/{retries}: tests failed, "
                  f"re-asking model", file=sys.stderr)
            fixed, subj, err = _retry_edits(finding, 
                                            module, 
                                            edits, 
                                            msg,
                                            args, 
                                            model, 
                                            ctx)
            if err:
                raise RuntimeError(f"{msg}\nretry {attempt + 1}: {err}")
            edits = fixed
            subject = subj or subject
            explanation = "; ".join(
                e.get("explanation", "") for _, e in edits
                if e.get("explanation"))
            files = [str(p.relative_to(ROOT)) for p, _ in edits]
            commit_msg = build_commit_msg(
                finding, 
                ", ".join(files), 
                reason, 
                explanation,
                commit_subject=subject, 
                module=module,
                branch=branch)
            print(f"  retry {attempt + 1}/{retries}: corrected patch "
                  f"({len(edits)} edit(s): {', '.join(files)})",
                  file=sys.stderr)
            continue
        return {"sha": sha, "edits": edits, "subject": subject,
                "explanation": explanation, "files": files,
                "commit_msg": commit_msg,
                "subject_line": commit_msg.split("\n\n", 1)[0]}
    raise RuntimeError("commit_with_retries: unreachable")
