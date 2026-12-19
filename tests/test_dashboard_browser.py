"""Real Chromium workflows for the control dashboard and session boundary."""

import asyncio
import json
import socket
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import uvicorn
from playwright.async_api import async_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "a sufficiently long test password"


@pytest.fixture
async def live_gateway(tmp_path):
    from gateway.app import create_app
    from gateway.browser_auth import BrowserAuth

    auth = BrowserAuth(tmp_path, {"enabled": True, "allow_insecure_http_sessions": True})
    auth.set_password(PASSWORD)
    config = {
        "allowed_hosts": ["127.0.0.1"],
        "engines": {"one": {"models": {}}},
        "browser_auth": {"enabled": True, "allow_insecure_http_sessions": True},
    }
    app = create_app(config, "a" * 32, "b" * 32, tmp_path)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)
    assert server.started
    yield f"http://127.0.0.1:{port}", auth
    server.should_exit = True
    await asyncio.to_thread(thread.join, 5)


@pytest.fixture
async def browser_page():
    async with async_playwright() as p:
        binaries = sorted(
            (Path.home() / ".cache/ms-playwright").glob("chromium-*/chrome-linux64/chrome")
        )
        executable = str(binaries[-1]) if binaries else None
        browser = await p.chromium.launch(
            headless=True, executable_path=executable, args=["--no-sandbox"]
        )
        page = await browser.new_page()
        yield page
        await browser.close()


class DashboardAPI:
    def __init__(self):
        self.authenticated = False
        self.requests = []
        self.hold_load = None
        self.hold_inspect = None
        self.roots = [{"id": "models", "label": "Local models"}]
        self.entries = [
            {"name": "sample.gguf", "path": "sample.gguf", "kind": "file"},
            {"name": "pack", "path": "pack", "kind": "directory"},
        ]
        self.errors = {}
        self.footprints = {}
        self.state = {
            "phase": "idle",
            "selected_engine": "one",
            "loaded_model": None,
            "active_requests": 0,
            "busy": False,
            "native_busy": False,
            "native_processes": [],
            "active_settings": {"context": 4096, "reasoning": "auto"},
        }
        self.engines = [
            {
                "id": "one",
                "label": "Fixture engine",
                "profiles": [{"id": "gguf", "label": "GGUF", "format": "gguf", "artifacts": []}],
                "models": [
                    {
                        "id": "fixture",
                        "context": 4096,
                        "enabled": True,
                        "context_limits": {
                            "min": 512,
                            "max": 8192,
                            "presets": [2048, 4096, 8192],
                            "adjustable": True,
                        },
                        "reasoning_modes": ["auto", "on", "off"],
                        "reasoning_change": "restart",
                    },
                    {
                        "id": "fixed",
                        "context": 2048,
                        "enabled": True,
                        "context_limits": {
                            "min": 2048,
                            "max": 2048,
                            "presets": [],
                            "adjustable": False,
                        },
                        "reasoning_modes": ["auto"],
                        "reasoning_change": "fixed",
                    },
                ],
            }
        ]

    async def route(self, route):
        request = route.request
        path = request.url.split("/api/", 1)[1].split("?", 1)[0]
        body = request.post_data_json if request.post_data else None
        self.requests.append((request.method, path, body, request.headers))
        status, result = 200, {}
        if path in self.errors:
            status, result = self.errors[path]
        elif path == "auth/config":
            result = {"enabled": True, "configured": True, "http_allowed": True}
        elif path == "auth/login":
            self.authenticated = body["password"] == PASSWORD
            if not self.authenticated:
                status, result = 401, {"detail": "Invalid password"}
            else:
                result = {
                    "authenticated": True,
                    "csrf_token": "csrf",
                    "session_id": "current",
                    "expires_at": 9999999999,
                }
        elif path == "auth/session":
            if self.authenticated:
                result = {
                    "authenticated": True,
                    "csrf_token": "csrf",
                    "session_id": "current",
                    "expires_at": 9999999999,
                }
            else:
                status, result = 401, {"detail": "Session expired"}
        elif not self.authenticated:
            status, result = 401, {"detail": "Session expired"}
        elif path == "auth/logout":
            self.authenticated = False
        elif path == "auth/sessions":
            result = {
                "sessions": [
                    {
                        "id": "current",
                        "label": "This browser",
                        "current": True,
                        "last_seen": 1800000000,
                        "expires_at": 1900000000,
                    },
                    {
                        "id": "other",
                        "label": "Other browser",
                        "current": False,
                        "last_seen": 1800000000,
                        "expires_at": 1900000000,
                    },
                ]
            }
        elif path.startswith("auth/sessions/"):
            if path.endswith("current"):
                self.authenticated = False
        elif path == "engines":
            result = {"engines": self.engines}
        elif path == "status":
            result = self.state.copy()
        elif path == "footprints":
            result = self.footprints
        elif path == "recovery":
            result = {"restart_gateway": True, "reboot_host": True, "pending": False}
        elif path == "telemetry":
            result = {
                "memory": {"total_bytes": 100, "available_bytes": 70, "pressure_bytes": 30},
                "gpus": [],
                "cpu_percent": 1,
                "swap_used_bytes": 0,
            }
        elif path == "model":
            self.state["phase"] = "loading"
            if self.hold_load:
                await self.hold_load.wait()
            self.state["phase"] = "idle"
            result = self.state.copy()
        elif path == "unload":
            if self.hold_load:
                self.hold_load.set()
        elif path == "model-files":
            if "root=" not in request.url:
                result = {"roots": self.roots}
            else:
                query = parse_qs(urlsplit(request.url).query)
                folder = query.get("path", [""])[0]
                result = {
                    "root": "models",
                    "path": folder,
                    "parent": "" if folder else None,
                    "absolute_path": "/models" + ("/" + folder if folder else ""),
                    "entries": self.entries,
                }
        elif path == "models/inspect":
            if self.hold_inspect:
                await self.hold_inspect.wait()
            result = {
                "candidate": {**body, "model": body.get("model") or "sample"},
                "summary": {"id": "sample", "context": 4096, "artifact_count": 1},
                "warnings": ["No model was loaded during inspection."],
            }
        elif path == "models":
            status, result = 201, {"id": body["model"]}
            self.engines[0]["models"].append(
                {"id": body["model"], "enabled": True, "context": 4096}
            )
        await route.fulfill(status=status, content_type="application/json", body=json.dumps(result))


