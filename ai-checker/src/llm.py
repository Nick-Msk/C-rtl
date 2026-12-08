"""LM Studio client. ALL HTTP calls to the LLM go through here.

No sqlite3, no git, no file I/O — only HTTP + config lookup.
Callers pass messages, get strings back. Failure modes are
requests.RequestException (re-exported) and LLMError.
"""
from __future__ import annotations

import json
import sys

import requests

import db

# Re-export so callers can `except llm.RequestException:` without
# importing requests themselves.
RequestException = requests.RequestException


class LLMError(Exception):
    """Reserved for semantic errors (no models, invalid payload)."""


def _url(base_url: str, path_param: str) -> str:
    """base + api_prefix + endpoint — the single place URLs are glued.
    Another addressing (e.g. /api + /tags) is a config change, not code."""
    prefix = str(db.param("llm", "api_prefix")).rstrip("/")
    return f"{base_url.rstrip('/')}{prefix}{db.param('llm', path_param)}"


# ── Config resolution ────────────────────────────────────────────────
# Priority: explicit CLI > DB param > env var > default.
def resolve_url(explicit: str = "") -> str:
    return explicit or str(db.param("llm", "url"))


# ── HTTP primitives ─────────────────────────────────────────────────
def check_health(base_url: str) -> list[str]:
    """Caller-friendly wrapper: list_models or sys.exit with a clear msg."""
    try:
        models = list_models(base_url)
    except RequestException as exc:
        sys.exit(f"ERROR: cannot reach LM Studio at {base_url}: {exc}")
    if not models:
        sys.exit("ERROR: LM Studio reports no loaded models")
    return models


def chat(base_url: str, 
         model: str, 
         messages: list[dict],
         *, 
         temperature: float = 0.2, 
         stream: bool = False,
         json_mode: bool = False,
         usage_out: dict | None = None):
    """POST completions.

    Streaming: yields str pieces; final SSE event may carry `usage`.
    Non-stream: yields exactly one str (the full response).
    """
    url = _url(base_url, "chat_path")
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "stream": stream,
    }
    if stream:
        payload["stream_options"] = {"include_usage": True}
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    r = requests.post(
        url,
        json=payload,
        headers=_auth_headers(),
        stream=stream,
        timeout=int(db.param("llm", "timeout")),
    )

    r.raise_for_status()

    if not stream:
        data = r.json()
        if usage_out is not None:
            usage_out.update(data.get("usage") or {})
        yield data["choices"][0]["message"]["content"]
        return

    r.encoding = "utf-8"
    for line in r.iter_lines(decode_unicode=True):
        if not line or not line.startswith("data:"):
            continue
        chunk = line[5:].strip()
        if chunk == "[DONE]":
            break
        try:
            ev = json.loads(chunk)
        except json.JSONDecodeError:
            continue
        u = ev.get("usage")
        if u and usage_out is not None:
            usage_out.update(u)
        choices = ev.get("choices") or []
        if not choices:
            continue
        piece = choices[0].get("delta", {}).get("content")
        if piece:
            yield piece


def chat_once(base_url: str, 
              model: str, 
              messages: list[dict],
              *, 
              temperature: float = 0.2,
              json_mode: bool = False,
              usage_out: dict | None = None) -> str:
    """Non-streaming convenience: return the full response string."""
    out = ""
    for piece in chat(base_url, 
                      model, 
                      messages,
                      temperature=temperature, 
                      stream=False,
                      json_mode=json_mode,
                      usage_out=usage_out):
        out = piece
    return out


def resolve_api_key(explicit: str = "") -> str:
    return explicit or str(db.param("llm", "api-key"))


def _auth_headers() -> dict[str, str]:
    key = resolve_api_key()
    return {"Authorization": f"Bearer {key}"} if key else {}


def _url(base_url: str, path_param: str) -> str:
    """base + api_prefix + endpoint — единственное место склейки."""
    prefix = str(db.param("llm", "api_prefix")).rstrip("/")
    return f"{base_url.rstrip('/')}{prefix}{db.param('llm', path_param)}"


def resolve_model(base_url: str, explicit: str = "") -> str:
    if explicit:
        return explicit
    v = str(db.param("llm", "model_name"))
    if v:
        return v
    models = list_models(base_url)
    if not models:
        raise LLMError(f"no models loaded at {base_url}")
    return pick_model(models)


def pick_model(models: list[str], preferred: str = "") -> str:
    if preferred:
        return preferred
    prefer = str(db.param("llm", "model_prefer")).lower()
    for m in models:
        if prefer and prefer in m.lower():
            return m
    return models[0]


def list_models(base_url: str) -> list[str]:
    r = requests.get(
        _url(base_url, "models_path"),
        headers=_auth_headers(),
        timeout=int(db.param("llm", "health_timeout")),
    )
    r.raise_for_status()
    return [m["id"] for m in r.json().get("data", [])]

