import asyncio
import sys

import httpx
import pytest

from gateway.app import create_app
from gateway.config import validate

WORKER = r"""
import http.server,json,socket,sys,time
host=sys.argv[sys.argv.index("--host")+1]
class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def send(self,result):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(result).encode())
    def do_GET(self):
        self.send({"status":"ok"})
    def do_POST(self):
        body=json.loads(self.rfile.read(int(self.headers["content-length"])))
        if body["state"]=="wait":
            time.sleep(10)
        self.send({"model":body["model"],"answers":{k:{"type":"noul","noul":1.0} for k in body["questions"]}})
if host=="127.0.0.1":
    server=http.server.HTTPServer((host,int(sys.argv[sys.argv.index("--port")+1])),Handler)
else:
    import socketserver
    server=socketserver.UnixStreamServer(host,Handler)
server.serve_forever()
"""


@pytest.mark.parametrize("backend", ["gufo_decision", "llama_server"])
async def test_worker_lifecycle(tmp_path, backend):
    runner = tmp_path / "worker"
    runner.write_text("#!" + sys.executable + "\n" + WORKER)
    runner.chmod(0o700)
    spec = {
        "path": str(tmp_path / "fixture"),
        "runner": str(runner),
        "plane": "gpu" if backend == "gufo_decision" else "cpu",
        "backend": backend,
        "context": 4096,
        "upstream_model": "native",
        "load_bytes": 10**7,
        "request_bytes": 10**6,
    }
    cfg = {
        "engines": {"one": {"models": {}}},
        "native_matchers": [{"argv_contains": str(runner)}],
        "auxiliary": {
            "minimum_free_bytes": 1,
            "host_baseline_bytes": 1,
            "decisions": {"models": {"demo": spec}, "request_timeout_s": 2, "max_queue_depth": 1},
        },
    }
    validate(cfg)
    with pytest.raises(ValueError):
        validate({**cfg, "auxiliary": {"decisions": {"models": {"bad": dict(spec, load_bytes=0)}}}})
    app = create_app(cfg, "a" * 32, "b" * 32, tmp_path)
    aux = app.state.auxiliary
    manager = app.state.manager
    service = aux.get("decisions")
    body = {
        "model": "decision-active",
        "state": "hello",
        "questions": {"greeting": {"type": "noul", "instructions": "Greeting?"}},
    }
    path = "/v1/systemone"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
            headers={"Authorization": "Bearer " + "b" * 32},
        ) as c:
            assert (await c.post("/api/services/decisions/enable", json={})).status_code in (
                401,
                403,
            )
            assert (await c.post(path, content=b"NaN")).status_code == 400
            await aux.enable("decisions", True)
            await aux.load("decisions", "demo")
            assert manager.native_processes() == []
            assert (await c.get(path + "/models")).json()["active_model"] == "demo"
            assert (await c.get("/v1/models")).json()["data"] == []
            assert (await c.post(path, json=body)).json()["model"] == "native"
            assert (await c.post(path, json=dict(body, images=["bad"]))).status_code == 422
            assert (await c.post(path, json=dict(body, model="unknown"))).status_code == 409
            first = asyncio.create_task(c.post(path, json=dict(body, state="wait")))
            async with asyncio.timeout(3):
                while not service.busy:
                    await asyncio.sleep(0.01)
            await asyncio.sleep(0.25)
            queued = asyncio.create_task(c.post(path, json=body))
            async with asyncio.timeout(3):
                while service.llama_requests < 2:
                    await asyncio.sleep(0.01)
            assert (await c.post(path, json=body)).status_code == 429
            assert (await first).status_code == 504
            assert (await queued).json()["detail"] == "Decision worker changed"
            assert service.process is None and not service.busy
    finally:
        await aux.close()
        await manager.close()