async def mocked_dashboard(page, url):
    api = DashboardAPI()
    await page.route("**/api/**", api.route)
    await page.goto(url)
    return api


async def login(page):
    await page.get_by_label("Password", exact=True).fill(PASSWORD)
    await page.get_by_role("button", name="Sign in", exact=True).click()
    await expect(page.locator("#connection")).to_have_text("CONNECTED")


async def test_real_password_cookie_restore_logout(browser_page, live_gateway):
    page = browser_page
    url, _ = live_gateway
    await page.goto(url)
    await page.get_by_label("Password", exact=True).fill("wrong")
    await page.get_by_role("button", name="Sign in", exact=True).click()
    await expect(page.locator("#auth-error")).not_to_be_empty()
    await page.get_by_label("Remember this browser").check()
    await login(page)
    cookies = await page.context.cookies()
    assert any(c["httpOnly"] and c["expires"] > 0 for c in cookies)
    await page.reload()
    await expect(page.locator("#connection")).to_have_text("CONNECTED")
    await page.get_by_role("button", name="Sign out", exact=True).click()
    await expect(page.locator("#connection")).to_have_text("DISCONNECTED")
    await expect(page.locator("#engine")).to_be_disabled()


async def test_capabilities_payload_and_expiry(browser_page, live_gateway):
    page = browser_page
    api = await mocked_dashboard(page, live_gateway[0])
    await login(page)
    await page.locator("#model").select_option("fixture")
    await page.get_by_label("Context capacity", exact=True).select_option("8192")
    await page.get_by_label("Default reasoning", exact=True).select_option("off")
    await page.get_by_role("button", name="Load model", exact=True).click()
    await expect(page.locator("#notice")).to_have_text("Lifecycle action completed.")
    payload = next(r for r in api.requests if r[1] == "model")
    assert payload[2] == {
        "model": "fixture",
        "engine": "one",
        "context": 8192,
        "reasoning": "off",
        "system_prompt": "",
        "force": False,
    }
    assert payload[3]["x-csrf-token"] == "csrf"
    assert "authorization" not in payload[3]
    await page.locator("#model").select_option("fixed")
    await expect(page.locator("#context")).to_be_disabled()
    await expect(page.locator("#reasoning")).to_be_disabled()
    api.authenticated = False
    await page.evaluate("poll()")
    await expect(page.locator("#connection")).to_have_text("DISCONNECTED")
    await expect(page.locator("#loaded")).to_have_text("Nothing loaded")
    await expect(page.locator("#engine")).to_be_disabled()


async def test_registration_browse_review_save_and_stale(browser_page, live_gateway):
    page = browser_page
    api = await mocked_dashboard(page, live_gateway[0])
    await login(page)
    await page.get_by_text("Register a local model", exact=True).click()
    await page.get_by_role("button", name="Browse model path", exact=True).click()
    await expect(page.get_by_role("dialog", name="Browse server models")).to_be_visible()
    await page.get_by_role("button", name="Choose sample.gguf", exact=True).click()
    await expect(page.locator("#register-path")).to_have_value("/models/sample.gguf")
    await page.get_by_role("button", name="Inspect model", exact=True).click()
    await expect(page.locator("#add-model")).to_be_enabled()
    await page.screenshot(path="/tmp/gateway-dashboard-desktop.png", full_page=True)
    await page.get_by_label("Model ID", exact=True).fill("changed")
    await expect(page.locator("#add-model")).to_be_disabled()
    await page.get_by_role("button", name="Inspect model", exact=True).click()
    await expect(page.locator("#add-model")).to_be_enabled()
    await page.get_by_role("button", name="Add model", exact=True).click()
    await expect(page.locator("#model")).to_have_value("changed")
    assert next(r for r in api.requests if r[1] == "models")[2]["model"] == "changed"
    assert not any(r[1] == "model" for r in api.requests)
    await page.get_by_role("button", name="Browse model path", exact=True).click()
    await page.get_by_role("button", name="Choose sample.gguf", exact=True).click()
    api.hold_inspect = asyncio.Event()
    await page.get_by_role("button", name="Inspect model", exact=True).click()
    await page.get_by_label("Model ID", exact=True).fill("newer")
    async with page.expect_response("**/api/models/inspect"):
        api.hold_inspect.set()
    await page.wait_for_function("!inspecting")
    await expect(page.locator("#add-model")).to_be_disabled()


