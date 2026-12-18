import asyncio
import sys

import httpx
import pytest

from gateway.app import create_app
from gateway.config import validate

WORKER = r"""
import http.server,json,socket,sys,time
flag="--context" if "--context" in sys.argv else "-c"
assert sys.argv[sys.argv.index(flag)+1]=="8192"
if flag=="-c":
    for batch in ["--batch-size","--ubatch-size"]:
        assert sys.argv[sys.argv.index(batch)+1]=="8192"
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
        "context_options": [dict(context=8192, load_bytes=20_000_000, request_bytes=2_000_000)],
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
            control = {"Authorization": "Bearer " + "a" * 32}
            load = "/api/services/decisions/load"
            for size in (0, True, "8192", 4097):
                assert (
                    await c.post(load, headers=control, json={"model": "demo", "context": size})
                ).status_code == 422
            before = aux.aux_fp("decisions", "demo")
            view = aux.view()["decisions"]["footprints"]["demo"]
            assert view["by_context"]["8192"]["needs_bytes"] == 22_000_000
            assert view["default_context"] == 4096
            result = await c.post(load, headers=control, json={"model": "demo", "context": 8192})
            assert result.status_code == 200, result.text
            assert result.json()["decisions"]["context"] == 8192
            assert aux.aux_fp("decisions", "demo") != before
            assert spec["context"] == 4096
            assert (
                await c.post(load, headers=control, json={"model": "demo", "context": 4096})
            ).status_code == 409
            assert (await c.get(path + "/models")).json()["data"][0]["capabilities"][
                "max_context"
            ] == 8192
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


def test_decision_restore_pins_size_and_rejects_removed_option(tmp_path):
    from types import SimpleNamespace

    from gateway.auxiliary import Auxiliary

    base = {
        "context": 4096,
        "context_options": [dict(context=8192, load_bytes=100, request_bytes=10)],
    }
    options = {"restore": "after_clean_shutdown", "decisions": {"models": {"demo": base}}}
    manager = SimpleNamespace(state_dir=tmp_path)
    aux = Auxiliary(manager, options)
    svc = aux.get("decisions")
    svc.enabled = True
    svc.desired_model = "demo"
    svc.selected_context = 8192
    aux._save_state(clean_shutdown=True)
    manual = Auxiliary(manager, dict(options, restore="never"))
    previous = manual.get("decisions").previous
    assert previous["desired_model"] == "demo" and previous["context"] == 8192
    aux._save_state(clean_shutdown=True)
    restored = Auxiliary(manager, options)
    assert restored.get("decisions").spec("demo")["context"] == 8192
    restored.get("decisions").suspended_reason = "over_budget"
    restored._models_view = lambda service: {}
    assert restored.view()["decisions"]["context"] == 8192
    restored._save_state(clean_shutdown=True)
    base.pop("context_options")
    missing = Auxiliary(manager, options).get("decisions")
    assert missing.desired_model is None
    assert missing.last_error


@pytest.mark.parametrize(
    "option",
    [
        {"context": 4096, "load_bytes": 1, "request_bytes": 1},
        {"context": 8192, "load_bytes": 1},
        {"context": 8192, "load_bytes": 1, "request_bytes": True},
        {"context": 8192, "load_bytes": 1, "request_bytes": 1, "runner": "/other"},
    ],
)
def test_context_option_validation(option):
    from gateway import decisions

    with pytest.raises(ValueError):
        decisions.validate(
            dict(
                backend="llama_server",
                plane="cpu",
                runner="/runner",
                upstream_model="demo",
                load_bytes=1,
                request_bytes=1,
                context=4096,
                context_options=[option],
            )
        )
