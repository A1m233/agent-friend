import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from agent_bridge.model_connections.catalog import connection_model_catalog
from agent_bridge.model_connections.runtime import ConnectionRuntime
from llm_providers.connections import model_reference
from llm_providers.errors import LLMModelUnavailableError

from llm_providers import LLMClient, default_model_runtime_config, get_model_capabilities
from runtime_config import DesktopSettingsReader, EnvSource


@pytest.fixture(autouse=True)
def _isolate_health_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))


def fixture(tmp_path: Path) -> tuple[ConnectionRuntime, dict[str, Any], str]:
    identity, revision, model = (str(UUID(int=i)) for i in (1, 2, 3))
    config = {
        "revision": 1,
        "connections": [
            {
                "id": identity,
                "name": "Custom",
                "baseUrl": "https://one.example/v1",
                "protocol": "responses",
                "credentialRevision": revision,
                "models": [{"id": model, "name": "same", "contextWindow": 8192}],
            }
        ],
    }
    reader = DesktopSettingsReader(tmp_path / "settings.json")
    reader.path.write_text(json.dumps({"modelConnections": config}), encoding="utf-8")
    source = EnvSource({f"CUSTOM_LLM_{identity}_{revision}_API_KEY": "fixture"})
    return ConnectionRuntime(source, reader), config, model_reference(identity, model)


def test_transport_health_shared_until_target_replaced(tmp_path: Path) -> None:
    runtime, config, reference = fixture(tmp_path)
    selection = default_model_runtime_config(reference)
    with runtime.bind(selection) as first, runtime.bind(selection) as second:
        assert isinstance(first, LLMClient) and isinstance(second, LLMClient)
        route = first.spec.responses
        assert route and route.transport == "auto" and route.transport_key
        assert second.spec.responses
        assert route.health is second.spec.responses.health is runtime.transport_health
        key = route.transport_key
        attempt = runtime.transport_health.acquire(key)
        assert attempt
        attempt.failure(unsupported=True)
    assert ConnectionRuntime(runtime.source, runtime.reader).transport_health.acquire(key) is None
    token = runtime.prepare([])
    config["connections"][0]["baseUrl"] = "https://new.example/v1"
    config["revision"] += 1
    runtime.reader.path.write_text(json.dumps({"modelConnections": config}), encoding="utf-8")
    runtime.finish(token)
    with runtime.bind(selection) as new:
        assert isinstance(new, LLMClient) and new.spec.responses
        assert new.spec.responses.transport_key != key
    assert ConnectionRuntime(runtime.source, runtime.reader).transport_health.acquire(key)


def test_execution_keeps_old_endpoint_while_next_execution_reads_edit(tmp_path: Path) -> None:
    runtime, config, reference = fixture(tmp_path)
    selection = default_model_runtime_config(reference)
    preview = runtime.model(lambda: selection)
    assert get_model_capabilities(preview).assistant_message_phase == "unverified"
    with runtime.bind(selection) as old:
        assert isinstance(old, LLMClient)
        token = runtime.prepare([])
        config["connections"][0]["baseUrl"] = "https://two.example/v1"
        config["connections"][0]["protocol"] = "chat_completions"
        runtime.reader.path.write_text(json.dumps({"modelConnections": config}), encoding="utf-8")
        with pytest.raises(LLMModelUnavailableError), runtime.bind(selection):
            pytest.fail("Admission must be blocked while publication is pending")
        runtime.finish(token)
        with runtime.bind(selection) as new:
            assert isinstance(new, LLMClient)
            assert new.spec.api_base == "https://two.example/v1"
            assert old.spec.api_base == "https://one.example/v1"
            assert old.capabilities.assistant_message_phase == "unverified"
            assert new.capabilities.assistant_message_phase == "unavailable"
            assert get_model_capabilities(preview).assistant_message_phase == "unavailable"


def test_public_catalog_reads_latest_saved_connections(tmp_path: Path) -> None:
    runtime, config, reference = fixture(tmp_path)
    catalog = connection_model_catalog(runtime)
    custom = next(p for p in catalog["providers"] if p["id"] == "custom")
    assert custom["models"][0]["id"] == reference
    assert custom["models"][0]["label"] == "Custom · same"
    assert "fixture" not in json.dumps(catalog)
    config["connections"][0]["name"] = "Renamed"
    runtime.reader.path.write_text(json.dumps({"modelConnections": config}), encoding="utf-8")
    custom = next(p for p in connection_model_catalog(runtime)["providers"] if p["id"] == "custom")
    assert custom["models"][0]["label"] == "Renamed · same"
    config["connections"] = []
    runtime.reader.path.write_text(json.dumps({"modelConnections": config}), encoding="utf-8")
    assert connection_model_catalog(runtime) == connection_model_catalog(None)


