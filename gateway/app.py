"""Authenticated control API. Inference and control credentials are separate."""

import asyncio
import base64
import hmac
import ipaddress
import json
import logging
import math
import struct
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from . import __version__, decisions
from .admission import (
    INTERACTIVE,
    PRIORITIES,
    SIZE_CLASSES,
    Admission,
    AdmissionRefused,
    Capacity,
    resolve_settings,
)
from .aux_audio import decode_audio
from .auxiliary import Auxiliary
from .browser_auth import COOKIE, BrowserAuth, install_routes, origin_allowed, session_io
from .core import Manager, finish_cleanup, identity
from .footprint_recorder import FootprintTracker
from .footprints import FootprintStore, chat_fingerprint, seeds_from_config
from .lucebox_metrics import LuceboxMetrics
from .maintenance import Maintenance
from .memory_admission import effective_available_memory
from .metrics import Metrics, Tap
from .registry import Registry
from .settings import apply_reasoning, apply_system_prompt, summary
from .slot_fit import slot_choice, slot_profile
from .supervision import watchdog
from .telemetry import telemetry
from .updates import Updates

log = logging.getLogger("gateway.app")


def reject_constant(value):
    raise ValueError("Nonfinite JSON number")


def finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Nonfinite JSON number")
    return number


def validate_json_depth(body):
    stack = [(body, 0)]
    while stack:
        value, depth = stack.pop()
        if depth > 128:
            raise ValueError("JSON nesting exceeds 128 levels")
        children = (
            value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
        )
        stack.extend((child, depth + 1) for child in children)


class Force(BaseModel):
    model_config = ConfigDict(extra="forbid")
    force: bool = False


class RecoveryConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation: str


class ModelSelection(Force):
    model: str
    engine: str | None = None
    context: StrictInt | None = None
    slots: StrictInt | None = None
    reasoning: str | None = None
    system_prompt: StrictStr | None = Field(default=None, max_length=16384)


class EngineSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    engine: str
    force: bool = False


class UpdateAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str
    revision: str | None = None
    test_models: list[str] | None = None


class AuxiliarySelection(BaseModel):
    context: StrictInt | None = None
    model_config = ConfigDict(extra="forbid")
    model: str | None = None


class AuxiliarySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    restore: Literal["never", "after_clean_shutdown", "on_demand"] | None = None
    restore_holdoff_seconds: StrictInt | None = Field(default=None, ge=0, le=7 * 24 * 3600)


class FootprintForget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: StrictStr
    key: StrictStr
    context: StrictInt | None = Field(default=None, gt=0)


class FootprintCalibrate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    engine: StrictStr
    model: StrictStr
    slots: bool = False


class InferenceLifetime:
    """Track the outer ASGI task, including socket drain after generator yield."""

    def __init__(self, app, manager, admission=None):
        self.app = app
        self.manager = manager
        self.admission = admission

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or scope.get("method") != "POST"
            or not scope["path"].startswith("/v1/")
        ):
            return await self.app(scope, receive, send)
        request_id = uuid.uuid4().hex
        scope["igm_request_id"] = request_id
        scope["igm_response_task"] = asyncio.current_task()
        try:
            await self.app(scope, receive, send)
        finally:
            self.manager.active.pop(request_id, None)
            if self.admission is not None:
                self.admission.release_id(request_id)


