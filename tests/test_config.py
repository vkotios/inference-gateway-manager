import importlib.util

import pytest


@pytest.mark.parametrize(
    "origins",
    [
        "https://example.lan",
        None,
        [None],
        ["*"],
        ["https://*.example.lan"],
        ["ftp://example.lan"],
        ["https://example.lan/"],
        ["https://example.lan/path"],
        ["https://example.lan?"],
        ["https://example.lan#"],
        ["https://user:pass@example.lan"],
        ["https://example.lan:bad"],
        ["https://example.lan:65536"],
        ["https://example.lan:0"],
        ["https://example.lan:"],
        ["https://"],
        ["https://bad host"],
        [" https://example.lan"],
        ["https://example.lan\n"],
        ["https://example.lan\\evil"],
    ],
)
def test_invalid_origins_are_rejected_at_config_load(origins):
    from gateway.config import validate

    with pytest.raises(ValueError, match="allowed_origins"):
        validate({"engines": {"one": {"models": {}}}, "allowed_origins": origins})


@pytest.mark.parametrize(
    "origins",
    [
        [],
        ["https://example.lan"],
        ["http://127.0.0.1:9000"],
        ["https://[::1]:9443", "http://localhost"],
    ],
)
def test_exact_http_origins_are_preserved(origins):
    from gateway.config import validate

    config = {"engines": {"one": {"models": {}}}, "allowed_origins": origins}
    assert validate(config)["allowed_origins"] == origins


def test_config_rejects_public_backend_and_empty_process_matcher():
    assert importlib.util.find_spec("gateway.config") is not None, (
        "Configuration validation missing"
    )
    from gateway.config import validate

    good = {
        "host": "127.0.0.1",
        "port": 9000,
        "native_matchers": [{"exe": "fixture"}],
        "engines": {
            "fixture": {
                "models": {
                    "fixture": {
                        "argv": ["fixture"],
                        "base_url": "http://127.0.0.1:9001",
                        "context": 4096,
                    }
                }
            }
        },
    }
    assert validate(good) == good
    good["engines"]["fixture"]["models"]["fixture"]["base_url"] = "https://external.example"
    with pytest.raises(ValueError, match="loopback"):
        validate(good)
    good["engines"]["fixture"]["models"]["fixture"]["base_url"] = "http://127.0.0.1:9001"
    good["native_matchers"] = [{}]
    with pytest.raises(ValueError, match="matcher"):
        validate(good)


@pytest.mark.parametrize("value", [True, "guessed", {}, [], 1])
def test_native_generation_metrics_provider_is_explicit(value):
    from gateway.config import validate_runtime

    spec = {"argv": ["fixture"], "base_url": "http://127.0.0.1:8011", "generation_metrics": value}
    with pytest.raises(ValueError, match="generation_metrics"):
        validate_runtime(spec)


def test_lucebox_generation_metrics_provider_is_accepted():
    from gateway.config import validate_runtime

    validate_runtime(
        {"argv": ["fixture"], "base_url": "http://127.0.0.1:8011", "generation_metrics": "lucebox"}
    )


def test_admission_blocks_are_validated_at_config_load():
    from gateway.config import validate

    spec = {"argv": ["fixture"], "base_url": "http://127.0.0.1:9001", "chat_slots": 3}
    config = {"engines": {"one": {"models": {"fixture": spec}}}}
    spec["admission"] = {
        "mode": "auto",
        "reservedInteractive": {
            "default": 0,
            "timezone": "Europe/Athens",
            "windows": [{"days": ["mon"], "start": "08:00", "end": "20:00", "reserved": 1}],
        },
        "maxQueue": 16,
    }
    config["admission"] = {"batchTimeoutS": 600}
    assert validate(config) == config
    config["engines"]["one"]["admission"] = {"maxQueue": -1}
    with pytest.raises(ValueError, match="maxQueue"):
        validate(config)
    del config["engines"]["one"]["admission"]
    spec["admission"] = {"maxQueue": -1}
    with pytest.raises(ValueError, match="maxQueue"):
        validate(config)
    spec["admission"] = {"bogus": 1}
    with pytest.raises(ValueError, match="Unknown admission setting"):
        validate(config)
    del spec["admission"]
    config["admission"] = {"mode": "turbo"}
    with pytest.raises(ValueError, match="mode"):
        validate(config)


@pytest.mark.parametrize(("probe", "value"), [("slots", "false"), ("gateway_only", True)])
def test_invalid_pooled_probe(probe, value):
    from gateway.config import validate_runtime

    with pytest.raises(ValueError, match="pooled_slot_probe"):
        validate_runtime(
            {
                "argv": ["fixture"],
                "base_url": "http://127.0.0.1:9001",
                "probe": probe,
                "pooled_slot_probe": value,
            }
        )