def test_delete_waits_for_bound_execution_and_errors_release_lease(tmp_path: Path) -> None:
    runtime, config, reference = fixture(tmp_path)
    with pytest.raises(RuntimeError), runtime.bind(default_model_runtime_config(reference)):
        with pytest.raises(ValueError, match="connection_in_use"):
            runtime.prepare([config["connections"][0]["id"]])
        raise RuntimeError("cancel fixture")
    token = runtime.prepare([config["connections"][0]["id"]])
    runtime.reader.path.write_text(
        json.dumps({"modelConnections": {"revision": 2, "connections": []}}), encoding="utf-8"
    )
    runtime.finish(token)
    with (
        pytest.raises(LLMModelUnavailableError),
        runtime.bind(default_model_runtime_config(reference)),
    ):
        pytest.fail("Deleted reference must not fall back to a builtin provider")
    # Historical identity remains structurally readable after removal.
    assert default_model_runtime_config(reference).model_id == reference


def test_invalid_committed_configuration_keeps_admission_blocked(tmp_path: Path) -> None:
    runtime, config, reference = fixture(tmp_path)
    token = runtime.prepare([])
    runtime.reader.path.write_text('{"modelConnections": {"revision": "bad"}}', encoding="utf-8")
    with pytest.raises(ValueError):
        runtime.finish(token)
    with (
        pytest.raises(LLMModelUnavailableError),
        runtime.bind(default_model_runtime_config(reference)),
    ):
        pytest.fail("Invalid configuration cannot execute")
    runtime.reader.path.write_text(json.dumps({"modelConnections": config}), encoding="utf-8")
    runtime.finish(token)


def test_model_client_failure_releases_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, config, reference = fixture(tmp_path)

    def fail(_spec: object) -> None:
        raise ImportError("transport unavailable")

    monkeypatch.setattr("llm_providers.LLMClient", fail)
    with (
        pytest.raises(ImportError, match="transport unavailable"),
        runtime.bind(default_model_runtime_config(reference)),
    ):
        pytest.fail("A broken client must not be handed to the caller")
    runtime.finish(runtime.prepare([config["connections"][0]["id"]]))


def test_owner_routes_validate_defaults_and_recover_lost_prepare_response(tmp_path: Path) -> None:
    from typing import cast

    from agent_bridge.assembly import BridgeRuntime
    from agent_bridge.lifecycle import BridgeLifecycleController
    from agent_bridge.model_connections.routes import register_routes
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    runtime, _config, reference = fixture(tmp_path)
    app = FastAPI()
    register_routes(
        app, BridgeLifecycleController(cast(BridgeRuntime, None), token="owner"), runtime
    )
    client = TestClient(app)
    url = "/internal/model-connections/prepare"
    body = {
        "operationId": "0123456789abcdef",
        "modelConnections": {"revision": 2, "connections": []},
        "chatModel": {"provider": "custom", "model": reference},
        "memoryModel": {"provider": "deepseek", "model": "deepseek/deepseek-flash"},
    }
    assert client.post(url, json=body).status_code == 401
    headers = {"x-agent-friend-lifecycle-token": "owner"}
    assert client.post(url, json=body, headers=headers).status_code == 400
    body["chatModel"] = body["memoryModel"]
    with runtime.bind(default_model_runtime_config(reference)):
        response = client.post(url, json=body, headers=headers)
        assert response.json()["detail"]["code"] == "connection_in_use"
    first = client.post(url, json=body, headers=headers)
    assert first.status_code == 200
    assert client.post(url, json=body, headers=headers).json() == first.json()
    # No publication simulates failed keyring/settings write. Finish resumes the old config.
    finish = "/internal/model-connections/finish"
    assert client.post(finish, json=first.json(), headers=headers).status_code == 200
    assert client.post(finish, json=first.json(), headers=headers).status_code == 200
    with runtime.bind(default_model_runtime_config(reference)):
        pass
    # A new bridge after restart resolves the same committed identity.
    restarted = ConnectionRuntime(runtime.source, runtime.reader)
    assert reference in restarted.directory().models


def test_removed_custom_reference_survives_session_storage(tmp_path: Path) -> None:
    from agent import JsonlSessionStore, Session

    runtime, _config, reference = fixture(tmp_path)
    store = JsonlSessionStore(tmp_path / "sessions")
    session = Session.new(title="fixture", persona="default", model=reference)
    store.create(session)
    runtime.reader.path.write_text(
        json.dumps({"modelConnections": {"revision": 2, "connections": []}}), encoding="utf-8"
    )
    loaded = store.load(session.session_id)
    assert loaded.current_model == reference


