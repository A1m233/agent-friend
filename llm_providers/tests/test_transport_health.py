"""Offline tests for cross-session Responses transport decisions."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Barrier, Event

import pytest
from llm_providers.transport_health import TransportAttempt, TransportHealth, transport_key

KEY = transport_key("my-connection", "https://Example.org/v1/", "responses", "cred-0")


@dataclass
class Clock:
    now: float = 123456789.0

    def __call__(self) -> float:
        return self.now


def acquire(health: TransportHealth, key: str = KEY, *, probe: bool = False) -> TransportAttempt:
    attempt = health.acquire(key, probe=probe)
    assert attempt is not None
    return attempt


def test_normalized_identity_is_scoped_to_endpoint_protocol_and_credentials() -> None:
    endpoint = "https://example.org:443/v1"
    assert transport_key("my-connection", endpoint, "responses", "cred-0") == KEY
    assert transport_key("other", endpoint, "responses", "cred-0") != KEY
    assert transport_key("my-connection", endpoint, "responses", "cred-1") != KEY
    assert transport_key("my-connection", endpoint, "chat_completions", "cred-0") != KEY
    for changed in (
        "http://example.org/v1",
        "https://example.org/V1",
        "https://example.org:444/v1",
    ):
        assert transport_key("my-connection", changed, "responses", "cred-0") != KEY
    assert transport_key("id", "http://[::1]:80", "responses", "id") == transport_key(
        "id", "http://[::1]/", "responses", None
    )


def test_first_failure_requires_http_confirmation_and_survives_restart(tmp_path: Path) -> None:
    cache = tmp_path / "private" / "health.json"
    health = TransportHealth(cache)
    first = acquire(health)
    first.failure()
    assert not cache.exists()
    assert health.acquire(KEY) is None
    first.cancel()  # The HTTP path failed too.
    retry = acquire(health)
    first.http_success()  # A late callback cannot confirm the cancelled request.
    retry.failure()
    retry.http_success()
    assert health.acquire(KEY) is None
    body = cache.read_text(encoding="utf-8")
    assert KEY in body
    assert all(label not in body for label in ("my-connection", "example.org", "cred-0"))
    restarted = TransportHealth(cache)
    assert restarted.acquire(KEY) is None
    acquire(restarted, "other-connection").success()
    assert restarted.acquire(KEY) is None
    assert "other-connection" not in cache.read_text(encoding="utf-8")


def test_unsupported_is_immediate_and_only_verified_probe_clears_it(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    health = TransportHealth(cache)
    acquire(health).success()
    acquire(health).failure(unsupported=True)
    restarted = TransportHealth(cache, clock=lambda: 99_999_999_999)
    assert restarted.acquire(KEY) is None
    check = acquire(restarted, probe=True)
    assert restarted.acquire(KEY, probe=True) is None
    check.failure()
    check.http_success()
    assert restarted.acquire(KEY) is None
    acquire(restarted, probe=True).cancel()
    assert restarted.acquire(KEY) is None
    acquire(restarted, probe=True).success()
    acquire(TransportHealth(cache)).cancel()


def test_persistent_cooldown_uses_server_minimum_and_resets_on_success(tmp_path: Path) -> None:
    cache, clock = tmp_path / "cache", Clock()
    health = TransportHealth(cache, clock=clock)
    acquire(health).success()
    for seconds, retry_after in (
        (300, None),
        (1800, 1),
        (21600, None),
        (86400, None),
        (90000, 90000),
    ):
        # The verified status, consecutive failures and deadline must all survive restart.
        health = TransportHealth(cache, clock=clock)
        attempt = acquire(health)
        attempt.failure(retry_after=retry_after)
        attempt.http_success()
        attempt.success()
        clock.now += seconds - 1
        assert health.acquire(KEY) is None
        health = TransportHealth(cache, clock=clock)
        assert health.acquire(KEY) is None
        clock.now += 1
        acquire(health).cancel()
    acquire(health).success()
    acquire(health).failure()
    clock.now += 300
    acquire(health).success()


def test_concurrent_initial_and_recovery_requests_grant_one_attempt() -> None:
    clock = Clock()
    health = TransportHealth(clock=clock)

    def contend() -> TransportAttempt | None:
        start.wait(timeout=5)
        return health.acquire(KEY)

    with ThreadPoolExecutor(max_workers=8) as pool:
        start = Barrier(8)
        for _ in range(2):
            pending = [pool.submit(contend) for _ in range(8)]
            granted = [value for result in pending if (value := result.result()) is not None]
            assert len(granted) == 1
            granted[0].success()
            left, right = acquire(health), acquire(health)
            right.failure()
            left.success()  # A stale outcome cannot undo the newer failure.
            assert health.acquire(KEY) is None
            clock.now += 300


def test_success_and_replacement_discard_stale_failures(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    health = TransportHealth(cache)
    acquire(health).success()
    earlier, later = acquire(health), acquire(health)
    later.success()
    earlier.failure(unsupported=True)
    pending = acquire(health)
    acquire(health, "unrelated").failure(unsupported=True)
    health.retain({"unrelated"})
    fresh = acquire(health)
    pending.failure(unsupported=True)
    fresh.success()
    restarted = TransportHealth(cache)
    assert restarted.acquire("unrelated") is None
    acquire(restarted).cancel()
    health.retain(set())
    acquire(TransportHealth(cache), "unrelated").cancel()


def test_bad_records_do_not_poison_other_connections(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cache = tmp_path / "cache"
    health = TransportHealth(cache)
    acquire(health).failure(unsupported=True)
    data = json.loads(cache.read_bytes())
    other = transport_key("other", "https://server", "responses", None)
    bad = {**data["records"][KEY], "retry_at": "private-marker"}
    data["records"][other] = bad
    cache.write_text(json.dumps(data), encoding="utf-8")
    restored = TransportHealth(cache)
    assert restored.acquire(KEY) is None
    acquire(restored, other).success()
    assert "private-marker" not in cache.read_text(encoding="utf-8")
    assert "private-marker" not in caplog.text
    assert "ignored_invalid_records" in caplog.text


@pytest.mark.parametrize("content", [b"not-json", b"[]", b'{"version":2}', b"\xff"])
def test_unreadable_cache_can_recover(tmp_path: Path, content: bytes) -> None:
    cache = tmp_path / "cache"
    cache.write_bytes(content)
    health = TransportHealth(cache)
    acquire(health).failure(unsupported=True)
    assert TransportHealth(cache).acquire(KEY) is None


def test_failed_write_preserves_live_state_and_last_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cache = tmp_path / "cache"
    health = TransportHealth(cache)
    acquire(health).success()
    before = cache.read_bytes()

    def fail(*_args: object) -> None:
        raise OSError("private-marker")

    monkeypatch.setattr("llm_providers.transport_health.os.replace", fail)
    acquire(health).failure(unsupported=True)
    assert health.acquire(KEY) is None
    assert cache.read_bytes() == before
    assert list(tmp_path.iterdir()) == [cache]
    assert "write_failed" in caplog.text and "private-marker" not in caplog.text


def test_slow_write_does_not_hold_admission_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    health = TransportHealth(tmp_path / "cache")
    started, unblock = Event(), Event()

    def pause(_fd: int) -> None:
        started.set()
        assert unblock.wait(timeout=5)

    monkeypatch.setattr("llm_providers.transport_health.os.fsync", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        writing = pool.submit(acquire(health).failure, unsupported=True)
        try:
            assert started.wait(timeout=5)
            assert health.acquire(KEY) is None
            acquire(health, "other").cancel()
        finally:
            unblock.set()
        writing.result()
