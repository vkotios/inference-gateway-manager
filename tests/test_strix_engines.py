"""Strix Halo engine catalog, configuration and conflict tests; fixtures are not model inference."""

import json
import shutil
import signal
import struct
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from gateway.app import create_app
from gateway.config import validate
from gateway.core import Manager, identity, signal_identity
from gateway.registry import Registry
from gateway.settings import select

ROOT = Path(__file__).resolve().parents[1]
STRIX_ENGINES = {"halogen", "halogen-flash", "talus", "strixite"}
EXPECTED_PROBES = {
    "halogen": "gateway_only",
    "halogen-flash": "gateway_only",
    "talus": "slots",
    "strixite": "gateway_only",
}


def example_config():
    return validate(json.loads((ROOT / "examples/config.example.json").read_text()))


@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_session_selection_renders_native_arguments(count):
    from gateway.settings import select

    flags = {
        "llama": "--parallel",
        "strata": "--parallel",
        "gufo": "--sessions",
        "kyojin": "--sessions",
        "lucebox": "--max-concurrency",
        "ds4a": "--batched-session",
        "halogen": None,
        "halogen-flash": None,
    }
    cfg = example_config()
    for engine, flag in flags.items():
        group = cfg["engines"][engine]
        for spec in [*group["models"].values(), *group["profiles"].values()]:
            chosen, settings = select(spec, slots=count)
            argv = chosen["argv"]
            assert chosen["chat_slots"] == settings["slots"] == count
            if flag:
                assert argv[argv.index(flag) + 1] == str(count)
            else:
                assert f"HALOGEN_KV_SLOTS={count}" in argv
            if engine in ("llama", "kyojin"):
                ctx = "--ctx-size" if engine == "llama" else "--ctx"
                assert int(argv[argv.index(ctx) + 1]) == spec["context"] * count
            if engine == "halogen-flash":
                assert f"HALOGEN_KV_POOL_POSITIONS={spec['context'] * count}" in argv


def test_example_config_loads_all_strix_halo_engines():
    cfg = example_config()
    assert STRIX_ENGINES <= set(cfg["engines"])
    for engine in STRIX_ENGINES:
        spec = next(iter(cfg["engines"][engine]["models"].values()))
        assert spec["probe"] == EXPECTED_PROBES[engine]
        assert spec["base_url"].startswith("http://127.0.0.1:80")
        assert spec["context_limits"]["adjustable"] is True
        profile = next(iter(cfg["engines"][engine]["profiles"].values()))
        assert any("{path}" in arg for arg in profile["argv"]) or "{path}" in json.dumps(
            profile.get("config_template", {})
        )
    halogen = cfg["engines"]["halogen"]["profiles"]["hgn"]
    assert halogen["format"] == "native" and halogen["extensions"] == [".hgn"]
    for engine in ("halogen", "halogen-flash"):
        argv = cfg["engines"][engine]["models"][next(iter(cfg["engines"][engine]["models"]))][
            "argv"
        ]
        assert argv[0] in ("podman", "docker")
        assert "IGM_ENGINE_RUN_ID={launch_id}" in argv
        assert "/dev/kfd" in argv and "/dev/dri" in argv


