"""ingest 的文件名解析（不需要 ffmpeg）。"""

from __future__ import annotations

import pytest

from autocut.ingest import ingest_parse_filename


@pytest.mark.parametrize(
    ("stem", "order", "description"),
    [
        ("02_黄油货架_价格牌特写", 2, "黄油货架 价格牌特写"),
        ("01_Lidl门口_推车进门", 1, "Lidl门口 推车进门"),
        ("收银台排队", None, "收银台排队"),
        ("10-冷柜-关门", 10, "冷柜 关门"),
        ("3 停车场", 3, "停车场"),
        # 序号只认 1 到 3 位数字：4 位以上大概是年份、价格之类的正文内容
        ("2026 年的账单", None, "2026 年的账单"),
        ("9.9 欧的黄油", None, "9.9 欧的黄油"),
    ],
)
def test_parse_filename(stem: str, order: int | None, description: str) -> None:
    assert ingest_parse_filename(stem) == (order, description)


def test_parse_filename_keeps_stem_when_only_order() -> None:
    # 只有序号没有描述时，退回原文件名，不要给出空描述
    assert ingest_parse_filename("07_") == (7, "07_")
