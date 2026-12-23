"""Canned LLM endpoint for the sandbox. The system under test does not
know it exists: llm.url in the TEST db points here, so check.py takes
its normal path (resolve model -> POST /v1/chat/completions -> stream
-> usage). Answers come from tests/fixtures/<project>/.
"""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from common import parse_findings  # noqa: E402sx
from db import base as db  # noqa: E402  param(): llm.*
from db import testbase  # noqa: E402  test_param(): test.stub_*


class _Handler(BaseHTTPRequestHandler):
    fixtures: ClassVar[Path] = Path()
    journal: ClassVar[Path] = Path()
    names: ClassVar[dict[str, str]] = {}
    project: ClassVar[str] = ""
    model: ClassVar[str] = ""
    chunk: ClassVar[int] = 256
    models_path: ClassVar[str] = ""
    chat_path: ClassVar[str] = ""

    def log_message(self, *a):    # silence stderr spam
        pass

    def _send(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.rstrip("/") == self.models_path:
            self._send(200, {"object": "list",
                             "data": [{"id": self.model, "object": "model"}]})
        else:
            self._send(404, {"error": f"no route {self.path}"})


    def _answer(self, project: str, sysmsg: str, user: str):
        d = self.fixtures / project
        report = (d / self.names["report"]).read_text("utf-8")
        if '"class"' in sysmsg or "JSON object" in sysmsg:
            verdicts = json.loads((d / self.names["classifier"]).read_text("utf-8"))
            for f in parse_findings(report):
                probe = f["text"][:60]
                if probe and probe in user:
                    v = verdicts.get(f["id"]) or {
                        "class": "needs_review",
                        "reason": f"stub: no fixture for {f['id']}"}
                    return "classify", json.dumps(v, ensure_ascii=False), f["id"]
            return "classify", json.dumps(
                {"class": "needs_review", "reason": "stub: unmatched finding"}), None
        return "check", report, None

    def do_POST(self):
        if self.path.rstrip("/") != self.chat_path:
            self._send(404, {"error": f"no route {self.path}"})
            return
        
        n = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(n) or b"{}")
        msgs = req.get("messages") or []
        sysmsg = " ".join(m.get("content", "") for m in msgs
                          if m.get("role") == "system")
        user = " ".join(m.get("content", "") for m in msgs
                        if m.get("role") != "system")
        project = self.project
        kind, answer, fid = self._answer(project, sysmsg, user)
        with self.journal.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"kind": kind, "project": project,
                                 "finding": fid}, ensure_ascii=False) + "\n")
        usage = {"prompt_tokens": (len(sysmsg) + len(user)) // 4,
                 "completion_tokens": len(answer) // 4,
                 "total_tokens": (len(sysmsg) + len(user) + len(answer)) // 4}
        if req.get("stream"):
            self._stream(answer, usage)
        else:
            self._send(200, {"id": "stub", 
                             "object": "chat.completion",
                             "model": self.model, 
                             "usage": usage,
                             "choices": [{"index": 0, 
                                          "finish_reason": "stop",
                                          "message": {"role": "assistant",
                                                      "content": answer}}]})

    def _stream(self, answer: str, usage: dict) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        def chunk(delta, finish=None, extra=None):
            obj = {"id": "stub", 
                   "object": "chat.completion.chunk",
                   "model": self.model,
                   "choices": [{"index": 0, 
                                "delta": delta,
                                "finish_reason": finish}]}
            
            obj.update(extra or {})
            self.wfile.write(b"data: " + json.dumps(obj).encode() + b"\n\n")

        for i in range(0, len(answer), self.chunk):
            chunk({"content": answer[i:i + self.chunk]})
        chunk({}, finish="stop", extra={"usage": usage})
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def serve(fixtures: Path, 
          journal: Path, 
          names: dict[str, str], 
          *,
          project: str):
    """One stub instance per case, bound to that case's project.
    Все параметры снимаются из ТЕСТОВОЙ БД: система под тестом
    (TESTING=1) читает её же, значит маршруты/порт обязаны совпасть."""
    d = fixtures / project
    for role in ("report", "classifier"):
        p = d / names[role]
        if not p.is_file():
            raise AssertionError(f"stub: missing fixture {p}")

    # Снимок один раз, внутри test-контекста. Живой поток БД не читает:
    # хендлер работает с ClassVar, запечёнными ниже — поэтому обёртка
    # нужна только вокруг снятия, не вокруг времени жизни сервера.
    with testbase.use_test_db():
        prefix = str(db.param("llm", "api_prefix")).rstrip("/")
        model = str(testbase.test_param("stub_model"))
        chunk = int(testbase.test_param("stub_chunk"))
        models_path = prefix + str(db.param("llm", "models_path"))
        chat_path = prefix + str(db.param("llm", "chat_path"))
        host = str(testbase.test_param("stub_host"))
        port = int(testbase.test_param("stub_port"))

    h = type("H", (_Handler,), {
        "fixtures": fixtures,
        "journal": journal,
        "names": names,
        "project": project,
        "model": model,
        "chunk": chunk,
        "models_path": models_path,
        "chat_path": chat_path,
    })
    srv = ThreadingHTTPServer((host, port), h)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://{host}:{srv.server_address[1]}"