async def test_force_cancel_loading_recovery_and_keyboard(browser_page, live_gateway):
    page = browser_page
    api = await mocked_dashboard(page, live_gateway[0])
    await login(page)
    api.hold_load = asyncio.Event()
    await page.locator("#model").select_option("fixture")
    await page.get_by_role("button", name="Load model", exact=True).click()
    await page.evaluate("poll()")
    await page.get_by_text("Interrupt an active request", exact=True).click()
    await page.locator("#force").check()
    await page.locator("#unload").click()
    dialog = page.get_by_role("dialog", name="Interrupt current inference?")
    await expect(dialog).to_be_visible()
    await expect(dialog.get_by_role("button", name="Cancel", exact=True)).to_be_focused()
    await page.keyboard.press("Escape")
    assert not any(r[1] == "unload" for r in api.requests)
    await page.locator("#unload").click()
    await dialog.get_by_role("button", name="Interrupt inference", exact=True).click()
    await expect(page.locator("#force")).not_to_be_checked()
    assert any(r[1] == "unload" and r[2]["force"] for r in api.requests)
    await page.get_by_role("button", name="Restart gateway", exact=True).click()
    await page.keyboard.press("Escape")
    assert not any(r[1].startswith("recovery/") for r in api.requests)
    await page.set_viewport_size({"width": 390, "height": 844})
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    await page.locator("#model").focus()
    await page.keyboard.press("ArrowDown")
    await page.keyboard.press("Enter")
    await page.screenshot(path="/tmp/gateway-dashboard-narrow.png", full_page=True)


async def test_custom_context_validation_and_catalog_refresh(browser_page, live_gateway):
    page = browser_page
    api = await mocked_dashboard(page, live_gateway[0])
    await login(page)
    await page.locator("#model").select_option("fixture")
    await page.get_by_label("Context capacity", exact=True).select_option("custom")
    custom = page.get_by_label("Custom context capacity", exact=True)
    await custom.fill("8193")
    await page.get_by_role("button", name="Load model", exact=True).click()
    await expect(custom).to_have_attribute("aria-invalid", "true")
    assert not any(r[1] == "model" for r in api.requests)
    await custom.fill("6144")
    await page.get_by_label("Default reasoning", exact=True).select_option("on")
    await page.evaluate("poll()")
    await expect(custom).to_have_value("6144")
    api.engines[0]["models"].append({"id": "external", "context": 4096, "enabled": True})
    await page.get_by_role("button", name="Refresh models", exact=True).click()
    await expect(page.locator("#model option[value=external]")).to_have_count(1)
    await expect(page.locator("#context")).to_have_value("custom")
    await expect(custom).to_have_value("6144")
    await expect(page.locator("#reasoning")).to_have_value("on")
    await page.get_by_role("button", name="Load model", exact=True).click()
    await expect(page.locator("#notice")).to_have_text("Lifecycle action completed.")
    assert next(r for r in api.requests if r[1] == "model")[2]["context"] == 6144


async def test_real_session_revocation_and_keyboard(browser_page, live_gateway):
    page = browser_page
    url, auth = live_gateway
    await page.goto(url)
    await login(page)
    token, other = auth.login(PASSWORD, False, "other", "Other browser")
    await page.get_by_role("button", name="Browser sessions", exact=True).click()
    row = page.locator(".session-row").filter(has_text="Other browser")
    await row.get_by_role("button", name="Revoke browser", exact=True).click()
    dialog = page.get_by_role("dialog", name="Revoke browser access?")
    await expect(dialog.get_by_role("button", name="Cancel", exact=True)).to_be_focused()
    await page.keyboard.press("Escape")
    assert auth.authenticate(token) is not None
    await row.get_by_role("button", name="Revoke browser", exact=True).click()
    await dialog.get_by_role("button", name="Revoke access", exact=True).click()
    await expect(page.locator("#notice")).to_have_text("Browser access revoked.")
    assert auth.authenticate(token) is None
    await page.get_by_role("button", name="Revoke this browser", exact=True).click()
    await dialog.get_by_role("button", name="Revoke access", exact=True).click()
    await expect(page.locator("#connection")).to_have_text("DISCONNECTED")
    await expect(page.locator("#engine")).to_be_disabled()


