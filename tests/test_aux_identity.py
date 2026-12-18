import asyncio
import sys

from gateway import aux_llama
from gateway.auxiliary import Auxiliary
from gateway.core import Manager, identity


async def test_only_live_managed_embedding_runner_is_exempt(tmp_path, monkeypatch):
    marker = str(tmp_path / "llama-server")
    config = {"engines": {}, "native_matchers": [{"argv_contains": marker}]}
    manager = Manager(config, tmp_path)
    spec = {
        "backend": "llama.cpp",
        "path": str(tmp_path / "model.gguf"),
        "runner": marker,
        "context": 2048,
        "load_bytes": 1024,
        "request_bytes": 1024,
    }
    options = {
        "embeddings": {"models": {"embed": spec}},
        "minimum_free_bytes": 1,
        "host_baseline_bytes": 1,
    }
    aux = manager.auxiliary = Auxiliary(manager, options)
    args = [sys.executable, "-c", "import time; time.sleep(60)", marker]

    async def ready(process, directory):
        assert process.returncode is None

    monkeypatch.setattr(aux_llama, "launch_args", lambda *_: args)
    monkeypatch.setattr(aux_llama, "wait_ready", ready)
    other = None
    try:
        await aux.enable("embeddings", True)
        await aux.load("embeddings", "embed")
        assert manager.native_processes() == []
        other = await asyncio.create_subprocess_exec(*args)
        assert manager.native_processes() == [identity(other.pid)]
        service = aux.get("embeddings")
        pid, started = identity(service.process.pid)
        service.leader = (pid, started - 1)
        assert (pid, started) in manager.native_processes()
    finally:
        if other is not None:
            other.kill()
            await other.wait()
        await aux.close()
        await manager.close()
