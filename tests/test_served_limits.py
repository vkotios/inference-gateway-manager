import httpx

from gateway.app import create_app


async def test_discovery_tracks_effective_slot_context(tmp_path, monkeypatch):
    config = {
        "engines": {
            "test": {
                "models": {"chat": {"context": 32768}, "other": {"context": 4096}, "unknown": {}}
            }
        }
    }
    app = create_app(config, "a" * 32, "b" * 32, tmp_path)
    manager = app.state.manager
    monkeypatch.setattr(manager, "refresh_liveness", lambda: None)

    async def probe():
        manager.active_settings["context"] = 8192

    monkeypatch.setattr(manager, "native_busy", probe)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        assert (await client.get("/v1/models")).status_code in (401, 403)
        client.headers["Authorization"] = "Bearer " + "b" * 32
        manager.engine, manager.model, manager.phase = "test", "chat", "ready"
        manager.active_settings = {"context": 65536, "slots": 2}
        for phase, expected in [("ready", 8192), ("idle", 32768)]:
            manager.phase = phase
            rows = (await client.get("/v1/models")).json()["data"]
            assert rows[0]["context_length"] == rows[0]["max_model_len"] == expected
            assert rows[1]["context_length"] == 4096
            assert "max_model_len" not in rows[2]
    await manager.http.aclose()