async def test_directory_companions_filter_pagination_empty_and_errors(browser_page, live_gateway):
    page = browser_page
    api = await mocked_dashboard(page, live_gateway[0])
    api.engines[0]["profiles"].append(
        {"id": "pack", "label": "Model pack", "format": "strata", "artifacts": ["vision"]}
    )
    await login(page)
    await page.get_by_text("Register a local model", exact=True).click()
    await page.locator("#register-profile").select_option("pack")
    await page.get_by_role("button", name="Browse model path", exact=True).click()
    await page.get_by_role("button", name="Choose this directory", exact=True).click()
    await expect(page.locator("#register-path")).to_have_value("/models")
    await page.get_by_role("button", name="Browse companion vision", exact=True).click()
    await page.get_by_label("Filter this folder", exact=True).fill("not-present")
    await expect(page.locator("#file-status")).to_contain_text("No matching entries")
    await page.get_by_role("button", name="Clear file filter", exact=True).click()
    await expect(page.get_by_label("Filter this folder", exact=True)).to_be_focused()
    await page.get_by_role("button", name="Choose this directory", exact=True).click()
    await page.get_by_role("button", name="Inspect model", exact=True).click()
    await expect(page.locator("#add-model")).to_be_enabled()
    payload = next(r for r in api.requests if r[1] == "models/inspect")[2]
    assert payload["path"] == "/models" and payload["artifacts"] == {"vision": "/models"}
    api.entries = [
        {"name": f"model-{i}.gguf", "path": f"model-{i}.gguf", "kind": "file"} for i in range(120)
    ]
    await page.get_by_role("button", name="Browse model path", exact=True).click()
    await expect(page.locator(".file-row")).to_have_count(100)
    await page.get_by_role("button", name="Show more entries", exact=True).click()
    await expect(page.locator(".file-row")).to_have_count(120)
    await page.get_by_role("button", name="Choose model-0.gguf", exact=True).click()
    api.errors["models/inspect"] = (422, {"detail": "Unsupported model metadata"})
    await page.get_by_role("button", name="Inspect model", exact=True).click()
    await expect(page.locator("#registration-status")).to_contain_text("Unsupported model metadata")
    await expect(page.locator("#add-model")).to_be_disabled()
    api.roots = []
    await page.get_by_role("button", name="Browse model path", exact=True).click()
    await expect(page.locator("#file-status")).to_contain_text("No approved model roots")
    await page.keyboard.press("Escape")
    api.engines[0]["profiles"] = []
    await page.get_by_role("button", name="Refresh models", exact=True).click()
    await expect(page.locator("#registration-help")).to_contain_text("No registration profiles")


async def test_control_key_and_csrf_reauthentication(browser_page, live_gateway):
    page = browser_page
    url, _ = live_gateway
    await page.goto(url)
    await page.get_by_text("Advanced: control key", exact=True).click()
    await page.get_by_label("Control credential", exact=True).fill("a" * 32)
    await page.get_by_role("button", name="Show control key", exact=True).click()
    await expect(page.locator("#key")).to_have_attribute("type", "text")
    await page.get_by_role("button", name="Connect", exact=True).click()
    await expect(page.locator("#connection")).to_have_text("CONNECTED")
    await expect(page.locator("#key")).to_have_value("")
    await page.get_by_role("button", name="Forget key", exact=True).click()
    await expect(page.locator("#connection")).to_have_text("DISCONNECTED")
    await page.reload()
    await expect(page.locator("#engine")).to_be_disabled()
    api = await mocked_dashboard(page, url)
    await login(page)
    await page.locator("#model").select_option("fixture")
    api.errors["model"] = (403, {"detail": "CSRF token mismatch"})
    await page.get_by_role("button", name="Load model", exact=True).click()
    await expect(page.locator("#connection")).to_have_text("DISCONNECTED")
    await expect(page.locator("#notice")).to_contain_text("Sign in again")
    await expect(page.locator("#engine")).to_be_disabled()


async def test_saved_and_loaded_reasoning_defaults_are_preserved(browser_page, live_gateway):
    page = browser_page
    api = await mocked_dashboard(page, live_gateway[0])
    api.engines[0]["models"][0]["reasoning"] = "off"
    await login(page)
    await page.locator("#model").select_option("fixture")
    await expect(page.locator("#reasoning")).to_have_value("off")
    await page.get_by_role("button", name="Load model", exact=True).click()
    await expect(page.locator("#notice")).to_have_text("Lifecycle action completed.")
    assert next(r for r in api.requests if r[1] == "model")[2]["reasoning"] == "off"
    api.engines[0]["models"][0]["reasoning"] = "auto"
    api.state["loaded_model"] = "fixture"
    api.state["active_settings"]["reasoning"] = "off"
    api.state["active_settings"]["requested_context"] = 6144
    api.state["active_settings"]["context"] = 4096
    api.state["active_settings"]["context_source"] = "native_slots"
    await page.reload()
    await expect(page.locator("#model")).to_have_value("fixture")
    await expect(page.locator("#reasoning")).to_have_value("off")
    await expect(page.locator("#context")).to_have_value("custom")
    await expect(page.locator("#custom-context")).to_have_value("6144")
    await expect(page.locator("#active-settings")).to_contain_text("4096 tokens (native_slots)")
    await page.locator("#reasoning").select_option("on")
    await page.evaluate("poll()")
    await expect(page.locator("#reasoning")).to_have_value("on")
    await page.get_by_role("button", name="Refresh models", exact=True).click()
    await expect(page.locator("#reasoning")).to_have_value("on")
    await expect(page.locator("#context")).to_have_value("custom")
    await expect(page.locator("#custom-context")).to_have_value("6144")
    await page.get_by_role("button", name="Load model", exact=True).click()
    await expect(page.locator("#notice")).to_have_text("Lifecycle action completed.")
    payload = [r for r in api.requests if r[1] == "model"][-1][2]
    assert payload["context"] == 6144 and payload["reasoning"] == "on"