@pytest.mark.asyncio
async def test_example_catalog_includes_strix_engines_without_private_launch_details(tmp_path):
    cfg = example_config()
    cfg["allowed_hosts"] = ["testserver"]
    cfg["native_matchers"] = [{"argv_contains": str(tmp_path)}]
    app = create_app(cfg, "a" * 32, "b" * 32, tmp_path)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"Authorization": "Bearer " + "a" * 32},
        ) as client:
            catalog = (await client.get("/api/engines")).json()["engines"]
            assert STRIX_ENGINES <= {e["id"] for e in catalog}
            assert "/opt/" not in json.dumps(catalog)
            assert "argv" not in json.dumps(catalog)
            assert "ghcr.io" not in json.dumps(catalog)
            for engine_id in STRIX_ENGINES:
                engine = next(e for e in catalog if e["id"] == engine_id)
                model = engine["models"][0]
                assert model["enabled"] is True and model["context"] == 32768
                selected = await client.post("/api/engine", json={"engine": engine_id})
                assert selected.status_code == 200
                assert (await client.get("/api/status")).json()["selected_engine"] == engine_id
    finally:
        await app.state.manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "engine,executable",
    [
        ("halogen", "halogen"),
        ("halogen-flash", "flash_serve"),
        ("talus", "talus-server"),
        ("strixite", "strix_server"),
        ("talus", "talus-cli"),
    ],
)
async def test_strix_native_matchers_detect_unmanaged_processes(
    tmp_path, monkeypatch, engine, executable
):
    config = example_config()
    process = SimpleNamespace(
        pid=987654,
        info={
            "exe": f"/opt/{engine}/bin/{executable}",
            "cmdline": [f"/opt/{engine}/bin/{executable}", "--model", "/models/model.gguf"],
        },
    )
    monkeypatch.setattr("gateway.core.psutil.process_iter", lambda attrs: [process])
    monkeypatch.setattr("gateway.core.identity", lambda pid: (pid, 123))
    manager = Manager(config, tmp_path)
    try:
        assert (987654, 123) in manager.native_processes()
        with pytest.raises(HTTPException) as exc:
            await manager.select_engine(engine)
        assert exc.value.status_code == 409
        assert manager.engine is None
        assert not manager.owned
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_talus_configured_lifecycle_streams_and_verifies_exit(tmp_path):
    import socket

    cfg = example_config()
    spec = cfg["engines"]["talus"]["models"]["qwen3.8-27b-talus"]
    assert spec["probe"] == "slots" and spec["ready_path"] == "/health"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    # Substitute only the unavailable external engine, retaining its probe/API config.
    fixture = str(Path(__file__).with_name("fixture_backend.py"))
    spec.update(
        argv=[sys.executable, fixture, str(port), str(tmp_path), "{context}", "{config_path}"],
        cwd=str(tmp_path),
        base_url=f"http://127.0.0.1:{port}",
    )
    cfg.update(allowed_hosts=["testserver"], startup_timeout=5)
    # Scope this lifecycle fixture independently of engines running on the host.
    cfg["native_matchers"] = [{"argv_contains": str(tmp_path)}]
    app = create_app(cfg, "a" * 32, "b" * 32, tmp_path)
    process = None
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"Authorization": "Bearer " + "a" * 32},
        ) as client:
            assert (await client.post("/api/engine", json={"engine": "talus"})).status_code == 200
            loaded = await client.post("/api/model", json={"model": "qwen3.8-27b-talus"})
            assert loaded.status_code == 200
            process = app.state.manager.process
            launch = json.loads(app.state.manager.launch_config_path.read_text())
            assert launch["exe"] == "/opt/talus/bin/talus-cli"
            assert launch["args"][launch["args"].index("--ctx") + 1] == "32768"
            state = (await client.get("/api/status")).json()
            assert state["phase"] == "ready" and state["native_busy"] is False
            assert state["occupancy_source"] == "native_slots_and_gateway"
            response = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer " + "b" * 32},
                json={"model": "qwen3.8-27b-talus", "messages": [], "stream": True},
            )
            assert response.status_code == 200
            assert response.text == "data: fixture\n\ndata: [DONE]\n\n"
            assert (
                await client.post("/api/engine", json={"engine": "strixite"})
            ).status_code == 200
            assert process.poll() is not None
            assert (await client.get("/api/status")).json()["selected_engine"] == "strixite"
            assert not app.state.manager.native_processes()
    finally:
        await app.state.manager.close()
        assert process is None or process.poll() is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "executable", ["halogen", "flash_serve", "talus-server", "talus-cli", "strix_server"]
)
async def test_actual_executable_names_detect_real_unmanaged_processes(tmp_path, executable):
    cfg = example_config()
    binary = tmp_path / executable
    # Copy a shell, not sleep: some distributions ship sleep inside a multi-call binary that picks
    # its applet from its own file name and exits for an engine's name. A shell ignores its name,
    # and `read` is a builtin, so the copy blocks on its stdin without starting a child process.
    shutil.copy2("/bin/sh", binary)
    process = subprocess.Popen(
        [str(binary), "-c", "read line"], stdin=subprocess.PIPE, start_new_session=True
    )
    manager = Manager(cfg, tmp_path)
    try:
        assert identity(process.pid) in manager.native_processes()
        with pytest.raises(HTTPException) as error:
            await manager.select_engine("strixite")
        assert error.value.status_code == 409
        assert not manager.owned
    finally:
        item = identity(process.pid)
        if item:
            signal_identity(item, signal.SIGTERM)
        process.wait(timeout=3)
        process.stdin.close()
        await manager.close()


