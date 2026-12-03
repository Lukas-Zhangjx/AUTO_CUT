"""cache 的 hash、读写、失效。"""

from __future__ import annotations

from pathlib import Path

from autocut.cache import cache_file_hash, cache_key, cache_read, cache_text_hash, cache_write


def test_file_hash_changes_with_content(tmp_path: Path) -> None:
    a = tmp_path / "a.bin"
    a.write_bytes(b"hello")
    first = cache_file_hash(a)

    a.write_bytes(b"hello world")
    assert cache_file_hash(a) != first


def test_file_hash_is_stable(tmp_path: Path) -> None:
    a = tmp_path / "a.bin"
    a.write_bytes(b"x" * 5000)
    assert cache_file_hash(a) == cache_file_hash(a)


def test_key_includes_prompt_version_and_model() -> None:
    base = cache_key("abc", "v1", "gemini")
    assert cache_key("abc", "v2", "gemini") != base
    assert cache_key("abc", "v1", "claude") != base
    assert "/" not in cache_key("abc", "v1", "models/gemini-3.8")


def test_roundtrip(tmp_path: Path) -> None:
    key = cache_key("abc", "v1", "gemini")
    assert cache_read(tmp_path, key) is None

    cache_write(tmp_path, key, {"c01_s1": {"summary": "门口"}})
    assert cache_read(tmp_path, key)["c01_s1"]["summary"] == "门口"


def test_corrupt_cache_reads_as_miss(tmp_path: Path) -> None:
    key = cache_key("abc", "v1", "gemini")
    (tmp_path / f"{key}.json").write_text("{ not json", encoding="utf-8")
    assert cache_read(tmp_path, key) is None


def test_text_hash_differs() -> None:
    assert cache_text_hash("a") != cache_text_hash("b")