async def test_generation_line_renders_after_sign_in(browser_page, live_gateway):
    page = browser_page
    await page.goto(live_gateway[0])
    await login(page)
    await expect(page.locator("#generation")).to_have_text(
        "No generation data since the gateway started"
    )


async def test_update_authorization_and_reviewable_public_report(browser_page, live_gateway):
    page = browser_page
    await mocked_dashboard(page, live_gateway[0])
    sha = "a" * 40
    calls = []
    view = {
        "enabled": True,
        "busy": False,
        "job": None,
        "recovery_required": False,
        "engines": [
            {
                "id": "fixture-update",
                "installed_version": "b" * 40,
                "tests": [{"model": "test-model", "context": 4096}],
                "available": [{"name": "v2", "revision": sha}],
                "staged": [{"revision": sha, "checked": True}],
                "rollback_available": True,
            }
        ],
    }

    async def updates(route):
        path = route.request.url.split("/api/updates", 1)[1]
        if route.request.method == "POST":
            calls.append(route.request.post_data_json)
            result = view
        elif path == "/report":
            result = {
                "title": "Engine update compatibility report",
                "body": "Review this report. GitHub issues are public.\nresult: failed\nrollback: verified",
            }
        else:
            result = view
        await route.fulfill(content_type="application/json", body=json.dumps(result))

    await page.route("**/api/updates**", updates)
    await login(page)
    await page.get_by_text("Engine updates and rollback", exact=True).click()
    await expect(page.locator("#updates-tests")).to_contain_text("test-model at 4096")
    await page.locator("#updates-version").select_option(sha)
    await expect(page.locator("#updates-apply")).to_be_disabled()
    await page.locator("#updates-consent").check()
    await page.locator("#updates-apply").click()
    await expect(page.locator("#confirm-description")).to_contain_text("test-model")
    await page.locator("#confirm-accept").click()
    await expect(page.locator("#updates-consent")).not_to_be_checked()
    assert calls == [{"action": "apply", "revision": sha, "test_models": ["test-model"]}]
    await page.get_by_role("button", name="Review problem report").click()
    await expect(page.locator("#updates-report-panel")).to_be_visible()
    href = await page.locator("#updates-report-link").get_attribute("href")
    assert href.startswith("https://github.com/vkotios/inference-gateway-manager/issues/new?")
    assert "rollback%3A+verified" in href
    await page.locator("#updates-report-body").fill("Reviewed report")
    await expect(page.locator("#updates-report-link")).to_have_attribute(
        "href", __import__("re").compile(".*body=Reviewed\\+report.*")
    )
    await page.set_viewport_size({"width": 390, "height": 844})
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    await page.get_by_role("button", name="Sign out", exact=True).click()
    await expect(page.locator("#updates-report-body")).to_have_value("")


async def test_system_prompt_is_optional_preserved_and_sent_on_load(browser_page, live_gateway):
    page = browser_page
    api = await mocked_dashboard(page, live_gateway[0])
    await login(page)
    await page.locator("#model").select_option("fixture")
    await expect(page.locator("#system-prompt")).to_have_value("")
    await page.locator("#system-prompt").fill("Answer concisely.")
    await page.evaluate("poll()")
    await page.get_by_role("button", name="Refresh models", exact=True).click()
    await expect(page.locator("#system-prompt")).to_have_value("Answer concisely.")
    await page.get_by_role("button", name="Load model", exact=True).click()
    await expect(page.locator("#notice")).to_have_text("Lifecycle action completed.")
    assert [r for r in api.requests if r[1] == "model"][-1][2][
        "system_prompt"
    ] == "Answer concisely."
    api.state["loaded_model"] = "fixture"
    api.state["active_settings"]["system_prompt"] = "Saved for selection."
    await page.reload()
    await expect(page.locator("#system-prompt")).to_have_value("Saved for selection.")
    api.engines[0]["models"][1]["system_prompt_supported"] = False
    async with page.expect_response("**/api/engines"):
        await page.get_by_role("button", name="Refresh models", exact=True).click()
    await expect(page.locator("#notice")).to_contain_text("Model catalog refreshed")
    await page.locator("#model").select_option("fixed")
    await expect(page.locator("#system-prompt")).to_be_disabled()
    await expect(page.locator("#system-prompt")).to_have_value("")