def create_app(config, admin_key, inference_key, state_dir):
    if min(len(admin_key), len(inference_key)) < 32 or admin_key == inference_key:
        raise ValueError("Two different keys of at least 32 characters are required")
    manager = Manager(config, Path(state_dir))
    footprint_options = config.get("footprints", {})
    store = FootprintStore(manager.state_dir / "footprints.json", seeds=seeds_from_config(config))
    auxiliary = Auxiliary(manager, config.get("auxiliary", {}), store)
    manager.tracker = FootprintTracker(
        store,
        pids=lambda: [p[0] for p in tuple(manager.owned) if identity(p[0]) == p],
        aux_resident=auxiliary.resident_bytes,
        aux_epoch=auxiliary.memory_epoch,
        interval=footprint_options.get("interval_seconds", 5.0),
        settle_seconds=footprint_options.get("settle_seconds", 30.0),
    )
    manager.sample_available = lambda: effective_available_memory()
    updates = Updates(config, Path(state_dir))
    generation = Metrics()
    admission = Admission(manager.state_dir / "admission-state.json")
    manager.drain_queue = lambda: admission.reject_queued(
        409, "lifecycle", "Lifecycle operation in progress; retry when ready"
    )
    lucebox_metrics = LuceboxMetrics()
    maintenance = (
        Maintenance(config["maintenance"], manager.state_dir) if "maintenance" in config else None
    )

    def lease_guard():
        return maintenance.block_detail()

    def enforce_lease():
        blocked = maintenance.block_detail() if maintenance is not None else None
        if blocked:
            raise HTTPException(423, blocked[0], headers={"Retry-After": str(blocked[1])})

    def maintenance_view():
        if maintenance is None:
            return {"enabled": False}
        return {
            "enabled": True,
            "error": maintenance.error,
            "lease": maintenance.lease(),
            "revoked_ids": maintenance.revoked_ids(),
        }

    async def refresh_maintenance():
        if maintenance is None:
            return
        try:
            view = await status()
            await asyncio.to_thread(
                maintenance.write_status,
                {
                    "phase": view["phase"],
                    "loaded_model": view["loaded_model"],
                    "active_requests": view["active_requests"],
                    "native_busy": view["native_busy"],
                    "lifecycle_busy": manager.lifecycle_busy,
                },
            )
        except Exception:
            log.warning("maintenance status refresh failed", exc_info=True)

    async def maintenance_loop():
        while True:
            await refresh_maintenance()
            await asyncio.sleep(2)

    # A held lease must never stop the configured default model from starting.
    manager.lease_guard = lease_guard if maintenance and not config.get("default") else None

    @asynccontextmanager
    async def lifespan(app):
        async def initialise():
            default = config.get("default")
            if default:
                try:
                    await manager.select_engine(default["engine"])
                    await manager.load_model(default["model"])
                except Exception:
                    manager.last_error = (
                        "Default model failed to start; inspect native processes and engine log"
                    )
                    manager.phase = "error"
                finally:
                    if maintenance is not None:
                        manager.lease_guard = lease_guard

        startup = asyncio.create_task(initialise())
        auxiliary.start()
        supervisor = asyncio.create_task(watchdog())
        publisher = asyncio.create_task(maintenance_loop()) if maintenance else None
        try:
            yield
        finally:
            for task in (supervisor, publisher):
                if task is not None:
                    task.cancel()
            await asyncio.gather(
                supervisor, *([publisher] if publisher else []), return_exceptions=True
            )
            startup.cancel()
            try:
                await startup
            except asyncio.CancelledError:
                pass
            await admission.close()
            await updates.close()
            await auxiliary.close()
            await manager.close()

    app = FastAPI(
        title="Inference Gateway Manager",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
    )
    app.state.manager = manager
    app.state.admission = admission
    app.state.auxiliary = auxiliary
    app.state.maintenance = maintenance
    app.state.refresh_maintenance = refresh_maintenance
    browser_auth = BrowserAuth(state_dir, config.get("browser_auth", {}))
    app.state.browser_auth = browser_auth
    install_routes(app, browser_auth, config)
    registry = Registry(config, manager.state_dir)
    app.state.registry = registry
    app.state.updates = updates
    updates.attach(manager, registry)
    registry_lock = asyncio.Lock()
    updates.registry_lock = registry_lock
    recovery_lock = asyncio.Lock()
    recovery_pending = False

    @app.get("/api/recovery")
    async def recovery_capabilities():
        options = config.get("recovery", {})
        return {
            "restart_gateway": options.get("restart_gateway", False) is True,
            "reboot_host": options.get("reboot_host", False) is True,
            "pending": recovery_pending,
        }

    @app.post("/api/recovery/{action}", status_code=202)
    async def recovery_action(action: str, payload: RecoveryConfirmation):
        manager.check_update()
        nonlocal recovery_pending
        option = {"restart-gateway": "restart_gateway", "reboot-host": "reboot_host"}.get(action)
        if option is None:
            raise HTTPException(404, "Unknown recovery action")
        if config.get("recovery", {}).get(option) is not True:
            raise HTTPException(403, "Recovery action disabled by administrator")
        if payload.confirmation != action:
            raise HTTPException(400, "Exact action confirmation required; this interrupts work")
        if recovery_lock.locked() or recovery_pending:
            raise HTTPException(409, "Recovery already pending")
        async with recovery_lock:
            try:
                process = await asyncio.create_subprocess_exec(
                    "/usr/bin/sudo",
                    "-n",
                    "/usr/local/libexec/igm-recovery",
                    action,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    env={"PATH": "/usr/bin:/usr/sbin", "LANG": "C"},
                )
                try:
                    await asyncio.wait_for(process.wait(), 10)
                except BaseException:
                    if process.returncode is None:
                        process.kill()
                        await process.wait()
                    raise
                if process.returncode != 0:
                    raise HTTPException(
                        503, "Recovery scheduling refused; check helper and OS permissions"
                    )
            except (OSError, TimeoutError):
                raise HTTPException(503, "Recovery helper unavailable or timed out") from None
            recovery_pending = True
        return {"action": action, "status": "scheduled", "delay_seconds": 3}

    @app.middleware("http")
    async def security(request: Request, call_next):
        networks = config.get("allowed_networks")
        if networks:
            try:
                client = ipaddress.ip_address(request.client.host)
                permitted = any(client in ipaddress.ip_network(n) for n in networks)
            except (ValueError, AttributeError):
                permitted = False
            if not permitted:
                return JSONResponse({"detail": "Client network not allowed"}, status_code=403)
        try:
            authority = urlsplit("//" + request.headers.get("host", ""))
            host = authority.hostname
            _ = authority.port  # Validate malformed ports, including IPv6 authorities.
            if (
                not host
                or authority.username
                or authority.path
                or authority.query
                or authority.fragment
            ):
                raise ValueError("Invalid Host")
        except ValueError:
            return JSONResponse({"detail": "Host not allowed"}, status_code=403)
        allowed = {
            h.strip("[]").lower() for h in config.get("allowed_hosts", ["localhost", "127.0.0.1"])
        }
        if host not in allowed:
            return JSONResponse({"detail": "Host not allowed"}, status_code=403)
        origin = request.headers.get("origin")
        same_origin = f"{request.url.scheme}://{request.headers.get('host')}"
        if origin and origin != same_origin and origin not in config.get("allowed_origins", []):
            return JSONResponse({"detail": "Cross-origin access denied"}, status_code=403)
        public_auth = request.url.path in {
            "/api/auth/config",
            "/api/auth/login",
            "/api/auth/session",
        }
        if not public_auth and (
            request.url.path.startswith(("/api/", "/v1/")) or request.url.path == "/openapi.json"
        ):
            auth = request.headers.get("authorization", "")
            token = (auth[7:] if auth[:7].lower() == "bearer " else "").encode("utf-8")
            is_admin = hmac.compare_digest(token, admin_key.encode("utf-8"))
            is_inference = hmac.compare_digest(token, inference_key.encode("utf-8"))
            # Supplying an invalid Bearer header must never fall back to a browser cookie.
            if not auth and request.url.path.startswith("/api/"):
                try:
                    browser_auth.check_transport(browser_auth.scheme(request))
                    session = await session_io(
                        browser_auth.authenticate, request.cookies.get(COOKIE)
                    )
                    if session:
                        if request.method not in ("GET", "HEAD", "OPTIONS"):
                            browser_auth.check_csrf(
                                session,
                                request.headers.get("x-csrf-token"),
                                origin_allowed(request, config),
                            )
                        request.state.browser_session = session
                        is_admin = True
                except HTTPException as exc:
                    # A missing cookie remains a normal bearer-auth rejection.
                    if request.cookies.get(COOKIE):
                        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
            if not (is_admin or is_inference):
                return JSONResponse({"detail": "Bearer authentication required"}, status_code=401)
            if (
                request.url.path.startswith("/api/") or request.url.path == "/openapi.json"
            ) and not is_admin:
                return JSONResponse({"detail": "Control credential required"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; form-action 'self'"
        )
        return response

    app.add_middleware(InferenceLifetime, manager=manager, admission=admission)

    def operator(request):
        """Who acted: the signed-in browser session, or the control key."""
        session = getattr(request.state, "browser_session", None)
        if session is None:
            return "control-key"
        for name in ("id", "session_id"):
            value = session.get(name) if isinstance(session, dict) else getattr(session, name, None)
            if value:
                return "browser:" + str(value)[:12]
        return "browser"

    class Reason(BaseModel):
        model_config = ConfigDict(extra="forbid")
        reason: StrictStr = Field(min_length=1, max_length=500)

    class Paused(BaseModel):
        model_config = ConfigDict(extra="forbid")
        paused: bool

    class ReservationOverride(BaseModel):
        model_config = ConfigDict(extra="forbid")
        value: StrictInt | None = Field(default=None, ge=0, le=64)

    class AdmissionSettingsBody(BaseModel):
        model_config = ConfigDict(extra="forbid")
        settings: dict | None = None

    @app.get("/api/admission")
    async def admission_state():
        view = admission_view(await manager.native_slots())
        if view is None:
            raise HTTPException(409, "No chat model is loaded")
        return view

    @app.get("/api/admission/events")
    async def admission_events(after: int | None = None, limit: int = 200):
        return admission.events_after(after, limit)

    @app.post("/api/admission/pause")
    async def admission_pause(payload: Paused, request: Request):
        admission.set_paused(payload.paused, operator(request))
        return admission_view(await manager.native_slots())

    @app.post("/api/admission/reservation")
    async def admission_reservation(payload: ReservationOverride, request: Request):
        admission.set_override(payload.value, operator(request))
        return admission_view(await manager.native_slots())

    @app.post("/api/admission/requests/{request_id}/abort")
    async def admission_abort(request_id: str, payload: Reason, request: Request):
        event = admission.abort(request_id, payload.reason, operator(request))
        if event is None:
            raise HTTPException(404, "No such running request")
        return {"event": event}

    @app.post("/api/admission/queue/{request_id}/drop")
    async def admission_drop(request_id: str, payload: Reason, request: Request):
        event = admission.drop(request_id, payload.reason, operator(request))
        if event is None:
            raise HTTPException(404, "No such queued request")
        return {"event": event}

    @app.post("/api/admission/settings")
    async def admission_settings(payload: AdmissionSettingsBody, request: Request):
        view = admission_view(await manager.native_slots())
        if view is None:
            raise HTTPException(409, "No chat model is loaded")
        try:
            admission.set_settings(admission.model_key, payload.settings, operator(request))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return admission_view(await manager.native_slots())

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    def admission_layers(spec):
        return (
            config.get("admission"),
            config["engines"][manager.engine].get("admission"),
            spec.get("admission"),
        )

    def admission_capacity(slots, native):
        if native is None and manager.spec().get("probe", "slots") == "slots":
            # A failed occupancy probe must never free a slot for a queued request.
            return Capacity(slots["total"], slots["total"])
        return Capacity(slots["total"], native[0] if native else None)

    def configure_admission(native_slots):
        """Bring the broker's view of the loaded model up to date for status and settings."""
        slots = manager.chat_slots(native_slots, len(admission.running))
        if slots is None:
            return None
        spec = manager.spec()
        admission.configure(
            f"{manager.engine}/{manager.model}",
            admission_layers(spec),
            admission_capacity(slots, native_slots),
            read_capacity,
        )
        return slots

    def chat_slots_view(native_slots):
        slots = manager.chat_slots(native_slots, len(admission.running))
        if slots is not None and manager.model:
            configure_admission(native_slots)
            slots = {
                **slots,
                "reserved_interactive": admission.reserved_now(),
                "queued": len(admission.queue),
            }
        return slots

    def admission_view(native_slots):
        if configure_admission(native_slots) is None:
            return None
        view = admission.view(lambda grant: grant.tap.live() if grant.tap else None)
        view["model"] = admission.model_key
        view["config_settings"] = resolve_settings(*admission_layers(manager.spec()))
        return view

    @app.get("/api/status")
    async def status():
        manager.refresh_liveness()
        native_slots = await manager.native_slots()
        native = (
            native_slots[0] > 0
            if native_slots is not None
            else (False if not manager.model or manager.phase == "unloaded" else None)
        )
        request_taps = [
            (key, value["tap"]) for key, value in manager.active.items() if "tap" in value
        ]
        tap = request_taps[0][1] if request_taps else None
        metrics = generation.view(tap)
        if manager.phase == "ready" and len(manager.active) == len(request_taps) == 1:
            spec = manager.spec()
            if spec.get("generation_metrics") == "lucebox":
                request_id, tap = request_taps[0]
                selection = manager.selection_id
                models = [manager.model]
                if spec.get("upstream_model"):
                    models.append(spec["upstream_model"])
                live = await lucebox_metrics.live(manager.http, spec["base_url"], tap, models)
                # A force-stop or completed response may race the read-only poll.
                if (
                    selection == manager.selection_id
                    and len(manager.active) == 1
                    and manager.active.get(request_id, {}).get("tap") is tap
                ):
                    metrics = generation.view(tap)
                    if live is not None:
                        metrics["live"] = live
                else:
                    metrics = generation.view(None)
        return {
            "update_maintenance": manager.update_blocked,
            "selected_engine": manager.engine,
            "active_settings": manager.active_settings,
            "selection_id": manager.selection_id,
            "loaded_model": manager.model if manager.phase == "ready" else None,
            "phase": manager.phase,
            "native_busy": native,
            "chat_slots": chat_slots_view(native_slots),
            "busy": True
            if manager.active or any(item.busy for item in auxiliary.services.values())
            else (
                False if manager.model and manager.spec().get("probe") == "gateway_only" else native
            ),
            "occupancy_source": "gateway_only"
            if manager.model and manager.spec().get("probe") == "gateway_only"
            else "native_slots_and_gateway",
            "requests": [
                {
                    "id": key,
                    "client": value["client"],
                    "elapsed_seconds": round(time.time() - value["started"], 1),
                    "priority": value["grant"].priority if "grant" in value else None,
                    "borrowed": value["grant"].borrowed if "grant" in value else None,
                }
                for key, value in manager.active.items()
            ],
            "active_requests": len(manager.active)
            + sum(item.busy for item in auxiliary.services.values()),
            "error": manager.last_error,
            "native_processes": [
                {"pid": p, "start_time": s} for p, s in manager.native_processes()
            ],
            "maintenance": maintenance_view(),
            "admission": admission_view(native_slots),
            "generation": metrics,
        }

    @app.get("/api/maintenance")
    async def maintenance_state():
        return maintenance_view()

    @app.delete("/api/maintenance")
    async def break_maintenance():
        if maintenance is None:
            raise HTTPException(404, "Maintenance leases are not enabled")
        broken = await asyncio.to_thread(maintenance.break_lease)
        if broken is None:
            raise HTTPException(404, "No maintenance lease is held")
        await refresh_maintenance()
        return {**maintenance_view(), "lease": broken}

    @app.post("/api/engine")
    async def engine(payload: EngineSelection):
        enforce_lease()
        if manager.lifecycle_busy and not (payload.force and manager.phase == "loading"):
            raise HTTPException(409, "Lifecycle operation already running")
        try:
            await manager.select_engine(payload.engine, payload.force)
        finally:
            await refresh_maintenance()
        return await status()

    @app.get("/api/engines")
    async def engines():
        return {
            "unavailable_registrations": registry.unavailable_summary(),
            "engines": [
                {
                    "id": name,
                    "label": e.get("label", name),
                    "profiles": [
                        {
                            "id": key,
                            "label": profile.get("label", key),
                            "format": profile["format"],
                            "artifacts": list(profile.get("artifacts", {})),
                        }
                        for key, profile in e.get("profiles", {}).items()
                    ],
                    "models": [summary(key, spec) for key, spec in e["models"].items()],
                }
                for name, e in config["engines"].items()
            ],
        }

    @app.get("/api/model-files")
    async def model_files(root: str | None = None, path: str = ""):
        return await asyncio.to_thread(registry.files, root, path)

    @app.post("/api/models/inspect")
    async def inspect_model(payload: dict):
        candidate, spec, metadata = await asyncio.to_thread(registry.inspect, payload)
        return {
            "candidate": candidate,
            "summary": {
                "engine": candidate["engine"],
                **summary(candidate["model"], spec),
                **metadata,
            },
            "warnings": [
                "Metadata inspection does not verify runtime/model compatibility; no model was loaded"
            ],
        }

    @app.post("/api/models", status_code=201)
    async def register_model(payload: dict):
        manager.check_update()
        async with registry_lock:
            manager.check_update()
            worker = asyncio.create_task(asyncio.to_thread(registry.persist, payload))
            try:
                candidate, spec = await asyncio.shield(worker)
            except asyncio.CancelledError:
                # A thread cannot be cancelled mid-fsync. Keep serialization until
                # it finishes, and make every successful durable write visible.
                try:
                    candidate, spec = await finish_cleanup(worker)
                except Exception:
                    raise asyncio.CancelledError() from None
                registry._install(candidate, spec)
                raise
            registry._install(candidate, spec)
            return {"engine": candidate["engine"], **summary(candidate["model"], spec)}

    @app.delete("/api/models/{engine}/{model}")
    async def remove_model(engine: str, model: str):
        if manager.lifecycle_busy:
            raise HTTPException(409, "Lifecycle operation already running")
        manager.check_update()
        async with registry_lock, manager.lock:
            manager.check_update()
            if manager.engine == engine and manager.model == model:
                raise HTTPException(409, "Unload the model before removing its registration")
            worker = asyncio.create_task(asyncio.to_thread(registry.persist_remove, engine, model))
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                try:
                    await finish_cleanup(worker)
                except Exception:
                    raise asyncio.CancelledError() from None
                registry.uninstall(engine, model)
                raise
            registry.uninstall(engine, model)
            return {"engine": engine, "id": model, "removed": True}

    @app.get("/api/updates")
    async def update_state():
        return updates.view()

    @app.post("/api/updates/{engine}/check")
    async def update_check(engine: str):
        try:
            return await updates.check(engine)
        except (
            httpx.HTTPError,
            OSError,
            ValueError,
            RuntimeError,
            TimeoutError,
            KeyError,
            TypeError,
        ):
            raise HTTPException(
                503, "Cannot check upstream versions; no installed files changed"
            ) from None

    @app.post("/api/updates/{engine}", status_code=202)
    async def update_action(engine: str, payload: UpdateAction):
        if recovery_pending:
            raise HTTPException(409, "A host recovery action is already scheduled")
        if payload.action not in {"stage", "apply", "rollback"}:
            raise HTTPException(422, "Unknown update action")
        async with registry_lock:
            return updates.start(payload.action, engine, payload.revision, payload.test_models)

    @app.get("/api/updates/report")
    async def update_report():
        return updates.report()

    @app.get("/api/telemetry")
    async def metrics():
        return telemetry()

    @app.get("/api/model/slots")
    async def model_slots(engine: str, model: str, context: int | None = None):
        """Preview the same slot choices as a load without changing the active model."""
        _, _, settings = manager.prepare_model(model, engine=engine, context=context)
        cfg = config["engines"][engine]["models"][model]
        default = cfg.get("chat_slots", 1)
        limits = cfg.get("slot_limits", {})
        adjustable = limits.get("adjustable", False)
        records, fit = slot_profile(manager, engine, model) if adjustable else ({}, {})
        options = []
        for count in range(limits.get("min", default), limits.get("max", default) + 1):
            choice = slot_choice(records, fit, default, count, settings["context"])
            options.append({"slots": count, "selectable": choice["reason"] is None, **choice})
        return {
            "engine": engine,
            "model": model,
            "context": settings["context"],
            "default_slots": default,
            "selected_slots": settings["slots"],
            "adjustable": adjustable,
            "options": options,
        }

    @app.post("/api/model")
    async def model(payload: ModelSelection):
        enforce_lease()
        if manager.lifecycle_busy and not (payload.force and manager.phase == "loading"):
            raise HTTPException(409, "Lifecycle operation already running")
        try:
            await manager.load_model(
                payload.model,
                payload.force,
                engine=payload.engine,
                context=payload.context,
                reasoning=payload.reasoning,
                system_prompt=payload.system_prompt,
                slots=payload.slots,
            )
        except (OSError, RuntimeError, TimeoutError):
            raise HTTPException(503, "Backend startup failed; inspect local engine log") from None
        finally:
            await refresh_maintenance()
        return await status()

    @app.post("/api/unload")
    async def unload(payload: Force):
        if manager.lifecycle_busy and not (payload.force and manager.phase == "loading"):
            raise HTTPException(409, "Lifecycle operation already running")
        try:
            await manager.unload(payload.force)
        finally:
            await refresh_maintenance()
        return await status()

    @app.get("/api/services")
    async def auxiliary_services():
        return auxiliary.view()

    @app.get("/api/services/settings")
    async def auxiliary_settings():
        return auxiliary.settings_view()

    @app.post("/api/services/settings")
    async def auxiliary_settings_update(payload: AuxiliarySettings):
        return await auxiliary.set_settings(payload.restore, payload.restore_holdoff_seconds)

    @app.post("/api/services/{name}/{operation}")
    async def auxiliary_control(name: str, operation: str, payload: AuxiliarySelection):
        if payload.context is not None and (name != "decisions" or operation != "load"):
            raise HTTPException(422, "Context is supported only for decision loads")
        if operation in ("enable", "load"):
            manager.check_update()
            enforce_lease()
        if operation == "enable":
            return await auxiliary.enable(name, True)
        if operation == "disable":
            return await auxiliary.enable(name, False)
        if operation == "load":
            if not payload.model:
                raise HTTPException(400, "Choose a model")
            return await auxiliary.load(name, payload.model, context=payload.context)
        if operation == "unload":
            return await auxiliary.unload(name)
        raise HTTPException(404, "Unknown service operation")

    def footprint_view():
        live = auxiliary.live_services()
        loaded_entries = [auxiliary.aux_entry(s) for s in live]
        fingerprints, compatibility = {}, []
        for engine_id, engine_cfg in config["engines"].items():
            for model_id, model_cfg in engine_cfg.get("models", {}).items():
                if not model_cfg.get("enabled", True):
                    continue
                limits = model_cfg.get("context_limits", {})
                default_slots = model_cfg.get("chat_slots", 1)
                try:
                    _engine, spec, settings = manager.prepare_model(
                        model_id,
                        engine_id,
                        limits.get("max") or model_cfg.get("context"),
                        slots=default_slots,
                    )
                except (HTTPException, ValueError, KeyError, TypeError):
                    continue
                key = f"{engine_id}/{model_id}"
                fingerprint = chat_fingerprint(engine_id, model_id, spec)
                fingerprints[("chat", key)] = fingerprint
                record = store.lookup("chat", key, fingerprint, settings.get("context"))
                decision = (
                    auxiliary.fit_decision([("chat", key, record)], loaded_entries)
                    if live
                    else None
                )
                entry = {
                    "engine": engine_id,
                    "model": model_id,
                    "context": settings.get("context"),
                    "slots": default_slots,
                    "calibrated": record is not None,
                    "source": record.source if record else None,
                    "needs_bytes": record.needs_bytes if record else None,
                    "fits_with_loaded_services": decision.fits if decision else None,
                }
                slot_limits = model_cfg.get("slot_limits", {})
                if slot_limits.get("adjustable"):
                    entry["by_slots"], entry["fit"] = slot_profile(manager, engine_id, model_id)
                    entry["can_calibrate_slots"] = bool(
                        limits.get("adjustable") and limits["min"] < limits["max"]
                    )
                    template = json.dumps(spec.get("_config_template", {}))
                    entry["services_need_exact_context"] = any(
                        token in template for token in ("{context}", "{slots_x_context}")
                    )
                    entry["service_seeds"] = [
                        {"context": seed.context, "needs_bytes": seed.needs_bytes}
                        for seed in sorted(store.seeds, key=lambda seed: seed.context or 0)
                        if seed.kind == "chat" and seed.key == key
                    ]
                compatibility.append(entry)
        for name, service in auxiliary.services.items():
            for model_id in service.models:
                fingerprints[(name, model_id)] = auxiliary.aux_fp(name, model_id)
                if name == "decisions":
                    for size in decisions.profiles(service.models[model_id]):
                        fingerprints[(name, model_id, size)] = auxiliary.aux_fp(
                            name, model_id, context=size
                        )
        try:
            available = effective_available_memory()
        except (OSError, ValueError):
            available = None
        return {
            "records": store.listing(fingerprints),
            "loaded": manager.tracker.snapshot() if manager.tracker else None,
            "compatibility": compatibility,
            "loaded_services": len(live),
            "loaded_services_bytes": (
                sum(record.needs_bytes for _, _, record in loaded_entries)
                if all(record is not None for _, _, record in loaded_entries)
                else None
            ),
            "memory": {
                "total_bytes": auxiliary.total_memory(),
                "available_bytes": available,
                "reserve_bytes": auxiliary.reserve_bytes,
                "baseline_bytes": auxiliary.baseline_bytes,
            },
            "error": store.error,
        }

    @app.get("/api/footprints")
    async def footprints():
        return footprint_view()

    @app.post("/api/footprints/record")
    async def footprint_record():
        record = manager.tracker.record_now("recorded by operator") if manager.tracker else None
        if record is None:
            raise HTTPException(409, "No loaded chat model with memory samples to record")
        return record.public()

    @app.post("/api/footprints/forget")
    async def footprint_forget(payload: FootprintForget):
        return {"removed": store.forget(payload.kind, payload.key, payload.context)}

    @app.post("/api/footprints/calibrate")
    async def footprint_calibrate(payload: FootprintCalibrate):
        """Reload a chat model at its maximum context and record what it holds.

        A guard watches available memory during the load and the settle period and unloads
        the engine if it falls below ``footprints.abort_below_available_bytes``.
        """
        enforce_lease()
        manager.check_update()
        if manager.lifecycle_busy:
            raise HTTPException(409, "Lifecycle operation already running")
        if manager.active:
            raise HTTPException(409, "Engine is processing requests")
        model_cfg = config["engines"].get(payload.engine, {}).get("models", {}).get(payload.model)
        if model_cfg is None or not model_cfg.get("enabled", True):
            raise HTTPException(404, "Unknown or disabled model for engine")
        limits = model_cfg.get("context_limits", {})
        context = limits.get("max") or model_cfg.get("context")
        contexts = [context]
        if payload.slots:
            if not model_cfg.get("slot_limits", {}).get("adjustable"):
                raise HTTPException(409, "This model has fixed slots")
            if not limits.get("adjustable") or limits["min"] == context:
                raise HTTPException(409, "Calibrating slots requires two supported contexts")
            presets = [value for value in limits["presets"] if value < context]
            contexts.append(
                min(presets or [limits["min"]], key=lambda c: (abs(4 * c - context), c))
            )

        records = []
        try:
            for index, target in enumerate(contexts):
                record = await manager.load_model(
                    payload.model,
                    engine=payload.engine,
                    context=target,
                    slots=model_cfg.get("chat_slots", 1),
                    calibration=(
                        "calibrated at reduced context"
                        if index
                        else "calibrated at maximum context"
                    ),
                    reload_for_calibration=payload.slots,
                )
                if record is None:
                    raise HTTPException(409, "No memory samples were taken; nothing recorded")
                records.append(
                    {**record.public(), "needs_bytes": record.needs_bytes}
                    if payload.slots
                    else record.public()
                )
        except (OSError, RuntimeError, TimeoutError):
            raise HTTPException(503, "Backend startup failed; inspect local engine log") from None
        finally:
            await refresh_maintenance()
        if payload.slots:
            _, fit = slot_profile(manager, payload.engine, payload.model)
            return {"context": contexts[-1], "records": records, "fit": fit}
        return {"context": context, "record": records[0]}

    def chat_row(name, key, spec):
        loaded = manager.phase == "ready" and manager.engine == name and manager.model == key
        row = {
            "id": key,
            "object": "model",
            "owned_by": name,
            "status": "loaded" if loaded else "unloaded",
        }
        context = (manager.active_settings or {}).get("context") if loaded else spec.get("context")
        if type(context) is int and context > 0:
            row.update(context_length=context, max_model_len=context)
        return row

    @app.get("/v1/models")
    async def models():
        manager.refresh_liveness()
        if manager.phase == "ready":
            await manager.native_busy()
        return {
            "object": "list",
            "data": [
                chat_row(name, key, spec)
                for name, e in config["engines"].items()
                for key, spec in e["models"].items()
                if spec.get("enabled", True)
            ]
            + [
                {
                    "id": model_id,
                    "object": "model",
                    "owned_by": "gateway",
                    "capability": name,
                    "status": "loaded"
                    if item["model"] == model_id and item["loaded"]
                    else "unloaded",
                }
                for name, item in auxiliary.view().items()
                if name != "decisions"
                for model_id in item["models"]
            ],
        }

    static = Path(__file__).with_name("static")
    app.mount("/assets", StaticFiles(directory=static), name="assets")

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(static / "index.html")

    @app.get("/v1/systemone/models")
    async def decision_models():
        service = auxiliary.get("decisions")
        active = (
            service.model
            if service.enabled
            and not service.draining
            and service.process
            and service.process.returncode is None
            else None
        )
        return {
            "active_model": active,
            "data": [
                {
                    "id": key,
                    "capabilities": decisions.capabilities(
                        service.spec(key) if active == key else spec
                    ),
                    "contexts": sorted(decisions.profiles(spec)),
                    "default_context": spec["context"],
                }
                for key, spec in service.models.items()
            ],
        }

    @app.post("/v1/systemone")
    async def systemone(request: Request):
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > 1024 * 1024:
                raise HTTPException(413, "Decision request exceeds 1 MiB")
            data.extend(chunk)
        try:
            body = json.loads(data, parse_constant=reject_constant, parse_float=finite_float)
            validate_json_depth(body)
        except (ValueError, RecursionError):
            raise HTTPException(400, "Invalid decision JSON") from None
        return await auxiliary.infer("decisions", None, body)

    @app.post("/v1/embeddings")
    async def embeddings(request: Request):
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > 2 * 1024 * 1024:
                raise HTTPException(413, "Embedding request exceeds 2 MiB")
            data.extend(chunk)
        try:
            body = json.loads(data, parse_constant=reject_constant)
            if not isinstance(body, dict) or set(body) - {
                "model",
                "input",
                "encoding_format",
                "user",
            }:
                raise ValueError()
            model_id, inputs = body.get("model"), body.get("input")
            encoding = body.get("encoding_format", "float")
            if not isinstance(model_id, str) or encoding not in ("float", "base64"):
                raise ValueError()
            if isinstance(inputs, str):
                inputs = [inputs]
            if not isinstance(inputs, list) or not inputs or len(inputs) > 64:
                raise ValueError()
            if any(not isinstance(x, str) or not x or len(x) > 32768 for x in inputs):
                raise ValueError()
        except (ValueError, TypeError, RecursionError):
            raise HTTPException(400, "Invalid embedding request") from None
        result = await auxiliary.infer("embeddings", model_id, {"input": inputs})
        tokens = result["tokens"]

        def encode_vector(vector):
            if encoding == "base64":
                return base64.b64encode(struct.pack(f"<{len(vector)}f", *vector)).decode("ascii")
            return vector

        return {
            "object": "list",
            "model": model_id,
            "data": [
                {"object": "embedding", "index": i, "embedding": encode_vector(vector)}
                for i, vector in enumerate(result["vectors"])
            ],
            "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
        }

    @app.post("/v1/audio/transcriptions")
    async def transcriptions(request: Request):
        from .memory_admission import MemoryAdmissionError

        service = auxiliary.get("transcription")
        if not service.enabled or service.process is None or service.draining:
            raise auxiliary.unavailable(service)
        if service.busy:
            raise HTTPException(429, "Service is busy", headers={"Retry-After": "1"})
        # Upload buffering and audio decoding are admitted separately from the worker's own
        # request budget (reserved inside ``infer``): the decode reservation is released
        # before the worker reserves, so the two are never counted together.
        try:
            _admitted, decode_token = await auxiliary.memory.acquire(
                2 * 1024**3 + 96 * 1024**2 + auxiliary.chat_growth()
            )
        except MemoryAdmissionError as exc:
            raise HTTPException(
                503, str(exc), headers={"X-IGM-Code": "insufficient_memory", "Retry-After": "30"}
            ) from None
        try:
            data = bytearray()
            async for chunk in request.stream():
                if len(data) + len(chunk) > 32 * 1024 * 1024:
                    raise HTTPException(413, "Audio upload exceeds 32 MiB")
                data.extend(chunk)
            request._body = bytes(data)
            del data
            async with request.form(max_files=1, max_fields=16, max_part_size=1024 * 1024) as form:
                if set(form.keys()) - {
                    "file",
                    "model",
                    "language",
                    "response_format",
                    "timestamp_granularities[]",
                }:
                    raise HTTPException(400, "Unsupported transcription parameter")
                upload = form.get("file")
                model_id = form.get("model")
                response_format = form.get("response_format", "json")
                language = form.get("language")
                granularities = form.getlist("timestamp_granularities[]")
                if not hasattr(upload, "read") or not isinstance(model_id, str):
                    raise HTTPException(400, "File and model are required")
                if response_format not in ("json", "verbose_json"):
                    raise HTTPException(400, "Unsupported response format")
                if language is not None and (not isinstance(language, str) or len(language) > 16):
                    raise HTTPException(400, "Invalid language")
                if any(x not in ("word", "segment") for x in granularities):
                    raise HTTPException(400, "Unsupported timestamp granularity")
                with tempfile.TemporaryDirectory(prefix="audio-", dir=manager.state_dir) as work:
                    source, decoded = Path(work) / "source", Path(work) / "audio.wav"
                    with source.open("wb") as out:
                        while piece := await upload.read(65536):
                            out.write(piece)
                    try:
                        await asyncio.wait_for(decode_audio(source, decoded), timeout=600)
                    except (OSError, asyncio.TimeoutError):
                        raise HTTPException(503, "Audio decoder unavailable or timed out") from None
                    auxiliary.memory.release(decode_token)
                    result = await auxiliary.infer(
                        "transcription", model_id, {"path": str(decoded), "language": language}
                    )
            if response_format == "json":
                return {"text": result["text"]}
            return {"task": "transcribe", **result}
        finally:
            auxiliary.memory.release(decode_token)  # idempotent

    @app.post("/v1/{endpoint}")
    async def infer(endpoint: str, request: Request):
        if endpoint not in ("completions", "responses", "messages"):
            raise HTTPException(404, "Unsupported inference endpoint")
        return await proxy("/v1/" + endpoint, request)

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        return await proxy("/v1/chat/completions", request)

    def admission_inputs(request, body):
        """Priority class, size-class hint and requested output length for admission (D4, D6)."""
        raw = request.headers.get("x-igm-priority")
        priority = INTERACTIVE if raw is None else raw.strip().lower()
        if priority not in PRIORITIES:
            raise HTTPException(
                400,
                "X-IGM-Priority must be interactive or batch",
                headers={"X-IGM-Code": "bad_priority"},
            )
        size = (request.headers.get("x-igm-size-class") or "").strip().upper()
        size = size if size in SIZE_CLASSES else None
        tokens = body.get("max_tokens")
        if type(tokens) is not int or tokens <= 0:
            tokens = body.get("max_completion_tokens")
        return priority, size, tokens if type(tokens) is int and tokens > 0 else None

    def check_inference_ready(request, body):
        """Selection, model and process checks; call under the lifecycle lock without awaiting."""
        manager.check_update()
        selection = request.headers.get("x-igm-selection-id")
        if selection is not None and selection != manager.selection_id:
            raise HTTPException(409, "Selection changed; refresh status before inference")
        if manager.phase != "ready" or body.get("model") != manager.model:
            raise HTTPException(409, "Requested model is not loaded; select engine and model first")
        if manager.process is None or manager.process.poll() is not None:
            manager.phase = "error"
            raise HTTPException(503, "Backend exited; reload using control API")
        return manager.spec()

    async def read_capacity():
        manager.refresh_liveness()
        if manager.phase == "error":
            admission.reject_queued(
                503, "backend_exited", "Backend exited; reload using control API"
            )
            return Capacity(0, 0)
        native = await manager.native_slots()
        slots = manager.chat_slots(native)
        if slots is None:
            raise RuntimeError("no loaded chat model")
        return admission_capacity(slots, native)

    def aborted_event(reason):
        payload = {
            "error": {
                "message": f"Aborted by the operator: {reason}",
                "type": "aborted_by_operator",
                "code": "aborted_by_operator",
            }
        }
        return b"data: " + json.dumps(payload).encode() + b"\n\n"

    async def proxy(path, request):
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > 8 * 1024 * 1024:
                raise HTTPException(413, "Body exceeds 8 MiB")
        try:
            body = json.loads(data, parse_constant=reject_constant, parse_float=finite_float)
            if not isinstance(body, dict):
                raise ValueError()
            validate_json_depth(body)
        except (ValueError, TypeError, RecursionError):
            raise HTTPException(400, "JSON object required") from None
        request_id = request.scope["igm_request_id"]
        if manager.lifecycle_busy:
            raise HTTPException(409, "Lifecycle operation in progress; retry when ready")
        del data  # Retain only parsed JSON while waiting for capacity.
        priority, size_class, body_tokens = admission_inputs(request, body)
        client_name = request.headers.get("x-client-name", "unnamed")[:80]
        # Poll the engine before the lifecycle lock: the critical sections below never await,
        # so no other request can see this one as a lifecycle operation.
        native = await manager.native_slots()
        async with manager.lock:
            spec = check_inference_ready(request, body)
            slots = manager.chat_slots(native, len(admission.running))
            if slots is None:
                raise HTTPException(503, "Backend not ready; retry when ready")
            if spec.get("probe", "slots") == "slots" and native is None:
                raise HTTPException(503, "Native occupancy unknown; inference refused")
            admission.configure(
                f"{manager.engine}/{manager.model}",
                admission_layers(spec),
                admission_capacity(slots, native),
                read_capacity,
            )
            selection_id = manager.selection_id
        try:
            grant = await admission.acquire(
                request_id, priority, client_name, body_tokens, size_class, receive=request.receive
            )
        except AdmissionRefused as refusal:
            raise HTTPException(refusal.status, refusal.detail, headers=refusal.headers()) from None
        tap = Tap()
        upstream = None
        try:
            if manager.lifecycle_busy:
                raise HTTPException(409, "Lifecycle operation in progress; retry when ready")
            async with manager.lock:
                spec = check_inference_ready(request, body)
                if manager.selection_id != selection_id:
                    raise HTTPException(409, "Selection changed; refresh status before inference")
                apply_reasoning(
                    body, path, spec, (manager.active_settings or {}).get("reasoning", "auto")
                )
                apply_system_prompt(
                    body, path, (manager.active_settings or {}).get("system_prompt", "")
                )
                body["model"] = spec.get("upstream_model", manager.model)
                manager.active[request_id] = {
                    "started": time.time(),
                    "client": client_name,
                    "task": request.scope["igm_response_task"],
                    "grant": grant,
                    "tap": tap,
                }
            grant.tap = tap
            req = manager.http.build_request(
                "POST", spec["base_url"] + path, json=body, headers={"Accept-Encoding": "identity"}
            )
            sending = asyncio.ensure_future(manager.http.send(req, stream=True))
            aborting = asyncio.ensure_future(grant.abort_event.wait())
            try:
                await asyncio.wait({sending, aborting}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                aborting.cancel()
                if not sending.done():
                    sending.cancel()
                    await asyncio.gather(sending, return_exceptions=True)
            if grant.aborted:
                if sending.done() and not sending.cancelled() and sending.exception() is None:
                    await sending.result().aclose()
                raise HTTPException(
                    499,
                    f"Aborted by the operator: {grant.abort_reason}",
                    headers={"X-IGM-Code": "aborted_by_operator"},
                )
            upstream = sending.result()
        except (ValueError, RecursionError):
            manager.active.pop(request_id, None)
            admission.release(grant)
            raise HTTPException(400, "Invalid JSON payload") from None
        except httpx.HTTPError:
            manager.active.pop(request_id, None)
            admission.release(grant)
            raise HTTPException(502, "Backend request failed") from None
        except BaseException:
            manager.active.pop(request_id, None)
            admission.release(grant)
            raise
        tap.configure(upstream.headers.get("content-type"))
        model_name = manager.model

        async def stream():
            outcome = "cancelled"
            chunks = upstream.aiter_raw().__aiter__()
            aborting = asyncio.ensure_future(grant.abort_event.wait())
            try:
                while True:
                    pending = asyncio.ensure_future(chunks.__anext__())
                    await asyncio.wait({pending, aborting}, return_when=asyncio.FIRST_COMPLETED)
                    if not pending.done():
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
                        outcome = "aborted"
                        yield aborted_event(grant.abort_reason)
                        return
                    try:
                        chunk = pending.result()
                    except StopAsyncIteration:
                        outcome = "complete"
                        return
                    tap.feed(chunk)
                    yield chunk
            except Exception:
                outcome = "error"
                raise
            finally:
                aborting.cancel()
                await upstream.aclose()
                tokens = None
                try:
                    summary = tap.summary(
                        upstream.status_code, outcome, model=model_name, client=client_name
                    )
                    generation.record(summary)
                    tokens = ((summary or {}).get("generation") or {}).get("tokens")
                except Exception:
                    pass
                admission.release(grant, tokens)

        headers = {"X-Request-ID": request_id, "X-Accel-Buffering": "no"}
        headers["X-IGM-Priority"] = grant.priority
        if grant.waited_ms:
            headers["X-IGM-Queue-Wait-Ms"] = str(grant.waited_ms)
        return StreamingResponse(
            stream(),
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type", "application/json"),
            headers=headers,
        )

    return app
