"""Prompt 文件读取：两种模式共用 prompts/*.md，风格和规则只维护一份。

prompt 文件头部用 HTML 注释写版本号：
    <!-- version: 1 -->
版本号进入缓存 key，改了 prompt 就自动失效旧缓存。

依赖：config（找仓库根目录）、cache（算内容 hash）。
"""

from __future__ import annotations

import re
from pathlib import Path

from .cache import cache_text_hash
from .config import REPO_ROOT

_VERSION_RE = re.compile(r"<!--\s*version:\s*([\w.]+)\s*-->")

PROMPTS_DIR = REPO_ROOT / "prompts"
STYLES_DIR = PROMPTS_DIR / "styles"


class PromptNotFoundError(FileNotFoundError):
    """prompt 文件缺失，消息里给出期望路径。"""


def prompts_path(name: str) -> Path:
    """返回某个 prompt 文件的路径。

    参数：
        name: analyze_shot | write_script | plan_edl
    返回：Path
    """
    return PROMPTS_DIR / f"{name}.md"


def prompts_read(name: str) -> str:
    """读一个 prompt 文件的全文。

    参数：
        name: prompt 名（不带 .md）
    返回：文件内容
    抛出：PromptNotFoundError
    """
    path = prompts_path(name)
    if not path.is_file():
        raise PromptNotFoundError(f"找不到 prompt 文件：{path}")
    return path.read_text(encoding="utf-8")


def prompts_version(name: str) -> str:
    """取 prompt 的版本标识：有 version 注释就用它，否则用内容 hash。

    参数：
        name: prompt 名
    返回：版本字符串，用于缓存 key
    """
    text = prompts_read(name)
    match = _VERSION_RE.search(text)
    if match:
        return f"v{match.group(1)}"
    return cache_text_hash(text)


def prompts_style(style: str) -> str:
    """读某个风格的提示词；风格文件不存在时退回 default。

    参数：
        style: default | 自嘲 | 逻辑喜剧 | 其他已放进 prompts/styles/ 的名字
    返回：风格提示词内容
    抛出：PromptNotFoundError（连 default.md 都没有）
    """
    path = STYLES_DIR / f"{style}.md"
    if not path.is_file():
        path = STYLES_DIR / "default.md"
    if not path.is_file():
        raise PromptNotFoundError(f"找不到风格文件：{STYLES_DIR / f'{style}.md'}")
    return path.read_text(encoding="utf-8")


def prompts_list_styles() -> list[str]:
    """列出所有可用风格名。"""
    if not STYLES_DIR.is_dir():
        return []
    return sorted(p.stem for p in STYLES_DIR.glob("*.md"))