@pytest.mark.asyncio
async def test_auxiliary_services_have_independent_controls(browser_page, live_gateway):
    page = browser_page
    await page.goto(live_gateway[0])
    await login(page)
    transcription = page.locator("#aux-transcription")
    embeddings = page.locator("#aux-embeddings")
    await expect(transcription.get_by_text("Disabled", exact=True)).to_be_visible()
    await expect(embeddings.get_by_text("Disabled", exact=True)).to_be_visible()
    await transcription.get_by_role("button", name="Enable", exact=True).click()
    await expect(transcription.get_by_text("Enabled; no model loaded")).to_be_visible()
    await expect(embeddings.get_by_text("Disabled", exact=True)).to_be_visible()
    await transcription.get_by_role("button", name="Disable", exact=True).click()
    await expect(transcription.get_by_text("Disabled", exact=True)).to_be_visible()


def admission_view(**changes):
    view = {
        "model": "one/fixture",
        "mode": "queued",
        "configured_mode": "auto",
        "slots_total": 3,
        "reserved_now": 1,
        "reservation_override": None,
        "paused_batch": False,
        "settings": {
            "mode": "auto",
            "reservedInteractive": 0,
            "maxQueue": 32,
            "interactiveTimeoutS": 120,
            "batchTimeoutS": 900,
            "borrowShortTokens": 512,
            "sizeClassExpectedTokens": {"XS": 256, "S": 1024, "M": 4096},
        },
        "running": [
            {
                "id": "r1",
                "client": "orch/run-42",
                "priority": "batch",
                "borrowed": False,
                "elapsed_seconds": 12.3,
                "waited_ms": 0,
                "expected_tokens": 300,
                "expected_source": "history",
                "tokens": 150,
                "aborting": False,
            },
            {
                "id": "r2",
                "client": "<img src=x onerror=window.pwned=1>",
                "priority": "interactive",
                "borrowed": False,
                "elapsed_seconds": 1.0,
                "waited_ms": 0,
                "expected_tokens": None,
                "expected_source": "unknown",
                "tokens": None,
                "aborting": False,
            },
        ],
        "queue": [
            {
                "id": "q1",
                "client": "orch/run-43",
                "priority": "batch",
                "waited_seconds": 30.0,
                "expected_tokens": 2000,
                "expected_source": "size_class",
                "short": False,
            }
        ],
        "counters": {
            "interactive": {
                "admitted": 5,
                "waited": 1,
                "timeouts": 0,
                "queue_full": 0,
                "dropped": 0,
            },
            "batch": {"admitted": 9, "waited": 4, "timeouts": 1, "queue_full": 0, "dropped": 0},
        },
        "aborted": 0,
        "wait_ms": {"interactive": {"last": 40, "p95": 40}, "batch": {"last": 61200, "p95": 61200}},
        "boot_id": "boot",
        "event_cursor": 0,
        "state_error": None,
    }
    view.update(changes)
    return view


async def test_admission_panel_shows_slots_queue_and_asks_for_a_reason_before_abort_or_drop(
    browser_page, live_gateway
):
    page = browser_page
    api = await mocked_dashboard(page, live_gateway[0])
    api.state["admission"] = admission_view()
    calls = []

    async def admission(route):
        calls.append(
            (route.request.url.split("/api/admission", 1)[1], route.request.post_data_json)
        )
        await route.fulfill(content_type="application/json", body="{}")

    await page.route("**/api/admission/**", admission)
    await login(page)
    await expect(page.locator("#admission-badge")).to_have_text("QUEUING")
    await expect(page.locator("#admission-summary")).to_contain_text("1/32 waiting")
    await expect(page.locator("#admission-summary")).to_contain_text("longest wait 30")
    await expect(page.locator("#admission-summary")).to_contain_text("3 chat slots")
    await expect(page.locator("#admission-slots")).to_contain_text("orch/run-42 · batch")
    await expect(page.locator("#admission-queue")).to_contain_text("1. orch/run-43 · batch")
    await expect(page.locator("#admission-counters")).to_contain_text(
        "Started: 5 interactive, 9 batch"
    )
    drop = page.get_by_role("button", name="Drop…")
    await drop.focus()
    await page.evaluate("showAdmission({...admissionView, slots_total: 1})")
    await expect(drop).to_be_focused()
    await expect(page.locator("#adm-help")).to_contain_text("1 chat slot")
    await page.evaluate("showAdmission({...admissionView, mode: 'single'})")
    await expect(page.locator("#admission-badge")).to_have_text("NO QUEUE")
    await page.evaluate("""showAdmission({...admissionView, mode: 'queued', paused_batch: true,
        settings: {...admissionView.settings, maxQueue: 0}})""")
    await expect(page.locator("#admission-badge")).to_have_text("BATCH PAUSED")
    await expect(page.locator("#admission-summary")).to_contain_text("HTTP 429")
    await page.evaluate("view => showAdmission(view)", api.state["admission"])
    # Client names are text, never markup.
    assert await page.locator("#admission-slots img").count() == 0
    assert await page.evaluate("window.pwned === undefined")
    # Abort needs a reason; Cancel is focused first; Escape changes nothing.
    await page.get_by_role("button", name="Abort…").first.click()
    await expect(page.locator("#confirm-cancel")).to_be_focused()
    await expect(page.locator("#confirm-accept")).to_be_disabled()
    await page.keyboard.press("Escape")
    await expect(page.locator("#confirm-dialog")).not_to_be_visible()
    assert calls == []
    await page.get_by_role("button", name="Abort…").first.click()
    await page.locator("#confirm-reason").fill("wrong model for this task")
    await page.locator("#confirm-accept").click()
    await expect(page.locator("#admission-status")).to_contain_text("Request aborted")
    assert calls == [("/requests/r1/abort", {"reason": "wrong model for this task"})]
    await page.get_by_role("button", name="Drop…").click()
    await page.locator("#confirm-reason").fill("stale")
    await page.locator("#confirm-accept").click()
    await expect(page.locator("#admission-status")).to_contain_text("Request dropped")
    assert calls[-1] == ("/queue/q1/drop", {"reason": "stale"})
    # Reservation and batch controls.
    await page.get_by_role("button", name="Pause batch").click()
    assert calls[-1] == ("/pause", {"paused": True})
    await page.get_by_role("button", name="Reserve a slot today").click()
    assert calls[-1] == ("/reservation", {"value": 1})
    await page.get_by_role("button", name="Release reservation today").click()
    assert calls[-1] == ("/reservation", {"value": 0})
    # The other confirmations still work without a reason field.
    await page.set_viewport_size({"width": 390, "height": 844})
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")


