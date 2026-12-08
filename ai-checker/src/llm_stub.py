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
from common import parse_findings

MODEL = "emulated"


class _Handler(BaseHTTPRequestHandler):
    fixtures: ClassVar[Path] = Path()
    journal: ClassVar[Path] = Path()
    names: ClassVar[dict[str, str]] = {}
    project: ClassVar[str] = ""          # bound per case by serve()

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
        if self.path.rstrip("/").endswith("/models"):
            self._send(200, {"object": "list",
                             "data": [{"id": MODEL, "object": "model"}]})
        else:
            self._send(404, {"error": "not found"})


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
            self._send(200, {"id": "stub", "object": "chat.completion",
                             "model": MODEL, "usage": usage,
                             "choices": [{"index": 0, "finish_reason": "stop",
                                          "message": {"role": "assistant",
                                                      "content": answer}}]})

    def _stream(self, answer: str, usage: dict) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        def chunk(delta, finish=None, extra=None):
            obj = {"id": "stub", "object": "chat.completion.chunk",
                   "model": MODEL,
                   "choices": [{"index": 0, "delta": delta,
                                "finish_reason": finish}]}
            obj.update(extra or {})
            self.wfile.write(b"data: " + json.dumps(obj).encode() + b"\n\n")

        for i in range(0, len(answer), 256):
            chunk({"content": answer[i:i + 256]})
        chunk({}, finish="stop", extra={"usage": usage})
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def serve(fixtures: Path, journal: Path, names: dict[str, str], *,
          project: str):
    """One stub instance per case, bound to that case's project.
    Routing by prompt substring is ambiguous (testprj1 matches a
    testprj2 prompt); the orchestrator knows the project exactly."""
    d = fixtures / project
    for role in ("report", "classifier"):
        p = d / names[role]
        if not p.is_file():
            raise AssertionError(f"stub: missing fixture {p}")
    h = type("H", (_Handler,), {"fixtures": fixtures, "journal": journal,
                                "names": names, "project": project})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), h)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"
