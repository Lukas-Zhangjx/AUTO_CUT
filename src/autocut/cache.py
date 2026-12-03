"""缓存：按「文件内容 hash + prompt 版本 + 模型名」缓存 AI 分析结果。

目的是重跑时只分析新增或改过的片段，改稿、改剪辑表都不需要重新看图。
代理文件也按源文件 hash 复用，避免反复转码。

依赖：无 autocut 模块。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

# 只读文件的头尾各这么多字节算 hash：视频文件动辄几百 MB，全文件 hash 太慢，
# 头尾 + 文件大小对「素材是否被换过」已经足够敏感。
_HASH_CHUNK = 1 << 20  # 1 MiB


def cache_file_hash(path: Path) -> str:
    """算文件内容 hash（头 1MiB + 尾 1MiB + 文件大小）。

    参数：
        path: 任意文件
    返回：16 位十六进制短 hash
    抛出：OSError（文件读不了）
    """
    size = path.stat().st_size
    digest = hashlib.blake2b(digest_size=8)
    digest.update(str(size).encode())
    with path.open("rb") as fh:
        digest.update(fh.read(_HASH_CHUNK))
        if size > _HASH_CHUNK * 2:
            fh.seek(-_HASH_CHUNK, 2)
            digest.update(fh.read(_HASH_CHUNK))
    return digest.hexdigest()


def cache_text_hash(text: str) -> str:
    """算一段文本的短 hash，用于把 prompt 内容折进缓存 key。"""
    return hashlib.blake2b(text.encode("utf-8"), digest_size=6).hexdigest()


def cache_key(source_hash: str, prompt_version: str, model: str) -> str:
    """拼出分析缓存的 key。

    参数：
        source_hash:    素材文件 hash
        prompt_version: prompt 文件的版本号或内容 hash
        model:          模型名；Agent 模式传 "agent"
    返回：文件名安全的 key
    """
    safe_model = model.replace("/", "_").replace(":", "_")
    return f"{source_hash}_{prompt_version}_{safe_model}"


def cache_read(cache_dir: Path, key: str) -> dict[str, Any] | None:
    """读缓存，不存在或内容坏掉时返回 None（坏缓存等同未命中，不让它阻塞流水线）。"""
    path = cache_dir / f"{key}.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def cache_write(cache_dir: Path, key: str, value: dict[str, Any]) -> None:
    """写缓存。

    参数：
        cache_dir: 缓存目录，自动创建
        key:       cache_key 的结果
        value:     可 JSON 序列化的 dict
    返回：无
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / f"{key}.json"
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def cache_clear(cache_dir: Path) -> int:
    """清空某个缓存目录，返回删掉的文件数。"""
    if not cache_dir.is_dir():
        return 0
    count = 0
    for path in cache_dir.glob("*.json"):
        path.unlink()
        count += 1
    return count