async def test_admission_settings_form_builds_a_calendar_and_keeps_edits_across_polls(
    browser_page, live_gateway
):
    page = browser_page
    api = await mocked_dashboard(page, live_gateway[0])
    api.state["admission"] = admission_view()
    saved = []

    async def admission(route):
        saved.append(route.request.post_data_json)
        await route.fulfill(content_type="application/json", body="{}")

    await page.route("**/api/admission/settings", admission)
    await login(page)
    await page.get_by_text("Admission settings", exact=True).click()
    await expect(page.locator("#adm-maxq")).to_have_value("32")
    await page.locator("#adm-reserved-day").fill("1")
    await page.locator("#adm-tz").fill("Europe/Athens")
    await page.evaluate("poll()")  # a background poll must not overwrite the edit
    await expect(page.locator("#adm-reserved-day")).to_have_value("1")
    await page.get_by_role("button", name="Save settings").click()
    await expect(page.locator("#admission-status")).to_contain_text("settings saved")
    settings = saved[-1]["settings"]
    assert settings["reservedInteractive"] == {
        "default": 0,
        "windows": [
            {
                "days": ["mon", "tue", "wed", "thu", "fri"],
                "start": "08:00",
                "end": "20:00",
                "reserved": 1,
            }
        ],
        "timezone": "Europe/Athens",
    }
    assert settings["maxQueue"] == 32 and settings["mode"] == "auto"
    await page.locator("#adm-maxq").fill("")
    await page.get_by_role("button", name="Save settings").click()
    await expect(page.locator("#admission-status")).to_contain_text("must be a whole number")
    await page.get_by_role("button", name="Use configured settings").click()
    await page.locator("#confirm-accept").click()
    await expect(page.locator("#admission-status")).to_contain_text("Using the configured")
    assert saved[-1] == {"settings": None}