def test_draft_discovery_uses_unsaved_address_key_and_never_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx
    from agent_bridge.model_connections.inspection import inspect_draft

    runtime, _config, _reference = fixture(tmp_path)
    before = runtime.reader.path.read_bytes()
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"data": [{"id": "private", "context_length": 12345}]})

    class Client(httpx.Client):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "Client", Client)
    result = inspect_draft(
        {
            "mode": "discover",
            "baseUrl": "https://new.example/v1",
            "protocol": "responses",
            "apiKey": "draft-secret",
        },
        runtime,
    )
    assert str(requests[0].url) == "https://new.example/v1/models"
    assert requests[0].headers["authorization"] == "Bearer draft-secret"
    assert result["models"][0]["contextWindow"] == 12345
    assert "draft-secret" not in json.dumps(result)
    assert runtime.reader.path.read_bytes() == before


@pytest.mark.parametrize(
    "protocol,transport,reported,expected",
    [
        ("responses", None, "ws_incremental", "ws_incremental"),
        ("responses", "auto", "ws_full", "ws_full"),
        ("responses", "auto", "http_fallback", "http_fallback"),
        ("responses", "auto", None, "unverified"),
        ("responses", "http", None, "http"),
        ("chat_completions", None, None, None),
    ],
)
def test_draft_probe_without_context_runs_bounded_generation_and_tool_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    protocol: str,
    transport: str | None,
    reported: str | None,
    expected: str | None,
) -> None:
    from types import SimpleNamespace

    from agent_bridge.model_connections import inspection
    from llm_providers.stream_events import LLMResponseDiagnostics

    from llm_providers import LLMTurnDone, ModelRequest, ProviderAssistantTurn, ProviderToolCall

    runtime, _config, _reference = fixture(tmp_path)
    before = runtime.reader.path.read_bytes()
    calls: list[ModelRequest] = []
    automatic = protocol == "responses" and transport != "http"

    class Client:
        def __init__(self, spec: Any, **kwargs: Any) -> None:
            if protocol == "responses":
                assert spec.responses.model == "unknown-model"
                assert spec.responses.assistant_message_phase == "unverified"
                assert spec.responses.transport == (transport or "auto")
                if automatic:
                    assert (
                        spec.responses.health
                        and spec.responses.health is not runtime.transport_health
                    )
            else:
                assert spec.responses is None
            assert spec.api_key == "draft-secret"
            assert spec.defaults["timeout"] == 25
            assert spec.timeout_is_default is False
            assert kwargs == {"network_retries": 0, "engine_overload_retries": 0}

        def generate(self, request: ModelRequest) -> Any:
            assert not automatic or not calls
            calls.append(request)
            return SimpleNamespace(text="OK" if len(calls) == 1 else "connection-ok-121")

        def stream(self, request: ModelRequest) -> Any:
            calls.append(request)
            if len(calls) == 3:
                assert automatic
                yield LLMTurnDone(
                    "end_turn",
                    assistant_turn=ProviderAssistantTurn("connection-ok-121"),
                    diagnostics=LLMResponseDiagnostics(transport_mode=reported),
                )
                return
            yield LLMTurnDone(
                "tool_use",
                assistant_turn=ProviderAssistantTurn(
                    None, (ProviderToolCall(0, "call-1", "connection_check", "{}"),)
                ),
            )

    monkeypatch.setattr("llm_providers.LLMClient", Client)
    result = inspection.inspect_draft(
        {
            "mode": "probe",
            "baseUrl": "https://new.example/v1",
            "protocol": protocol,
            **({"responsesTransport": transport} if transport else {}),
            "apiKey": "draft-secret",
            "model": "unknown-model",
        },
        runtime,
    )
    assert result["generation"]["status"] == result["tools"]["status"] == "passed"
    assert result["metadata"]["contextWindow"] is None
    assert len(calls) == 3 and all(not call.control.allow_retries for call in calls)
    assert calls[0].control.deadline_monotonic is not None
    assert len({call.control.deadline_monotonic for call in calls}) == 1
    assert calls[0].control.responses_run is None
    assert (calls[1].control.responses_run is not None) == automatic
    assert calls[1].control.responses_run is calls[2].control.responses_run
    assert len(calls[1].messages) == 1
    assert calls[-1].messages[-1]["tool_call_id"] == "call-1"
    assert result.get("transport") == expected
    assert runtime.reader.path.read_bytes() == before


