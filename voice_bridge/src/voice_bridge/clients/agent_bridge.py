"""调 agent_bridge HTTP 端点的薄客户端。

voice_bridge **不**直接 import agent / agent_bridge 内部对象，所有跟 session
相关的事都走这层 HTTP——保持模块边界清晰，未来 agent_bridge 单独部署也能切换。

详见 docs/requirements/007-voice-call/design.md §3.1（依赖方向）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import httpx

from ..errors import AgentBridgeUnreachableError, SessionBindFailedError
from ..network import create_http_client


@dataclass(frozen=True)
class CreateSessionResult:
    """``POST /v1/sessions`` 成功响应。"""

    session_id: str
    channel: str
    creation_identity: str | None = None
    session_created_at: str | None = None


class AgentBridgeClient:
    """调 agent_bridge HTTP 的薄封装。

    所有方法都是 async，错误统一转 :class:`AgentBridgeUnreachableError` /
    :class:`SessionBindFailedError`。
    """

    def __init__(
        self,
        base_url: str,
        *,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = 10.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._http_client = http_client
        self._timeout = timeout

    async def bind_call(
        self,
        call_id: str,
        session_id: str | None,
        expected_created_at: str | None,
        persona: str | None,
        model: str | None,
    ) -> CreateSessionResult:
        """Only this endpoint establishes a call owner. Legacy servers must fail closed."""
        body = {"call_id": call_id}
        if session_id is not None and expected_created_at:
            body.update(session_id=session_id, expected_session_created_at=expected_created_at)
        elif session_id is not None or expected_created_at is not None:
            raise SessionBindFailedError(detail="missing voice session identity")
        if persona:
            body["persona"] = persona
        if model:
            body["model"] = model
        data = await self._post_json("/v1/voice/sessions/bind", body)
        sid = data.get("session_id")
        created_at = data.get("session_created_at")
        identity = data.get("creation_identity")
        if (
            data.get("call_id") != call_id
            or not isinstance(sid, str)
            or not sid
            or not isinstance(created_at, str)
            or (session_id is not None and (sid != session_id or expected_created_at != created_at))
        ):
            raise SessionBindFailedError(detail="invalid voice binding receipt")
        try:
            if datetime.fromisoformat(created_at).tzinfo is None:
                raise ValueError("timezone required")
        except ValueError as exc:
            raise SessionBindFailedError(detail="invalid voice session time") from exc
        return CreateSessionResult(
            sid,
            "voice",
            identity if isinstance(identity, str) and identity else None,
            created_at,
        )

    async def check_call(
        self, session_id: str, created_at: str, call_id: str, *, release: bool = False
    ) -> None:
        action = "release" if release else "check"
        data = await self._post_json(
            f"/v1/voice/sessions/{action}",
            {
                "session_id": session_id,
                "expected_session_created_at": created_at,
                "call_id": call_id,
            },
        )
        if data.get("call_id") != call_id:
            raise SessionBindFailedError(detail="unconfirmed voice ownership")

    async def create_session(
        self,
        *,
        channel: str = "voice",
        persona: str | None = None,
        model: str | None = None,
    ) -> CreateSessionResult:
        """调 agent_bridge ``POST /v1/sessions`` 显式创建 session。

        Args:
            channel: ``"voice"`` 或 ``"text"``。
            persona: 可选；不传走 agent_bridge 自身默认。
            model: 可选；不传走 agent_bridge 自身默认。

        Raises:
            AgentBridgeUnreachableError: 网络层错误。
            SessionBindFailedError: agent_bridge 返回 4xx/5xx。
        """
        body: dict[str, str] = {"channel": channel}
        if persona is not None:
            body["persona"] = persona
        if model is not None:
            body["model"] = model

        data = await self._post_json("/v1/sessions", body)
        identity = data.get("creation_identity")
        return CreateSessionResult(
            session_id=str(data["session_id"]),
            channel=str(data.get("channel", channel)),
            creation_identity=identity if isinstance(identity, str) and identity else None,
        )

    async def switch_channel(self, session_id: str, channel: str) -> None:
        """调 agent_bridge ``POST /v1/sessions/{id}/channel`` 切换 channel。"""
        await self._request_json(
            "POST",
            f"/v1/sessions/{session_id}/channel",
            {"channel": channel},
        )

    async def has_dialog(self, session_id: str) -> bool:
        """Read the raw-history existence predicate, never fetch the event log."""
        data = await self._request_json("GET", f"/v1/sessions/{session_id}/dialog-status")
        value = data.get("has_dialog")
        if not isinstance(value, bool):
            raise SessionBindFailedError(detail="invalid dialog-status response")
        return value

    async def cleanup_empty_voice(
        self,
        session_id: str,
        *,
        creation_identity: str,
        operation_id: str,
        session_created_at: str | None = None,
    ) -> None:
        """The Bridge rechecks the original session and its history under the deletion lease."""
        prefix = "/v1/voice" if session_created_at else "/v1"
        body = {"creation_identity": creation_identity, "operation_id": operation_id}
        if session_created_at:
            body["expected_session_created_at"] = session_created_at
        data = await self._post_json(f"{prefix}/sessions/{session_id}/cleanup-empty-voice", body)
        if data.get("deleted") is not True or data.get("operation_id") != operation_id:
            raise SessionBindFailedError(detail="voice cleanup was not confirmed")

    async def _post_json(self, path: str, body: dict[str, str]) -> dict[str, object]:
        return await self._request_json("POST", path, body)

    async def _request_json(
        self, method: str, path: str, body: dict[str, str] | None = None
    ) -> dict[str, object]:
        url = self._base_url + path
        try:
            client = self._http_client or create_http_client(
                url,
                timeout=self._timeout,
            )
            close_after = self._http_client is None
            try:
                resp = await client.request(method, url, json=body)
            finally:
                if close_after:
                    await client.aclose()
        except httpx.RequestError as e:
            raise AgentBridgeUnreachableError(detail=str(e)) from e

        if resp.is_success:
            try:
                payload = resp.json()
                if isinstance(payload, dict):
                    return payload
            except ValueError:
                pass
            return {}
        raise SessionBindFailedError(
            detail=f"agent_bridge {path} 返回 {resp.status_code}: {resp.text[:200]}"
        )