@pytest.mark.parametrize("engine", ["halogen", "halogen-flash", "talus", "strixite"])
def test_profiles_bind_artifacts_and_context_without_losing_companions(tmp_path, engine):
    cfg = example_config()
    cfg["model_roots"] = {"models": str(tmp_path)}
    profile_id, profile = next(iter(cfg["engines"][engine]["profiles"].items()))
    suffix = {"halogen": ".hgn", "halogen-flash": ".hgn", "talus": ".gguf", "strixite": ".strixw"}[
        engine
    ]
    model = tmp_path / ("weights" + suffix)
    model.write_bytes(b"GGUF" + struct.pack("<IQQ", 3, 0, 0) if suffix == ".gguf" else b"fixture")
    for name in profile.get("required_files", []):
        (tmp_path / name).write_bytes(b"fixture")
    artifacts = {}
    for name, declaration in profile.get("artifacts", {}).items():
        if declaration["kind"] == "directory":
            path = tmp_path / name
            path.mkdir()
            for required in declaration["required_files"]:
                (path / required).write_text("{}")
        else:
            path = tmp_path / (name + declaration["extensions"][0])
            path.write_bytes(b"fixture")
        artifacts[name] = str(path)
    registry = Registry(cfg, tmp_path / "state")
    record = {
        "engine": engine,
        "profile": profile_id,
        "path": str(model),
        "model": "registered-test",
        "artifacts": artifacts,
    }
    _, spec, _ = registry.inspect(record)
    chosen, active = select(spec, context=65536)
    rendered = json.dumps(
        {key: value for key, value in chosen.items() if key != "_config_template"}
    )
    assert str(model) in rendered
    assert "{path}" not in rendered and "{artifact." not in rendered and "{context}" not in rendered
    assert active["context"] == 65536
    if engine.startswith("halogen"):
        argv = chosen["argv"]
        assert "HALOGEN_CHECKPOINT=" + str(model) in argv
        assert "HALOGEN_TOKENIZER=" + artifacts["tokenizer"] in argv
        context_var = "HALOGEN_CTX" if engine == "halogen-flash" else "HALOGEN_SLOT_CTX"
        assert context_var + "=65536" in argv
        assert argv[-1] == "all"
        assert chosen["probe"] == "gateway_only"
    elif engine == "talus":
        assert chosen["config_template"]["exe"] == "/opt/talus/bin/talus-cli"
        assert chosen["config_template"]["tokenizer"] == str(model)
        assert "--slots" not in chosen["argv"]
    else:
        assert chosen["argv"][0].endswith("/strix_server")
        assert chosen["argv"][chosen["argv"].index("--weights") + 1] == str(model)
        assert chosen["argv"][chosen["argv"].index("--capacity") + 1] == "65536"
    # A valid checkpoint alone must not permit registration with missing required assets.
    if artifacts:
        first = next(iter(artifacts.values()))
        path = Path(first)
        if path.is_dir():
            next(path.iterdir()).unlink()
        else:
            path.unlink()
        with pytest.raises(HTTPException):
            registry.inspect(record)