@pytest.mark.parametrize(
    "draft,mode,edit_during_test,clears",
    [
        ({}, "ws_incremental", False, True),
        ({}, "ws_full", False, True),
        ({}, "http_fallback", False, False),
        ({}, "unverified", False, False),
        ({"responsesTransport": "http"}, "http", False, False),
        ({"revision": 0}, "ws_incremental", False, False),
        ({"revision": True}, "ws_incremental", False, False),
        ({"credentialRevision": str(UUID(int=7))}, "ws_incremental", False, False),
        ({"apiKey": "other-secret"}, "ws_incremental", False, False),
        ({"baseUrl": "https://other.example"}, "ws_incremental", False, False),
        ({"modelId": str(UUID(int=9))}, "ws_incremental", False, False),
        ({"model": "changed"}, "ws_incremental", False, False),
        ({}, "ws_incremental", True, False),
    ],
)
def test_manual_retest_clears_fallback_only_for_unchanged_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    draft: dict[str, Any],
    mode: str,
    edit_during_test: bool,
    clears: bool,
) -> None:
    from agent_bridge.model_connections import inspection

    runtime, config, _reference = fixture(tmp_path)
    target = runtime.directory().connections[config["connections"][0]["id"]]
    attempt = runtime.transport_health.acquire(target.transport_key)
    assert attempt
    attempt.failure(unsupported=True)
    assert runtime.transport_health.acquire(target.transport_key) is None

    def fake_probe(_connection: Any, api_key: str) -> dict[str, Any]:
        assert api_key == draft.get("apiKey", "fixture")
        if edit_during_test:
            token = runtime.prepare([])
            config["revision"] += 1
            runtime.reader.path.write_text(
                json.dumps({"modelConnections": config}), encoding="utf-8"
            )
            runtime.finish(token)
        return {"transport": mode}

    monkeypatch.setattr(inspection, "probe", fake_probe)
    result = inspection.inspect_draft(
        {
            "mode": "probe",
            "baseUrl": target.base_url,
            "connectionId": target.id,
            "protocol": target.protocol,
            "credentialRevision": target.credential_revision,
            "responsesTransport": "auto",
            "model": target.models[0].name,
            "modelId": target.models[0].id,
            "revision": config["revision"],
            **draft,
        },
        runtime,
    )
    assert result["transport"] == mode
    restarted = ConnectionRuntime(runtime.source, runtime.reader)
    assert (restarted.transport_health.acquire(target.transport_key) is not None) == clears


def test_probe_auth_failure_is_redacted_and_skips_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_bridge.model_connections import inspection
    from llm_providers.errors import LLMAuthError

    runtime, _config, _reference = fixture(tmp_path)
    calls = []

    class Client:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def generate(self, request: Any) -> Any:
            calls.append(request)
            raise LLMAuthError("draft-secret in upstream message")

        def stream(self, request: Any) -> Any:
            pytest.fail("must not probe tools after auth failure")

    monkeypatch.setattr("llm_providers.LLMClient", Client)
    result = inspection.inspect_draft(
        {
            "mode": "probe",
            "baseUrl": "https://new.example/v1",
            "protocol": "responses",
            "apiKey": "draft-secret",
            "model": "unknown-model",
        },
        runtime,
    )
    assert result["generation"] == {"status": "failed", "code": "authentication_failed"}
    assert result["tools"]["status"] == "skipped"
    assert result["transport"] == "unverified"
    assert len(calls) == 1 and "draft-secret" not in json.dumps(result)


def test_connection_edit_can_preserve_but_not_select_removed_default(tmp_path: Path) -> None:
    from typing import cast

    from agent_bridge.assembly import BridgeRuntime
    from agent_bridge.lifecycle import BridgeLifecycleController
    from agent_bridge.model_connections.routes import register_routes
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    runtime, config, _ref = fixture(tmp_path)
    old = {"provider": "deepseek", "model": "deepseek/deepseek-v4-flash"}
    runtime.reader.path.write_text(
        json.dumps(
            {
                "modelConnections": config,
                "chatModel": old,
                "memoryModel": old,
            }
        ),
        encoding="utf-8",
    )
    app = FastAPI()
    register_routes(
        app, BridgeLifecycleController(cast(BridgeRuntime, None), token="owner"), runtime
    )
    client = TestClient(app)
    headers = {"x-agent-friend-lifecycle-token": "owner"}
    body = {
        "operationId": "0123456789abcdef",
        "modelConnections": config,
        "chatModel": old,
        "memoryModel": old,
    }
    before = runtime.reader.path.read_bytes()
    result = client.post("/internal/model-connections/prepare", json=body, headers=headers)
    assert result.status_code == 200
    runtime.finish(result.json()["operationId"])
    assert runtime.reader.path.read_bytes() == before
    body["memoryModel"] = {"provider": "deepseek", "model": "deepseek/deepseek-v4-flash-vision-exp"}
    assert (
        client.post("/internal/model-connections/prepare", json=body, headers=headers).status_code
        == 400
    )
