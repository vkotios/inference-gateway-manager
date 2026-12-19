"""Single-engine lifecycle with kernel PID identity guards (Linux only)."""

import asyncio
import copy
import json
import logging
import os
import secrets
import signal
import subprocess
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path

import httpx
import psutil
from fastapi import HTTPException

from .footprints import CHAT, chat_fingerprint
from .settings import select
from .slot_fit import slot_choice, slot_profile

log = logging.getLogger(__name__)


class MemoryAbort(HTTPException):
    pass


def identity(pid):
    try:
        tail = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return None if tail[0] == "Z" else (pid, int(tail[19]))
    except (OSError, ValueError, IndexError):
        return None


def signal_identity(item, sig):
    try:
        fd = os.pidfd_open(item[0])
    except ProcessLookupError:
        return
    try:
        # Identity is checked AFTER opening the handle. A later PID reuse cannot
        # redirect the signal: the kernel handle refers to the original task.
        if identity(item[0]) == tuple(item):
            try:
                signal.pidfd_send_signal(fd, sig)
            except ProcessLookupError:
                pass
    finally:
        os.close(fd)


async def finish_cleanup(task):
    """Do not release lifecycle ownership while shielded teardown is running."""
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return task.result()


class Manager:
    def __init__(self, config, state_dir):
        # /proc identities and pidfds must use the same numeric PID namespace.
        # Check before creating state, clients, or starting any backend process.
        try:
            proc_pid = int(Path("/proc/self/stat").read_text().split()[0])
        except (OSError, ValueError, IndexError) as exc:
            raise RuntimeError("Cannot verify /proc PID namespace; startup refused") from exc
        if proc_pid != os.getpid():
            raise RuntimeError("/proc PID namespace differs from manager; startup refused")
        self.config = config
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.engine = None
        self.launch_config_path = None
        self.active_spec = None
        self.selected_settings = None
        self.active_settings = None
        self.selection_id = secrets.token_hex(24)
        self.model = None
        self.phase = "unloaded"
        self.process = None
        self.lock = asyncio.Lock()
        self.active = {}
        self.last_error = None
        self.owned = set()
        self.loading_task = None
        self.load_interrupted = False
        self.launch_id = None
        # Set by the API layer when a maintenance lease directory is configured.
        self.lease_guard = None
        # Set by the API layer: queued chat requests are refused when the loaded model goes away.
        self.drain_queue = None
        self.auxiliary = None
        self.tracker = None  # footprint recorder, set by the API layer
        self.sample_available = None
        self.memory_watch_task = None
        self.update_blocked = False
        self.update_authorized = ContextVar("igm_update_authorized", default=False)
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(1800, connect=5), trust_env=False)

    @property
    def lifecycle_busy(self):
        return self.lock.locked() or (
            self.loading_task is not None and not self.loading_task.done()
        )

    def check_update(self):
        if self.update_blocked and not self.update_authorized.get():
            raise HTTPException(
                423, "Engine update maintenance or recovery verification in progress"
            )

    def check_lease(self):
        """Refuse a stop/start while a maintenance lease is held (inside the lifecycle lock)."""
        blocked = self.lease_guard() if self.lease_guard is not None else None
        if blocked:
            raise HTTPException(423, blocked[0], headers={"Retry-After": str(blocked[1])})

    def native_processes(self):
        found = []
        for p in psutil.process_iter(["pid", "exe", "cmdline"]):
            try:
                exe = Path(p.info["exe"] or "").name
                argv = "\0".join(p.info["cmdline"] or [])
                for matcher in self.config.get("native_matchers", []):
                    if (not matcher.get("exe") or exe == matcher["exe"]) and (
                        not matcher.get("argv_contains") or matcher["argv_contains"] in argv
                    ):
                        item = identity(p.pid)
                        if (
                            item
                            and p.pid != os.getpid()
                            and not (self.auxiliary and self.auxiliary.owns_process(item))
                        ):
                            found.append(item)
                        break
            except (psutil.Error, OSError):
                continue
        return found

    def capture_owned(self, native_candidates=None):
        if self.process is not None:
            item = identity(self.process.pid) if self.process.poll() is None else None
            if item:
                self.owned.add(item)
                try:
                    self.owned.update(
                        x
                        for p in psutil.Process(item[0]).children(recursive=True)
                        if (x := identity(p.pid))
                    )
                except psutil.Error:
                    pass
            # Session membership preserves ownership after ordinary reparenting.
            # Container exec may detach from both ancestry and session: its argv
            # must explicitly forward our unguessable per-launch environment tag.
            if self.launch_id:
                candidates = (
                    self.native_processes() if native_candidates is None else native_candidates
                )
                for candidate in candidates:
                    try:
                        env = psutil.Process(candidate[0]).environ()
                        if (
                            env.get("IGM_ENGINE_RUN_ID") == self.launch_id
                            and identity(candidate[0]) == candidate
                        ):
                            self.owned.add(candidate)
                    except psutil.Error:
                        continue
            # An exited launcher's numeric SID is not ownership evidence once
            # no verified member survives: that PID/SID could have been reused.
            trusted_session = False
            for owned in tuple(self.owned):
                try:
                    if identity(owned[0]) == owned and os.getsid(owned[0]) == self.process.pid:
                        trusted_session = True
                        break
                except OSError:
                    continue
            if trusted_session:
                for p in psutil.process_iter(["pid"]):
                    try:
                        candidate = identity(p.pid)
                        if candidate and os.getsid(p.pid) == self.process.pid:
                            if identity(p.pid) == candidate:
                                self.owned.add(candidate)
                    except (psutil.Error, OSError):
                        continue

    def spec(self):
        return self.active_spec or self.config["engines"][self.engine]["models"][self.model]

    def read_context(self, slots):
        if self.active_settings is None or not isinstance(slots, list) or not slots:
            return
        contexts = [slot.get("n_ctx") for slot in slots if isinstance(slot, dict)]
        if len(contexts) == len(slots) and all(type(n) is int and n > 0 for n in contexts):
            context = min(contexts)
            if self.spec().get("pooled_slot_probe") and len(slots) == 1:
                context //= self.spec().get("chat_slots", 1)
                if context < 1:
                    return
            self.active_settings["context"] = context
            self.active_settings["context_source"] = "native_slots"

    async def native_slots(self):
        if not self.model or self.phase == "unloaded":
            return None
        spec = self.spec()
        generation = (self.engine, self.model, self.launch_id, self.selection_id)
        settings = self.active_settings
        if spec.get("probe", "slots") != "slots":
            return None
        try:
            r = await self.http.get(spec["base_url"] + "/slots", timeout=2)
            r.raise_for_status()
            slots = r.json()
            # Dashboard probes run without the lifecycle lock. A response from an
            # old launch must not supply occupancy or context for its replacement.
            if generation != (self.engine, self.model, self.launch_id, self.selection_id) or (
                settings is not self.active_settings
            ):
                return None
            self.read_context(slots)
            if (
                not isinstance(slots, list)
                or not slots
                or any(not isinstance(s.get("is_processing"), bool) for s in slots)
            ):
                return None
            if spec.get("pooled_slot_probe") and len(slots) == 1:
                # Kyojin reports the shared cache as one row. IGM counts its own sessions.
                total = spec.get("chat_slots", 1)
                busy = slots[0]["is_processing"]
                return (total if busy and not self.active else int(busy)), total
            return sum(s["is_processing"] for s in slots), len(slots)
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            return None

    async def native_busy(self):
        if not self.model or self.phase == "unloaded":
            return False
        slots = await self.native_slots()
        return slots[0] > 0 if slots is not None else None

    def chat_slots(self, native, admitted=0):
        """Capacity of the loaded model. ``admitted`` counts requests the broker has started."""
        if not self.model or self.phase != "ready":
            return None
        spec = self.spec()
        limit = spec.get("chat_slots", 1)
        used = max(len(self.active), admitted)
        if spec.get("probe", "slots") == "slots":
            if native is None:
                return {"total": limit, "available": 0 if used >= limit else None}
            native_busy, native_total = native
            limit = min(limit, native_total)
            # Native processing can already include requests admitted by the proxy.
            used = max(used, native_busy)
        return {"total": limit, "available": max(0, limit - used)}

    def refresh_liveness(self):
        if self.phase == "ready" and (self.process is None or self.process.poll() is not None):
            self.phase = "error"
            self.last_error = "Backend exited; reload using control API"

    def mark_ready(self):
        self.phase = "ready"
        if self.tracker is not None:
            self.tracker.start()
        if self.auxiliary is not None:
            self.auxiliary.kick()

    def drain(self):
        if self.drain_queue is not None:
            self.drain_queue()

    def reset_loaded(self):
        self.drain()
        if self.memory_watch_task is not None:
            self.memory_watch_task.cancel()
            self.memory_watch_task = None
        if self.tracker is not None:
            self.tracker.finish()
        if self.launch_config_path is not None:
            self.launch_config_path.unlink(missing_ok=True)
            self.launch_config_path = None
        self.process = None
        self.owned.clear()
        self.model = None
        self.active_spec = None
        self.selected_settings = None
        self.active_settings = None
        self.selection_id = secrets.token_hex(24)
        self.launch_id = None
        self.last_error = None
        self.phase = "selected" if self.engine else "unloaded"
        if self.auxiliary is not None:
            self.auxiliary.kick()

    async def clear_requests(self):
        tasks = {entry.get("task") for entry in self.active.values()}
        self.active.clear()
        tasks.discard(None)
        tasks.discard(asyncio.current_task())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _stop(self, force=False):
        task = asyncio.create_task(self._stop_impl(force))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await finish_cleanup(task)
            raise

    def signal_owned(self, snapshot, sig):
        failed = False
        for item in snapshot:
            try:
                signal_identity(item, sig)
            except OSError:
                failed = True
        if failed:
            self.phase = "error"
            self.last_error = "Cannot signal owned backend; check process permissions"
            raise HTTPException(503, self.last_error)

    async def _stop_impl(self, force=False):
        self.capture_owned()
        alive = any(identity(p[0]) == p for p in self.owned)
        if not alive:
            await self.clear_requests()
            self.reset_loaded()
            return
        busy = await self.native_busy()
        gateway_only = self.model and self.spec().get("probe") == "gateway_only"
        if not force and (self.active or (busy is not False and not gateway_only)):
            raise HTTPException(
                409, "Engine busy or native occupancy unknown; retry or explicitly force"
            )
        self.drain()
        self.phase = "stopping"
        if force:
            await self.clear_requests()
        self.capture_owned()
        snapshot = set(self.owned)
        self.signal_owned(snapshot, signal.SIGTERM)
        deadline = time.monotonic() + self.config.get("stop_timeout", 8)
        while any(identity(p[0]) == p for p in snapshot) and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        self.signal_owned(snapshot, signal.SIGKILL)
        deadline = time.monotonic() + 5
        while any(identity(p[0]) == p for p in snapshot) and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        if self.process is not None:
            self.process.poll()
        survivors = [p for p in snapshot if identity(p[0]) == p]
        if survivors or self.native_processes():
            self.phase = "error"
            raise HTTPException(503, "Native process survived shutdown; new engine refused")
        self.reset_loaded()

    async def interrupt_loading(self, force):
        task = self.loading_task
        if force and self.phase == "loading" and task and task is not asyncio.current_task():
            self.load_interrupted = True
            self.phase = "stopping"
            task.cancel()
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                try:
                    await finish_cleanup(task)
                except asyncio.CancelledError:
                    pass

    async def select_engine(self, engine, force=False):
        self.check_update()
        if engine not in self.config["engines"]:
            raise HTTPException(404, "Unknown engine")
        await self.interrupt_loading(force)
        async with self.lock:
            if engine not in self.config["engines"]:
                raise HTTPException(404, "Unknown engine")
            if engine == self.engine:
                return
            self.check_lease()
            await self._stop(force)
            if self.native_processes():
                raise HTTPException(409, "Unmanaged native engines present; reconcile first")
            self.engine = engine
            self.model = None
            self.phase = "selected"

    async def unload(self, force=False):
        self.check_update()
        await self.interrupt_loading(force)
        async with self.lock:
            await self._stop(force)

    async def load_model(
        self,
        model,
        force=False,
        *,
        engine=None,
        context=None,
        reasoning=None,
        system_prompt=None,
        slots=None,
        calibration=None,
        reload_for_calibration=False,
    ):
        self.check_update()
        # Invalid force requests must never cancel another in-flight load.
        target, _, settings = self.prepare_model(
            model, engine, context, reasoning, system_prompt, slots
        )
        self.check_slots(target, model, settings)
        await self.interrupt_loading(force)
        if self.lifecycle_busy:
            raise HTTPException(409, "Lifecycle operation already running")
        operation = (
            self._load_model(model, force)
            if engine is None
            and context is None
            and reasoning is None
            and system_prompt is None
            and slots is None
            and calibration is None
            else self._load_model(
                model,
                force,
                engine=engine,
                context=context,
                reasoning=reasoning,
                system_prompt=system_prompt,
                slots=slots,
                **(
                    {"calibration": calibration, "reload_for_calibration": reload_for_calibration}
                    if calibration is not None
                    else {}
                ),
            )
        )
        task = asyncio.create_task(operation)
        self.loading_task = task
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                raise HTTPException(409, "Load cancelled by force") from None
            task.cancel()
            try:
                await finish_cleanup(task)
            except asyncio.CancelledError:
                pass
            raise
        finally:
            if self.loading_task is task:
                self.loading_task = None

    def prepare_model(
        self, model, engine=None, context=None, reasoning=None, system_prompt=None, slots=None
    ):
        self.check_update()
        target_engine = engine if engine is not None else self.engine
        if not target_engine:
            raise HTTPException(409, "Select an engine before a model")
        if target_engine not in self.config["engines"]:
            raise HTTPException(404, "Unknown engine")
        models = self.config["engines"][target_engine]["models"]
        if model not in models or not models[model].get("enabled", True):
            raise HTTPException(404, "Unknown or disabled model for selected engine")
        # Validate and freeze the complete target before touching the current process.
        # Registry/config mutation cannot redirect a running model's requests/probes.
        source = (
            self.active_spec
            if target_engine == self.engine and model == self.model and self.active_spec is not None
            else models[model]
        )
        # The frozen argv is already rendered; retain the administrator template
        # for subsequent context changes while preserving the active snapshot.
        source = copy.deepcopy(source)
        if "_config_template" in source:
            source["config_template"] = source.pop("_config_template")
        if "_argv_template" in source:
            source["argv"] = source.pop("_argv_template")
        if target_engine == self.engine and model == self.model and self.selected_settings:
            if context is None:
                context = self.selected_settings["context"]
            if reasoning is None:
                reasoning = self.selected_settings["reasoning"]
            if system_prompt is None:
                system_prompt = self.selected_settings.get("system_prompt", "")
            if slots is None:
                slots = self.selected_settings.get("slots")
        spec, settings = select(source, context, reasoning, system_prompt, slots)
        spec["_argv_template"] = source["argv"]
        return target_engine, spec, settings

    def check_slots(self, engine, model, settings):
        cfg = self.config["engines"][engine]["models"][model]
        default = cfg.get("chat_slots", 1)
        if (
            settings["slots"] != default
            and cfg.get("slot_limits", {}).get("adjustable")
            and self.tracker is not None
            and self.auxiliary is not None
        ):
            by_slots, fit = slot_profile(self, engine, model)
            choice = slot_choice(by_slots, fit, default, settings["slots"], settings["context"])
            if choice["reason"]:
                raise HTTPException(409, choice["reason"])

    @asynccontextmanager
    async def watch_load_memory(self, enabled, calibration):
        if not enabled:
            yield
            return
        low = None
        loop = asyncio.get_running_loop()
        log.info("Watching available memory during chat load and settle")

        async def watch():
            nonlocal low
            low = await self.wait_for_low_memory()
            deadline.reschedule(loop.time())

        try:
            async with asyncio.timeout(None) as deadline:
                watcher = asyncio.create_task(watch())
                try:
                    yield
                    if low is not None:
                        raise TimeoutError
                finally:
                    watcher.cancel()
        except TimeoutError:
            if low is None:
                raise
            prefix = "Calibration aborted" if calibration else "aborted"
            detail = f"{prefix}: available memory fell to {low >> 20} MiB"
            log.warning("%s", detail)
            await self._stop(force=True)
            self.last_error = detail
            raise MemoryAbort(503, detail) from None

    async def wait_for_low_memory(self):
        threshold = self.config.get("footprints", {}).get("abort_below_available_bytes", 1024**3)
        while True:
            try:
                available = await asyncio.to_thread(self.sample_available)
                if available < threshold:
                    return available
            except (OSError, ValueError):
                pass
            await asyncio.sleep(1)

    async def watch_settling_memory(self, launch_id):
        try:
            try:
                async with asyncio.timeout(self.tracker.settle_seconds):
                    available = await self.wait_for_low_memory()
            except TimeoutError:
                return
            async with self.lock:
                if self.launch_id != launch_id or self.phase != "ready":
                    return
                detail = f"aborted: available memory fell to {available >> 20} MiB"
                log.warning("%s", detail)
                # reset_loaded cancels stale watchers. This watcher owns the stop.
                self.memory_watch_task = None
                try:
                    await self._stop(force=True)
                except (HTTPException, OSError):
                    detail += "; engine shutdown failed"
                    log.exception("Could not unload engine after low-memory abort")
                self.last_error = detail
        finally:
            if self.memory_watch_task is asyncio.current_task():
                self.memory_watch_task = None

    async def settle_footprint(self, calibration):
        await asyncio.sleep(self.tracker.settle_seconds + self.tracker.interval + 1)
        if self.process is None or self.process.poll() is not None:
            raise RuntimeError("Backend exited while settling")
        return self.tracker.record_now(calibration)

    async def _load_model(
        self,
        model,
        force=False,
        *,
        engine=None,
        context=None,
        reasoning=None,
        system_prompt=None,
        slots=None,
        calibration=None,
        reload_for_calibration=False,
    ):
        async with self.lock:
            self.check_update()
            target_engine, spec, settings = self.prepare_model(
                model, engine, context, reasoning, system_prompt, slots
            )
            self.check_slots(target_engine, model, settings)
            same_model = target_engine == self.engine and model == self.model
            if (
                same_model
                and not reload_for_calibration
                and self.phase == "ready"
                and self.process is not None
                and self.process.poll() is None
            ):
                if settings == self.selected_settings:
                    if calibration:
                        if self.memory_watch_task is not None:
                            self.memory_watch_task.cancel()
                            self.memory_watch_task = None
                        async with self.watch_load_memory(True, calibration):
                            return await self.settle_footprint(calibration)
                    return
                # A different context or slot count changes the launch, so it restarts the engine;
                # reasoning and the system prompt can be applied to the running one.
                if (
                    not calibration
                    and settings["context"] == self.selected_settings["context"]
                    and (settings.get("slots") == self.selected_settings.get("slots"))
                    and (
                        settings["reasoning"] == self.selected_settings["reasoning"]
                        or spec.get("reasoning_change", "fixed") == "request"
                    )
                ):
                    self.selected_settings = settings
                    self.active_settings["reasoning"] = settings["reasoning"]
                    self.active_settings["system_prompt"] = settings["system_prompt"]
                    self.selection_id = secrets.token_hex(24)
                    return
            self.check_lease()
            await self._stop(force)
            if self.native_processes():
                raise HTTPException(409, "Native engines still running; load refused")
            if self.auxiliary is not None:
                # The chat model has priority: unload only the auxiliary services that do not
                # fit with it (all of them when its memory footprint is unrecorded).
                await self.auxiliary.make_room_for_chat(target_engine, model, spec, settings)
            self.engine = target_engine
            self.active_spec = spec
            self.selected_settings = settings
            self.active_settings = {
                "context": settings["context"],
                "requested_context": settings["context"],
                "slots": settings["slots"],
                "context_source": "declared" if settings["context"] is not None else "unknown",
                "reasoning": settings["reasoning"],
                "system_prompt": settings["system_prompt"],
            }
            self.selection_id = secrets.token_hex(24)
            self.model = model
            self.phase = "loading"
            self.loading_task = asyncio.current_task()
            self.load_interrupted = False
            self.last_error = None
            self.launch_id = secrets.token_hex(24)
            key = f"{target_engine}/{model}"
            fingerprint = chat_fingerprint(target_engine, model, spec)
            guarded = (
                self.tracker is not None
                and self.sample_available is not None
                and (
                    calibration
                    or self.tracker.store.measured_at(CHAT, key, fingerprint, settings["context"])
                    is None
                )
            )
            try:
                async with self.watch_load_memory(guarded, calibration):
                    await self._start_backend(spec, settings, key, fingerprint)
                    if calibration:
                        return await self.settle_footprint(calibration)
                if guarded:
                    self.memory_watch_task = asyncio.create_task(
                        self.watch_settling_memory(self.launch_id)
                    )
            except MemoryAbort:
                raise
            except BaseException:
                await finish_cleanup(asyncio.create_task(self._stop(force=True)))
                if self.load_interrupted:
                    self.last_error = None
                else:
                    self.last_error = "Backend startup failed; inspect local engine log"
                    self.phase = "error"
                raise
            finally:
                self.loading_task = None

    async def _start_backend(self, spec, settings, key, fingerprint):
        if self.tracker is not None:
            self.tracker.begin_load(key, fingerprint, settings["context"], settings["slots"])
        argv = spec["argv"]
        if "config_template" in spec:
            self.launch_config_path = self.state_dir / f"launch-{self.launch_id}.json"
            fd = os.open(self.launch_config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as generated:
                json.dump(spec["config_template"], generated, allow_nan=False)
                generated.flush()
                os.fsync(generated.fileno())
            argv = [arg.replace("{config_path}", str(self.launch_config_path)) for arg in argv]
        with (self.state_dir / "engine.log").open("ab") as log:
            self.process = subprocess.Popen(
                [arg.replace("{launch_id}", self.launch_id) for arg in argv],
                cwd=spec.get("cwd"),
                env={
                    **{
                        k: v
                        for k, v in {**os.environ, **spec.get("env", {})}.items()
                        if not k.startswith("IGM_")
                        and k not in {"NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID"}
                    },
                    "IGM_ENGINE_RUN_ID": self.launch_id,
                },
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
        self.capture_owned()
        deadline = time.monotonic() + self.config.get("startup_timeout", 900)
        warmup_deadline = None
        healthy = False
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError("Backend exited while loading; inspect local engine log")
            # Validate ownership against the exact conflict snapshot:
            # a launched child can appear after an earlier enumeration.
            native = self.native_processes()
            self.capture_owned(native)
            if any(p not in self.owned for p in native):
                raise RuntimeError("Unmanaged native engine appeared during startup")
            try:
                r = await self.http.get(
                    spec["base_url"] + spec.get("ready_path", "/health"), timeout=2
                )
            except httpx.HTTPError:
                r = None
            if r is not None and r.is_success:
                healthy = True
                # Health success only proves the HTTP server is up. Native
                # engines run an empty-prompt warmup after that: hold the
                # loading phase until slots report idle so the first
                # admitted call is not rejected as a busy engine.
                if warmup_deadline is None:
                    warmup_deadline = time.monotonic() + self.config.get("warmup_timeout", 120)
                if spec.get("probe", "slots") != "slots" or await self.native_busy() is False:
                    self.mark_ready()
                    return
                if time.monotonic() >= warmup_deadline:
                    # Slots never settled to a verified idle state;
                    # admission still fail-closes on unknown occupancy.
                    await self.native_busy()
                    self.mark_ready()
                    return
            await asyncio.sleep(0.25)
        if healthy:
            # The server answered /health but the warmup hold outlasted
            # startup_timeout; a working engine must not fail the load.
            await self.native_busy()
            self.mark_ready()
            return
        raise TimeoutError("Model startup timed out")

    async def close(self):
        token = self.update_authorized.set(True)
        try:
            await self.unload(force=True)
        finally:
            self.update_authorized.reset(token)
            await self.http.aclose()
