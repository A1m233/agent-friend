"""Exercise placement against two tiny, independent volumes without touching host caches."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1] / "_lib"))

from build_storage import Storage
from build_storage.config import DEFAULTS, PLACEMENT_KEYS
from build_storage.execution import cargo_target, select_location
from build_storage.files import GIB, MARKER, VolumeUnavailable, read_json, write_json
from build_storage.policy import maintain
from build_storage.reservations import reserve


@pytest.fixture
def volumes(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    storage = Storage(repo, common=repo / ".git", control=tmp_path / "control")
    first = tmp_path / "first"
    second = tmp_path / "second"
    sizes = {first: 100, second: 100}
    files = {}

    def capacity(path):
        root = next(root for root in sizes if path.is_relative_to(root))
        reclaimed = sum(
            gain for p, gain in files.items() if p.is_relative_to(root) and not p.exists()
        )
        return root.name, sizes[root] + reclaimed

    def cache(root, name, gain):
        path = root / name
        with storage.use(path, "dev") as record:
            (path / "data").write_bytes(b"x" * 100)
        files[path] = gain
        return record["id"]

    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    monkeypatch.setattr("build_storage.policy.volume", capacity)
    monkeypatch.setattr("build_storage.store.volume", capacity)
    storage.configure(
        {
            "buildRoot": str(first),
            "fallbackRoots": [str(second)],
            "lowWaterBytes": 60,
            "reclaimTargetBytes": 80,
        }
    )
    return storage, first, second, sizes, cache


def options(*roots):
    return [(root, [("work", root, 20)]) for root in roots]


def test_start_below_low_continue_to_target_and_stop(volumes):
    storage, first, second, sizes, cache = volumes
    sizes[first] = 45
    for name in ("a", "b", "c"):
        cache(first, name, 20)
    cache(second, "other", 1)
    selected, preview = select_location(storage, options(first, second))
    assert selected == first
    assert len(preview["locations"]) == 2
    assert preview["cleanupResult"] is None
    assert (first / "a").exists()
    selected, report = select_location(storage, options(first, second), execute=True)
    assert selected == first
    assert len(report["cleanupResult"]["deleted"]) == 2
    assert report["space"]["volumes"][0]["availableBytes"] == 85
    assert len(list(first.iterdir())) == 1
    assert (second / "other").exists()


@pytest.mark.parametrize("reverse", [False, True])
def test_fallback_after_measured_shortfall_reclaims_on_both_volumes(volumes, reverse):
    storage, first, second, sizes, cache = volumes
    if reverse:
        first, second = second, first
    sizes[first] = sizes[second] = 12
    cache(first, "shared", 0)
    cache(second, "old", 10)
    selected, report = select_location(storage, options(first, second), execute=True)
    assert selected == second
    assert [r["allowed"] for r in report["locations"]] == [False, True]
    assert report["locations"][0]["space"]["volumes"][0]["shortfallBytes"] == 8
    assert len(report["cleanupResult"]["deleted"]) == 2
    assert report["recoveryVolumes"] == [second.name]
    assert storage.config["buildRoot"].endswith("first")


def test_do_not_switch_when_local_cleanup_suffices(volumes):
    storage, first, second, sizes, cache = volumes
    sizes[first] = 10
    cache(first, "old", 15)
    selected, report = select_location(storage, options(first, second), execute=True)
    assert selected == first
    assert len(report["locations"]) == 1


@pytest.mark.parametrize("missing_first", [True, False])
def test_absent_drive_does_not_hide_a_working_choice(volumes, monkeypatch, missing_first):
    from build_storage.files import nearest_existing

    storage, first, second, _, _ = volumes
    missing, usable = (first, second) if missing_first else (second, first)
    original = Path.exists
    monkeypatch.setattr(
        Path, "exists", lambda p: p != missing and p not in missing.parents and original(p)
    )
    with pytest.raises(VolumeUnavailable):
        nearest_existing(missing)
    monkeypatch.setattr(Path, "exists", original)

    def capacity(path):
        if path == missing:
            raise VolumeUnavailable(f"cannot identify volume for {path}")
        return "available", 200

    monkeypatch.setattr("build_storage.policy.volume", capacity)
    selected, preview = select_location(storage, options(first, second))
    assert selected == usable
    assert "cannot identify volume" in preview["locations"][int(not missing_first)]["error"]
    selected, executed = select_location(storage, options(first, second), execute=True)
    assert selected == usable
    assert executed["allowed"]


def test_fixed_paths_and_reservations_block_both_choices_without_deleting_protected(volumes):
    storage, first, second, sizes, cache = volumes
    sizes[first] = 25
    cache(first, "baseline", 45)
    storage.pin(cache(first, "pinned", 50), "human acceptance")
    choices = [
        (p, [*needs, ("release", first, 12), ("temporary", first, 8)])
        for p, needs in options(first, second)
    ]
    with reserve(storage, [("concurrent", first, 10)]):
        with pytest.raises(RuntimeError, match="build admission blocked") as exc:
            select_location(storage, choices, execute=True, protect=[first / "baseline"])
        assert str(first) in str(exc.value).replace("\\\\", "\\")
        assert "second" in str(exc.value) and "shortfallBytes" in str(exc.value)
    assert (first / "baseline").exists() and (first / "pinned").exists()


def test_projected_pressure_and_after_build_maintenance(volumes):
    storage, first, second, sizes, cache = volumes
    sizes[first] = 70
    cache(first, "old", 11)
    selected, report = select_location(storage, options(first, second), execute=True)
    assert selected == first and report["cleanupResult"]["deleted"]
    sizes[first] = 30
    cache(first, "old2", 45)
    cache(first, "current", 1)
    maintain(storage, used=first, protect=frozenset({first / "current"}))
    assert not (first / "old2").exists()
    assert (first / "current").exists()


def test_cross_root_budget_counts_pending_managed_growth_once(volumes):
    storage, first, second, _, cache = volumes
    storage.configure({"budgetBytes": 110})
    cache(second, "old", 1)
    _, preview = select_location(
        storage, [(first, [("state", first, 15), ("temporary", first, 10)])]
    )
    assert preview["budgetShortfallBytes"] == 5
    assert not preview["allowed"] and preview["space"]["allowed"]
    _, live = select_location(storage, [(first, [("state", first, 15)])], execute=True)
    assert not (second / "old").exists() and live["allowed"]


def test_reservation_race_rechecks_shared_budget_but_not_fixed_space_twice(volumes):
    storage, first, second, _, _ = volumes
    storage.configure({"budgetBytes": 70})
    pending = [("state", second, 31)]
    assert select_location(storage, [(second, pending)])[1]["allowed"]
    with reserve(storage, [("state", first, 40), ("temporary", first, 10)]):
        _, preview = select_location(storage, [(second, pending)])
        assert preview["budgetShortfallBytes"] == 1
        with pytest.raises(RuntimeError, match="concurrent cache"), reserve(storage, pending):
            pytest.fail("second build bypassed the shared cache budget")
    assert storage.inventory()["reservations"] == []


def test_unmanaged_legacy_is_neither_used_nor_adopted(volumes):
    storage, first, second, sizes, _ = volumes
    sizes[first] = sizes[second] = 150 * GIB
    legacy = storage.target("rust-check")
    legacy.mkdir(parents=True)
    (legacy / "valuable").write_bytes(b"keep")
    with cargo_target(storage, "rust-check") as (actual, _):
        assert actual != legacy and actual.parent == legacy.parent
        assert (actual / MARKER).exists()
    assert not (legacy / MARKER).exists()
    assert (legacy / "valuable").read_bytes() == b"keep"
    sizes[first] = 1
    with (
        pytest.raises(RuntimeError, match="build admission blocked"),
        cargo_target(storage, "rust-check", override=first / "explicit"),
    ):
        pytest.fail("explicit target was silently moved")


def test_previous_config_remains_readable_in_both_directions(tmp_path):
    storage = Storage(tmp_path / "repo", control=tmp_path / "control", common=tmp_path / "git")
    original = {k: v for k, v in DEFAULTS.items() if k not in PLACEMENT_KEYS}
    write_json(storage.control / "config.json", original)
    assert storage.config["fallbackRoots"] == []
    storage.configure({"fallbackRoots": [str(tmp_path / "extra")]})
    assert read_json(storage.control / "config.json") == original
    with pytest.raises(ValueError):
        storage.configure({"fallbackRoots": ["relative-path"]})
    assert storage.config["fallbackRoots"] == [str(tmp_path / "extra")]
    storage.configure({"fallbackRoots": []})
    assert not storage.config["fallbackRoots"]
