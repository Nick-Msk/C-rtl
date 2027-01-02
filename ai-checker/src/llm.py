"""LM Studio client. ALL HTTP calls to the LLM go through here.

No sqlite3, no git, no file I/O — only HTTP + config lookup.
Callers pass messages, get strings back. Failure modes are
requests.RequestException (re-exported) and LLMError.
"""
from __future__ import annotations

import json
import re
import sys

import requests

import db

# Re-export so callers can `except llm.RequestException:` without
# importing requests themselves.
RequestException = requests.RequestException

_OVERFLOW_RE = re.compile(
    r"context (?:size|length|window)|n_ctx|too many tokens|"
    r"too large to process|exceeds? the .{0,20}context", re.IGNORECASE)
_TOKENS_RE = re.compile(
    r"(?:maximum context length is|context size:?|n_ctx[ =:]*)\s*(\d+)"
    r".*?(?:resulted in|requested|input|prompt)[^\d]{0,20}(\d+)", re.IGNORECASE | re.DOTALL)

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
         usage_out: dict | None = None,
         timeout: int | None = None):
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
        timeout=timeout if timeout is not None 
                            else int(db.param("llm", "timeout")),
    )
    if r.status_code >= 400:
        body = _server_error(r)
        if r.status_code in (400, 413, 500) and _OVERFLOW_RE.search(body):
            m = _TOKENS_RE.search(body)
            raise ContextOverflow(f"{model}: {body}", model=model,
                                  ctx_tokens=int(m.group(1)) if m else None,
                                  asked_tokens=int(m.group(2)) if m else None)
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
              usage_out: dict | None = None,
              timeout: int | None = None) -> str:
    """Non-streaming convenience: return the full response string."""

    out = ""
    for piece in chat(base_url, 
                      model, 
                      messages,
                      temperature=temperature, 
                      stream=False,
                      json_mode=json_mode,
                      usage_out=usage_out,
                      timeout=timeout):
        out = piece
    return out


def resolve_api_key(explicit: str = "") -> str:
    return explicit or str(db.param("llm", "api-key"))


def _auth_headers() -> dict[str, str]:
    key = resolve_api_key()
    return {"Authorization": f"Bearer {key}"} if key else {}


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


class ContextOverflow(RequestException):
    """Вход не влезает в контекст/батч модели. Подкласс RequestException:
    существующие `except llm.RequestException` продолжают работать,
    а точный except даёт рецепт вместо бессмысленного retry тем же payload."""
    def __init__(self, msg, *, model="", ctx_tokens=None, asked_tokens=None):
        super().__init__(msg)
        self.model = model
        self.ctx_tokens = ctx_tokens
        self.asked_tokens = asked_tokens

def _server_error(r) -> str:
    try:
        data = r.json()
    except ValueError:
        return (r.text or "")[:500]
    err = data.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err)
    return str(err or data.get("message") or (r.text or "")[:500])


def overflow_hint(exc: ContextOverflow, module: str, name: str,
                  current: int) -> str:
    """Единственное место, где печатается рецепт правки параметра.
    Величина — из отношения, которое сообщил САМ сервер; курс
    символов на токен не угадываем."""
    if exc.ctx_tokens and exc.asked_tokens and exc.asked_tokens > exc.ctx_tokens:
        want = max(1000, int(current * exc.ctx_tokens / exc.asked_tokens * 0.9))
    else:
        want = max(1000, current // 2)
    return (f"input does not fit the model context ({exc.model})\n"
            f"  lower {module}.{name}: {current} -> ~{want}\n"
            f"  make ai-config-set MODULE={module} NAME={name} VALUE={want}")