async def test_slots_select_follows_slot_limits_and_is_sent_with_the_load(
    browser_page, live_gateway
):
    page = browser_page
    api = await mocked_dashboard(page, live_gateway[0])
    api.engines[0]["models"].append(
        {
            "id": "slotted",
            "context": 4096,
            "chat_slots": 1,
            "enabled": True,
            "context_limits": {
                "min": 512,
                "max": 8192,
                "presets": [4096, 8192],
                "adjustable": True,
            },
            "slot_limits": {"min": 1, "max": 4, "presets": [1, 2, 4], "adjustable": True},
            "reasoning_modes": ["auto"],
            "reasoning_change": "fixed",
        }
    )
    gib = 1024**3
    api.footprints = {
        "records": [],
        "loaded": None,
        "memory": {"total_bytes": 100 * gib, "available_bytes": 70 * gib},
        "compatibility": [
            {
                "engine": "one",
                "model": "slotted",
                "context": 8192,
                "slots": 1,
                "calibrated": True,
                "source": "measured",
                "needs_bytes": 30 * gib,
                "fits_with_loaded_services": None,
                "can_calibrate_slots": True,
                "by_slots": {"1": [{"context": 4096, "needs_bytes": 28 * gib}]},
                "fit": {
                    "a": 20 * gib,
                    "k": 2 * gib / 1024,
                    "margin": 2 * gib,
                    "points": 2,
                    "budget": 58 * gib,
                },
            }
        ],
    }
    await login(page)
    slots = page.locator("#slots")
    # Fixed profiles show the count and omit it from the load request.
    await page.locator("#model").select_option("fixture")
    await expect(page.locator("#slots-field")).to_be_visible()
    await expect(slots).to_be_disabled()
    await expect(page.locator("#slot-preview")).to_contain_text("fixed session count")
    await page.get_by_role("button", name="Load model", exact=True).click()
    await expect(page.locator("#notice")).to_have_text("Lifecycle action completed.")
    assert "slots" not in [r for r in api.requests if r[1] == "model"][-1][2]
    # The full range is shown, including the count omitted from presets.
    await page.locator("#model").select_option("slotted")
    await expect(page.locator("#slots-field")).to_be_visible()
    assert await slots.locator("option").evaluate_all("o => o.map(x => x.value)") == [
        "1",
        "2",
        "3",
        "4",
    ]
    await expect(slots).to_have_value("1")
    await expect(page.locator("#model-footprint")).to_have_text("28.0 GiB · measured")
    four = slots.locator("option[value='4']")
    await expect(four).to_be_enabled()
    await page.locator("#context").select_option("8192")
    await expect(four).to_be_disabled()
    await expect(four).to_have_text("4 slots: needs ~86.0 GiB, budget 58.0 GiB")
    await page.locator("#context").select_option("custom")
    await page.locator("#custom-context").fill("4096")
    await expect(four).to_be_enabled()
    await slots.select_option("4")
    await expect(page.locator("#slot-preview")).to_contain_text("4 ×")
    await page.locator("#custom-context").fill("8192")
    await expect(page.locator("#slot-preview")).to_contain_text("Choose an available")
    await page.get_by_role("button", name="Load model", exact=True).click()
    await expect(page.locator("#notice")).to_contain_text("Choose an available")
    await page.locator("#custom-context").fill("4096")
    await expect(slots).to_have_value("4")
    await expect(page.locator("#model-footprint")).to_have_text(
        "54.0 GiB · estimated from 2 measurements"
    )
    await expect(page.get_by_role("button", name="Calibrate slots for one/slotted")).to_be_enabled()
    await page.get_by_role("button", name="Load model", exact=True).click()
    await expect(page.locator("#notice")).to_have_text("Lifecycle action completed.")
    sent = [r for r in api.requests if r[1] == "model"][-1][2]
    assert sent["slots"] == 4 and sent["model"] == "slotted"
    # the active settings line shows the selected count
    api.state.update(
        loaded_model="slotted", active_settings={"context": 8192, "reasoning": "auto", "slots": 4}
    )
    await page.evaluate("poll()")
    await expect(page.locator("#active-settings")).to_contain_text("Selected slots: 4")


async def test_python_and_dashboard_use_the_same_slot_fit_cases(browser_page, live_gateway):
    from gateway.slot_fit import fit_slots, slot_choice

    page = browser_page
    await page.goto(live_gateway[0])
    cases = json.loads((ROOT / "tests" / "fixtures" / "slot_fit_cases.json").read_text())
    for case in cases:
        records = case["by_slots"]
        fit = fit_slots(records, case["fit"]["budget"], case["floor"])
        assert fit == case["fit"]
        for context in case["contexts"]:
            expected = [
                slot_choice(records, fit, case["default"], int(count), context) for count in records
            ]
            actual = await page.evaluate(
                """({by_slots, fit, default: defaultSlots, context}) => Object.keys(by_slots)
                    .map(count => slotChoice(by_slots, fit, defaultSlots, Number(count), context))""",
                {**case, "context": context},
            )
            assert actual == expected


async def test_decision_context_survives_poll_and_controls_load(browser_page, live_gateway):
    page = browser_page
    api = await mocked_dashboard(page, live_gateway[0])
    info = {
        "default_context": 4096,
        "by_context": {
            "4096": {"eligible": False, "reason": "over_budget", "needs_bytes": 2**31},
            "2048": {"eligible": True, "reason": "ok", "needs_bytes": 2**30},
        },
    }

    async def services(route):
        await route.fulfill(
            json={
                "decisions": {
                    "enabled": True,
                    "models": ["demo"],
                    "footprints": {"demo": info},
                    "desired_model": "demo",
                    "context": 2048,
                    "suspended_reason": "over_budget",
                }
            }
        )

    await page.route("**/api/services", services)
    await login(page)
    await expect(page.get_by_label("Decisions model")).to_have_value("demo")
    context = page.get_by_label("Decision context")
    load = page.locator("#aux-decisions").get_by_role("button", name="Load", exact=True)
    await expect(context).to_have_value("2048")
    await page.set_viewport_size({"width": 650, "height": 800})
    columns = await page.locator("#aux-decisions .controls").evaluate(
        "el => getComputedStyle(el).gridTemplateColumns.split(' ').length"
    )
    assert columns == 3
    await context.select_option("4096")
    await page.evaluate("poll()")
    await expect(context).to_have_value("4096")
    await expect(load).to_be_disabled()
    await context.select_option("2048")
    await page.evaluate("poll()")
    await expect(context).to_have_value("2048")
    await expect(load).to_be_enabled()
    async with page.expect_response("**/api/services/decisions/load"):
        await load.click()
    assert [r[2] for r in api.requests if r[1] == "services/decisions/load"] == [
        {"model": "demo", "context": 2048}
    ]
