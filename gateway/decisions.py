"""Private, single-model System One servers. Only administrators specify executable paths."""

import asyncio
import os
import socket
from pathlib import Path

import httpx
import psutil
from fastapi import HTTPException

from . import aux_llama


def validate(spec):
    if spec.get("backend") not in ("gufo_decision", "llama_server"):
        raise ValueError("Unknown decision backend")
    if spec.get("plane") not in ("gpu", "cpu") or (
        spec["backend"] == "gufo_decision" and spec["plane"] != "gpu"
    ):
        raise ValueError("Invalid decision plane")
    if not isinstance(spec.get("runner"), str) or not Path(spec["runner"]).is_absolute():
        raise ValueError("Decision runner must be absolute")
    if not isinstance(spec.get("upstream_model"), str) or not spec["upstream_model"].strip():
        raise ValueError("Missing decision model ID")
    if not {"load_bytes", "request_bytes"} <= spec.keys():
        raise ValueError("Decision workers require memory budgets")
    for key, default, low, high in [("context", 0, 128, 131072), ("max_options", 10, 2, 255)]:
        value = spec.get(key, default)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"Invalid decision {key}")

    choices = spec.get("context_options", [])
    if not isinstance(choices, list):
        raise ValueError("Invalid decision context options")
    seen = {spec["context"]}
    for option in choices:
        if not isinstance(option, dict) or set(option) != {
            "context",
            "load_bytes",
            "request_bytes",
        }:
            raise ValueError("Each decision context needs load and request budgets")
        n = option["context"]
        if type(n) is not int or not 128 <= n <= 131072 or n in seen:
            raise ValueError("Invalid or duplicate decision context")
        if any(
            type(option[k]) is not int or option[k] <= 0 for k in ("load_bytes", "request_bytes")
        ):
            raise ValueError("Invalid decision context budget")
        seen.add(n)


def profiles(spec):
    """Resolve only administrator-approved contexts and memory floors."""
    return {
        spec["context"]: spec,
        **{row["context"]: {**spec, **row} for row in spec.get("context_options", [])},
    }


def capabilities(spec):
    return {
        "plane": spec["plane"],
        "max_context": spec["context"],
        "modalities": ["text"],
        "max_options": spec.get("max_options", 10),
        "question_types": ["noul", "choice", "score"],
    }


def launch(service, spec):
    if spec["backend"] == "gufo_decision":
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            service.port = sock.getsockname()[1]
        return [
            spec["runner"],
            "serve",
            "decision",
            "--model",
            spec["path"],
            "--context",
            str(spec["context"]),
            "--host",
            "127.0.0.1",
            "--port",
            str(service.port),
            "--decider-mode",
            "isolated",
        ]
    args = [
        spec["runner"],
        "-m",
        spec["path"],
        "--alias",
        spec["upstream_model"],
        "--host",
        str(Path(service.llama_directory.name) / "llama.sock"),
        "-c",
        str(spec["context"]),
        "--batch-size",
        str(spec["context"]),
        "--ubatch-size",
        str(spec["context"]),
        "--parallel",
        "1",
        "--threads",
        str(spec.get("threads", 4)),
        "--jinja",
        "--cache-ram",
        "0",
        "--fit",
        "off",
    ]
    return args + (
        ["--device", "none", "--gpu-layers", "0"]
        if spec["plane"] == "cpu"
        else ["--gpu-layers", "all"]
    )


def client(service):
    if service.port is None:
        return aux_llama.client(service.llama_directory.name)
    # Never send a payload to a competing listener after a port race.
    try:
        root = psutil.Process(service.process.pid)
        for proc in [root, *root.children(recursive=True)]:
            if os.getsid(proc.pid) == root.pid and any(
                c.status == "LISTEN" and c.laddr == ("127.0.0.1", service.port)
                for c in proc.net_connections(kind="tcp")
            ):
                return httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{service.port}", trust_env=False, timeout=None
                )
    except (psutil.Error, OSError):
        pass
    raise OSError("Decision listener unavailable")


def normalize(body, model, spec):
    if (
        not isinstance(body, dict)
        or set(body) - {"model", "state", "questions"}
        or "state" not in body
    ):
        raise HTTPException(422, "Expected text or JSON state and questions")
    if body.get("model") not in (model, "decision-active"):
        raise HTTPException(409, "Select the active decision model")
    questions = body.get("questions")
    if not isinstance(questions, dict) or not 1 <= len(questions) <= 32:
        raise HTTPException(422, "Expected 1 to 32 questions")
    for name, q in questions.items():
        if (
            not name
            or not isinstance(q, dict)
            or set(q) - {"type", "instructions", "criteria"}
            or not isinstance(q.get("instructions"), str)
            or not q["instructions"].strip()
        ):
            raise HTTPException(422, "Invalid decision question")
        kind = q.get("type")
        if kind == "noul" and "criteria" not in q:
            continue
        criteria = q.get("criteria")
        if not (
            (kind == "choice" and isinstance(criteria, dict) and all(criteria))
            or (kind == "score" and isinstance(criteria, list))
        ) or not 2 <= len(criteria) <= spec.get("max_options", 10):
            raise HTTPException(422, "Unsupported decision criteria")
        values = criteria.values() if kind == "choice" else criteria
        if any(not isinstance(v, str) and not (kind == "choice" and v is None) for v in values):
            raise HTTPException(422, "Invalid decision options")
    return {**body, "model": spec["upstream_model"]}


async def evaluate(service, payload):
    try:
        async with client(service) as http:
            response = await http.post("/v1/systemone", json=payload, timeout=None)
        if response.status_code in (400, 413, 422):
            raise HTTPException(422, "Decision backend rejected the request")
        response.raise_for_status()
        result = response.json()
        if (
            not isinstance(result, dict)
            or "error" in result
            or not isinstance(result.get("answers"), dict)
            or result["answers"].keys() != payload["questions"].keys()
        ):
            raise ValueError("Missing decision answers")
        for key, answer in result["answers"].items():
            question = payload["questions"][key]
            if not isinstance(answer, dict) or answer.get("type") != question["type"]:
                raise ValueError("Unexpected answer type")
            if question["type"] == "noul":
                probabilities = [answer.get("noul")]
            else:
                values = answer.get("probabilities")
                if not isinstance(values, dict) or len(values) != len(question["criteria"]):
                    raise ValueError("Invalid probability map")
                if question["type"] == "choice" and (
                    values.keys() != question["criteria"].keys()
                    or answer.get("choice") not in values
                ):
                    raise ValueError("Unexpected choice")
                if question["type"] == "score" and values.keys() != {
                    str(i) for i in range(len(values))
                }:
                    raise ValueError("Unexpected score labels")
                probabilities = values.values()
            if any(type(p) not in (int, float) or not 0 <= p <= 1 for p in probabilities):
                raise ValueError("Invalid probability")
        return result
    except httpx.HTTPError as exc:
        raise OSError("Decision transport failed") from exc


async def ready(service, spec):
    async with asyncio.timeout(180):
        while service.process.returncode is None:
            try:
                async with client(service) as http:
                    response = await http.get("/ready" if service.port else "/health", timeout=2)
                if response.is_success:
                    break
            except (OSError, httpx.HTTPError):
                pass
            await asyncio.sleep(0.2)
        else:
            raise ValueError("Decision worker exited")
        try:
            await evaluate(
                service,
                {
                    "model": spec["upstream_model"],
                    "state": "The sky is blue.",
                    "questions": {"sky": {"type": "noul", "instructions": "Is the sky blue?"}},
                },
            )
        except HTTPException as exc:
            raise ValueError("Decision probe failed") from exc
