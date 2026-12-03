"""prompts 文件的存在性和版本号。"""

from __future__ import annotations

import pytest

from autocut.prompts import prompts_list_styles, prompts_read, prompts_style, prompts_version


@pytest.mark.parametrize("name", ["analyze_shot", "write_script", "plan_edl"])
def test_prompt_exists_and_has_version(name: str) -> None:
    assert prompts_read(name).strip()
    assert prompts_version(name).startswith("v")


def test_styles_are_available() -> None:
    styles = prompts_list_styles()
    assert "default" in styles
    assert "自嘲" in styles
    assert "逻辑喜剧" in styles


def test_unknown_style_falls_back_to_default() -> None:
    assert prompts_style("不存在的风格") == prompts_style("default")
