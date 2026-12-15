from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from architecture.workspace import check_workspace, workspace_diagram


@pytest.fixture
def page(tmp_path: Path) -> Path:
    manifests = {
        ".": '[tool.uv.workspace]\nmembers = ["client", "core", "tools"]',
        "client": '[project]\nname = "app"\ndependencies = ["external"]',
        "core": '[project]\nname = "core-lib"\n[project.optional-dependencies]\nextra = ["tools"]',
        "tools": '[project]\nname = "tools"\n[dependency-groups]\ndev = ["app"]',
    }
    for member, body in manifests.items():
        folder = tmp_path / member
        folder.mkdir(exist_ok=True)
        (folder / "pyproject.toml").write_text(body, encoding="utf-8")
    page = tmp_path / "docs/architecture/system-map.md"
    page.parent.mkdir(parents=True)
    page.write_text(workspace_diagram(tmp_path), encoding="utf-8")
    return page


def test_graph_tracks_declarations_even_when_package_and_folder_names_differ(
    tmp_path: Path, page: Path
) -> None:
    original = page.read_text(encoding="utf-8")
    assert " --> pkg_" not in original
    assert 'pkg_core_lib["core-lib"]' in original and "external" not in original
    client = tmp_path / "client/pyproject.toml"
    source = client.read_text(encoding="utf-8")
    client.write_text(
        source.replace("external", "Core.Lib[api]>=1; sys_platform == 'linux'"),
        encoding="utf-8",
    )
    [message] = check_workspace(tmp_path)
    updated = workspace_diagram(tmp_path)
    assert updated in message and "pkg_app --> pkg_core_lib" in updated
    assert page.read_text(encoding="utf-8") == original
    page.write_text(updated, encoding="utf-8")
    assert check_workspace(tmp_path) == []
    client.write_text(source, encoding="utf-8")
    [message] = check_workspace(tmp_path)
    assert original in message and "pkg_app --> pkg_core_lib" not in message


def test_other_diagrams_are_independent_and_the_generated_block_is_unique(
    tmp_path: Path, page: Path
) -> None:
    manual = "```mermaid\nflowchart LR\n    app --> tools\n```\n"
    generated = page.read_text(encoding="utf-8")
    page.write_text(manual + generated + "\n" + manual, encoding="utf-8")
    assert check_workspace(tmp_path) == []
    for content in (manual, generated + "\n" + generated):
        page.write_text(content, encoding="utf-8")
        [message] = check_workspace(tmp_path)
        assert generated in message


def test_absent_page_needs_no_manifest_and_bad_member_points_to_file(tmp_path: Path) -> None:
    assert check_workspace(tmp_path) == []
    folder = tmp_path / "docs/architecture"
    folder.mkdir(parents=True)
    (folder / "system-map.md").write_text("", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.uv.workspace]\nmembers = ["bad"]', encoding="utf-8"
    )
    [message] = check_workspace(tmp_path)
    assert "bad" in message and "pyproject.toml" in message
