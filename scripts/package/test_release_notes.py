from pathlib import Path

import pytest
from release_notes import load_release_notes, parse_release_notes, read_rendered_notes

TARGET = "0.4.10"
HEAD = "a" * 40
BASE = "b" * 40
PUBLIC = "c" * 40
SUMMARY = "在 Windows 上放大显示比例后，截图能对准选中的区域了。"
FIX = "修复有时截到窗口外画面的问题。"
CHANGE = f"## 从 0.4.9 升级到 {TARGET}\n<!-- compare-from: {BASE} -->\n\n{SUMMARY}\n\n- {FIX}"
EARLIER = (
    f"## 从 0.4.8 升级到 0.4.9\n<!-- compare-from: {PUBLIC} -->\n\n"
    "可以直接回复 AF 在 QQ 里发来的分享了。\n\n- 回复会接着原来的话题聊。"
)
TECH = "- 已通过隔离安装测试，未在日常使用环境执行覆盖安装。"


@pytest.mark.parametrize("text", [CHANGE, CHANGE + "\n\n" + EARLIER])
def test_release_roundtrip_keeps_source_links_only_in_appendix(tmp_path: Path, text: str) -> None:
    path = tmp_path / "notes.md"
    path.write_text(text, encoding="utf-8", newline="\r\n")
    notes = load_release_notes(path, version=TARGET)
    assert notes.summary == SUMMARY
    assert FIX in notes.body
    assert BASE not in notes.body
    rendered = notes.render(TECH, source_commit=HEAD)
    users, appendix = rendered.split("<!-- af:users:end -->")
    assert users == f"<!-- af:users:start -->\n{notes.body}\n"
    assert TECH in appendix
    assert f"/compare/{BASE}...{HEAD}" in appendix
    assert (f"/compare/{PUBLIC}...{BASE}" in appendix) == (EARLIER in text)
    restored = read_rendered_notes(rendered, version=TARGET, source_commit=HEAD)
    assert restored == notes
    assert restored.render(TECH, source_commit=HEAD) == rendered


def test_first_release_has_no_fictitious_comparison() -> None:
    text = f"## 首次发布 {TARGET}\n\nAF 住进你的桌面了。\n\n- 点击桌宠就能聊天。"
    notes = parse_release_notes(text, version=TARGET)
    rendered = notes.render(TECH, source_commit=HEAD)
    assert "/compare/" not in rendered
    assert read_rendered_notes(rendered, version=TARGET, source_commit=HEAD) == notes


def test_published_body_and_signed_summary_match_the_agent_reader() -> None:
    from agent.product_info.releases import user_release_body

    notes = parse_release_notes(CHANGE + "\n\n" + EARLIER, version=TARGET)
    published = notes.render(TECH, source_commit=HEAD)
    for previous in ("0.4.8", "0.4.9"):
        text, gap = user_release_body(published, previous_version=previous, version=TARGET)
        assert gap is None
        assert text.split("\n\n")[1] == notes.summary == SUMMARY
        assert FIX in text
        assert ("可以直接回复" in text) == (previous == "0.4.8")
        assert TECH not in text
        assert BASE not in text


@pytest.mark.parametrize(
    "bad",
    [
        "",
        CHANGE.replace("0.4.9", "0.5.0"),
        CHANGE.replace(TARGET, "0.4.11"),
        CHANGE.replace(BASE, BASE[:7]),
        CHANGE.replace(SUMMARY, ""),
        CHANGE.replace(SUMMARY, "- " + SUMMARY),
        CHANGE.replace(SUMMARY, "功能变化" * 200),
        CHANGE.replace("- " + FIX, ""),
        CHANGE + "\n\n" + EARLIER.replace("0.4.9", "0.4.7"),
        CHANGE + "\n\n" + CHANGE,
        CHANGE + "\n\n<!-- af:users:end -->",
        CHANGE + "\n\n<details>内部验证</details>",
        CHANGE + "\n- SHA-256 为 123",
        CHANGE + "\n- 本次更新的SHA256值。",
        CHANGE + "\n- 改动来自" + HEAD + "提交。",
        CHANGE + "\n- " + HEAD,
        CHANGE + "\n- 本机目录 /Users/someone",
        CHANGE + r" 本机目录 C:\temp\release",
    ],
)
def test_reject_malformed_or_nonpublic_user_notes(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_release_notes(bad, version=TARGET)


def test_bad_source_and_rendered_section_boundaries() -> None:
    notes = parse_release_notes(CHANGE, version=TARGET)
    rendered = notes.render(TECH, source_commit=HEAD)
    for invalid in (
        rendered.replace(HEAD, PUBLIC),
        rendered.replace("<!-- af:users:start -->", ""),
        rendered.replace("<!-- af:users:end -->", ""),
        rendered.replace(TECH, ""),
    ):
        with pytest.raises(ValueError):
            read_rendered_notes(invalid, version=TARGET, source_commit=HEAD)
    with pytest.raises(ValueError):
        notes.render(TECH, source_commit=BASE)
    with pytest.raises(ValueError):
        notes.render(TECH + "</details>", source_commit=HEAD)
