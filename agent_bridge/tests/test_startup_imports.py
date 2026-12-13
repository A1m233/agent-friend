"""Run startup probes in clean interpreters so a previous import cannot mask a regression."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

import pytest


def test_chat_startup_defers_optional_tool_dependencies(tmp_path: Path) -> None:
    # The parent pytest process already imports these SDKs in other test modules.
    probe = dedent(
        """
        import socket
        import sys
        from concurrent.futures import ThreadPoolExecutor

        def offline(*args, **kwargs):
            raise OSError("offline startup test")

        socket.socket.connect = offline
        from agent_bridge.__main__ import main
        from agent.tools.builtin.social_platforms.connectors.bilibili import BilibiliSdkApi
        from agent.tools.builtin.social_platforms.connectors.bilibili_social import BilibiliSocialApi
        from agent.tools.builtin.social_platforms.connectors.xiaohongshu import OfficialMcpTransport
        from agent.tools.builtin.web_fetch.html import extract_static_html
        from agent.tools.builtin.web_fetch.pdf import extract_pdf_text

        api = BilibiliSdkApi()
        social = BilibiliSocialApi(api)
        transport = OfficialMcpTransport()
        assert not api.authenticated
        loaded = {"trafilatura", "pypdf", "bilibili_api", "mcp"}.intersection(sys.modules)
        assert not loaded, sorted(loaded)

        # The SDK must also work when first imported by a tool worker.
        with ThreadPoolExecutor(max_workers=1) as pool:
            credential, generation = pool.submit(api.credential_snapshot).result()
        assert not credential.has_sessdata()
        assert generation == 0
        assert api.credential_snapshot()[0] is credential
        assert social.identity() == {"state": "anonymous", "generation": 0}
        """
    )
    subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=tmp_path,
        env={
            **os.environ,
            "AGENT_FRIEND_DATA_DIR": str(tmp_path / "data"),
            "AGENT_FRIEND_LOG_DIR": str(tmp_path / "logs"),
            "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        },
        check=True,
        timeout=90,
    )


def _probe_environment(root: Path) -> dict[str, str]:
    retained = {
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "PATHEXT",
        "COMSPEC",
        "TEMP",
        "TMP",
        "PYTHONPATH",
        "LANG",
        "LC_ALL",
        "PYTHONIOENCODING",
    }
    return {
        **{key: value for key, value in os.environ.items() if key.upper() in retained},
        **{key: str(root) for key in ("HOME", "APPDATA", "LOCALAPPDATA", "USERPROFILE")},
        "AGENT_FRIEND_DATA_DIR": str(root / "data"),
        "AGENT_FRIEND_LOG_DIR": str(root / "logs"),
        "AGENT_FRIEND_CONFIG_MODE": "env-only",
        "AGENT_FRIEND_LIFECYCLE_TOKEN": "test",
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        "LITELLM_MODE": "PRODUCTION",
        "NO_PROXY": "localhost,127.0.0.1,::1",
    }


def test_bridge_serves_while_provider_sdk_imports(tmp_path: Path) -> None:
    probe = dedent(
        """
        import os
        import socket
        import sys
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from importlib.machinery import PathFinder
        from pathlib import Path
        from unittest.mock import patch

        def offline(event, args):
            if event == "socket.connect" and args[0].family in {socket.AF_INET, socket.AF_INET6}:
                if args[1][0] not in {"127.0.0.1", "::1"}:
                    raise OSError("offline startup test")

        # Windows asyncio uses a loopback socket pair for its internal pipe.
        sys.addaudithook(offline)
        from agent_bridge.__main__ import main
        from agent_bridge.app import create_app
        from agent_bridge.settings import BridgeSettings
        from fastapi.testclient import TestClient
        from llm_providers import LLMTextDelta, LLMTurnDone, ModelResponse
        from llm_providers import create_language_model
        from llm_providers import default_model_for_provider

        assert not {"litellm", "openai", "llm_providers.client"}.intersection(sys.modules)
        entered, release = threading.Event(), threading.Event()
        finished = threading.Event()
        calls = []

        def fake_stream(self, request):
            calls.append(request)
            yield LLMTextDelta(text="ok")
            yield LLMTurnDone(stop_reason="end_turn")

        class BlockFirstImport:
            def find_spec(self, fullname, path, target=None):
                if fullname != "llm_providers.client":
                    return None
                # Only hold the module lock, never the global finder lock.
                spec = PathFinder.find_spec(fullname, path)
                load = spec.loader.exec_module
                def delayed(module):
                    entered.set()
                    assert release.wait(20)
                    load(module)
                    # Replace only external calls before any waiting consumer can bind.
                    module.LLMClient.stream = fake_stream
                    module.LLMClient.generate = lambda *_: ModelResponse("offline response")
                spec.loader.exec_module = delayed
                return spec

        def sdk():
            from llm_providers import LLMClient
            return LLMClient

        sys.meta_path.insert(0, BlockFirstImport())
        app = create_app(settings=BridgeSettings(memory_enabled=False, im_enabled=False))
        assert entered.is_set() and "litellm" not in sys.modules
        runtime = app.state.lifecycle_controller.runtime
        assert runtime.first_party_skill_updater is not None
        runtime.session_request_service.add_terminal_listener(lambda *_: finished.set())
        with patch.object(runtime.first_party_skill_updater, "start"), TestClient(app) as http:
            with ThreadPoolExecutor(max_workers=2) as pool:
                try:
                    reads = [pool.submit(sdk) for _ in range(2)]
                    result = http.get("/internal/lifecycle/readiness", headers={
                        "X-Agent-Friend-Lifecycle-Token": "test"
                    })
                    assert result.status_code == 200 and result.json()["status"] == "ready"
                    assert http.get("/v1/models/catalog").status_code == 200
                    endpoint = "/ag-ui/input/targeted"
                    data = {
                        "thread_id": "target",
                        "run_id": "run",
                        "messages": [{"role": "user", "id": "first", "content": "offline input"}],
                        "context": [], "state": {}, "tools": [],
                        "forwarded_props": {"inputTarget": {"kind": "new"}},
                    }
                    ack = http.post(endpoint, json=data)
                    assert ack.status_code == 200
                    assert http.post(endpoint + "/receipt", json=data).json() == ack.json()
                    assert not calls
                    assert not any(item.done() for item in reads)
                finally:
                    release.set()
                from llm_providers import LLMClient, ResolvedModelLimits
                from llm_providers import client
                assert all(item.result(timeout=30) is LLMClient for item in reads)
                assert LLMClient is client.LLMClient and ResolvedModelLimits is client.ResolvedModelLimits
                model = create_language_model(provider_id="deepseek", api_key="test-only")
                assert type(model) is LLMClient
                assert finished.wait(10) and len(calls) == 1
                assert model.spec.product_model_id == default_model_for_provider("deepseek")
                assert Path.cwd() == Path(os.environ["AGENT_FRIEND_DATA_DIR"]).parent
                assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "True"
        """
    )
    subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=tmp_path,
        env={**_probe_environment(tmp_path), "DEEPSEEK_API_KEY": "test-key-local"},
        check=True,
        timeout=90,
    )


def test_missing_model_sdk_still_fails_during_import(tmp_path: Path) -> None:
    probe = dedent(
        """
        import sys

        for name in ("litellm", "openai"):
            sys.modules[name] = None
            try:
                import llm_providers
            except ModuleNotFoundError as error:
                assert error.name == name
            else:
                raise AssertionError("Missing SDK was silently deferred to the first request")
            finally:
                del sys.modules[name]
        """
    )
    subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=tmp_path,
        env=_probe_environment(tmp_path),
        check=True,
        timeout=30,
    )


def test_assembly_failure_joins_started_model_warmup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_bridge import app

    monkeypatch.setenv("AGENT_FRIEND_CONFIG_MODE", "env-only")
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    with (
        patch.object(app, "_configure_logging"),
        patch.object(app, "Thread") as thread,
        patch.object(app, "build_runtime", side_effect=RuntimeError("assembly failed")),
        pytest.raises(RuntimeError, match="assembly failed"),
    ):
        app.create_app()
    thread.return_value.start.assert_called_once_with()
    thread.return_value.join.assert_called_once_with()


def test_dev_dotenv_is_loaded_before_bridge_settings(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("AGENT_BRIDGE_PORT=18096\n", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    probe = dedent(
        """
        import os
        import socket
        import sys

        def offline(*args, **kwargs):
            raise OSError("offline startup test")

        socket.socket.connect = offline
        from agent_bridge.__main__ import main
        from agent_bridge.settings import BridgeSettings

        assert "litellm" in sys.modules
        assert os.environ["AGENT_BRIDGE_PORT"] == "18096"
        assert BridgeSettings().port == 18096
        assert os.environ["LITELLM_MODE"] == "DEV"
        assert "PYTHON_DOTENV_DISABLED" not in os.environ
        """
    )
    subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=work,
        env={**_probe_environment(tmp_path), "LITELLM_MODE": "DEV"},
        check=True,
        timeout=90,
    )
