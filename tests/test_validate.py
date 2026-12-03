"""validate 的报错内容：手写坏文件，确认能指出错在哪。"""

from __future__ import annotations

import json

from autocut.config import Config
from autocut.models import (
    Analysis,
    AnalyzedClip,
    ClipMedia,
    IngestManifest,
    Shot,
    ShotRole,
    ShotTask,
    ShotTaskShot,
    models_dump_json,
)
from autocut.models import FrameRef
from autocut.paths import ProjectPaths
from autocut.validate import validate_analysis, validate_edl, validate_script


def _seed(project: ProjectPaths) -> None:
    """造一份最小的 ingest.json 和任务文件，让校验有参照。"""
    manifest = IngestManifest(
        width=1080,
        height=1920,
        fps=30,
        clips=[
            ClipMedia(
                clip_id="c01",
                file="a.mp4",
                order=1,
                description="超市门口",
                duration=10.0,
                source_width=1080,
                source_height=1920,
                source_fps=30.0,
                proxy="cache/proxy/c01_x.mp4",
                source_hash="deadbeef",
            )
        ],
    )
    models_dump_json(manifest, project.ingest_json)

    task = ShotTask(
        clip_id="c01",
        file="a.mp4",
        order=1,
        description="超市门口",
        duration=10.0,
        shots=[
            ShotTaskShot(
                shot_id="c01_s1",
                start=0.0,
                end=10.0,
                blur=0.1,
                shake=0.1,
                frames=[FrameRef(path="cache/frames/c01_s1_1.jpg", time=1.0)],
            )
        ],
    )
    models_dump_json(task, project.tasks_dir / "c01.json")


def _good_analysis() -> Analysis:
    return Analysis(
        clips=[
            AnalyzedClip(
                clip_id="c01",
                file="a.mp4",
                order=1,
                description="超市门口",
                duration=10.0,
                shots=[
                    Shot(
                        shot_id="c01_s1",
                        start=0.0,
                        end=10.0,
                        usable=[(1.0, 9.0)],
                        summary="推车进超市门口",
                        tags=["门口"],
                        role=[ShotRole.OPENING],
                        blur=0.1,
                        shake=0.1,
                    )
                ],
            )
        ]
    )


def test_missing_file_is_reported(project: ProjectPaths, cfg: Config) -> None:
    result = validate_analysis(project, cfg)
    assert not result.ok
    assert "文件不存在" in result.errors[0]


def test_good_analysis_passes(project: ProjectPaths, cfg: Config) -> None:
    _seed(project)
    models_dump_json(_good_analysis(), project.analysis_json)
    assert validate_analysis(project, cfg).ok


def test_unknown_field_is_reported(project: ProjectPaths, cfg: Config) -> None:
    _seed(project)
    project.analysis_json.write_text(
        json.dumps(
            {
                "clips": [
                    {
                        "clip_id": "c01",
                        "file": "a.mp4",
                        "description": "门口",
                        "duration": 10.0,
                        "shots": [
                            {
                                "shot_id": "c01_s1",
                                "start": 0.0,
                                "end": 10.0,
                                "summary": "门口",
                                "focus": 0.5,
                            }
                        ],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    result = validate_analysis(project, cfg)
    assert not result.ok
    # 要能指出是哪个字段写错了
    assert any("focus" in e for e in result.errors)


def test_changed_shot_times_are_reported(project: ProjectPaths, cfg: Config) -> None:
    _seed(project)
    analysis = _good_analysis()
    analysis.clips[0].shots[0].end = 8.0
    analysis.clips[0].shots[0].usable = [(1.0, 7.0)]
    models_dump_json(analysis, project.analysis_json)

    result = validate_analysis(project, cfg)
    assert not result.ok
    assert any("时间范围被改了" in e for e in result.errors)


def test_missing_shot_is_reported(project: ProjectPaths, cfg: Config) -> None:
    _seed(project)
    analysis = _good_analysis()
    analysis.clips[0].shots[0].shot_id = "c01_s9"
    models_dump_json(analysis, project.analysis_json)

    result = validate_analysis(project, cfg)
    assert not result.ok
    assert any("少了这些镜头" in e for e in result.errors)
    assert any("多了" in e for e in result.errors)


def test_empty_summary_is_reported(project: ProjectPaths, cfg: Config) -> None:
    _seed(project)
    analysis = _good_analysis()
    analysis.clips[0].shots[0].summary = "  "
    models_dump_json(analysis, project.analysis_json)

    result = validate_analysis(project, cfg)
    assert any("summary 是空的" in e for e in result.errors)


def test_script_over_max_duration_is_rejected(project: ProjectPaths, cfg: Config) -> None:
    project.script_json.write_text(
        json.dumps(
            {
                "title": "t",
                "style": "default",
                "chars_per_sec": 4.0,
                "segments": [
                    {
                        "seg_id": 1,
                        "text": "字" * 2000,
                        "est_duration": 500.0,
                        "visual_hint": "x",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    result = validate_script(project, cfg)
    assert not result.ok
    assert any("超过上限" in e for e in result.errors)


def test_edl_needs_analysis_and_script(project: ProjectPaths, cfg: Config) -> None:
    project.edl_json.write_text(
        json.dumps(
            {
                "version": 1,
                "target_duration": 60,
                "segments": [
                    {
                        "seg_id": 1,
                        "cuts": [{"shot_id": "c01_s1", "in": 1.0, "out": 4.0}],
                        "transition": "cut",
                        "reason": "r",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    result = validate_edl(project, cfg)
    assert not result.ok
    assert any("analysis.json" in e for e in result.errors)


def test_edl_rule_violation_is_reported(project: ProjectPaths, cfg: Config) -> None:
    _seed(project)
    models_dump_json(_good_analysis(), project.analysis_json)
    project.script_json.write_text(
        json.dumps(
            {
                "title": "t",
                "style": "default",
                "chars_per_sec": 4.0,
                "segments": [
                    {"seg_id": 1, "text": "第一段", "est_duration": 3.0, "visual_hint": "门口"}
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    # in 点 0.0 不在 usable [1.0, 9.0] 内，且时长 5s 对不上 3s
    project.edl_json.write_text(
        json.dumps(
            {
                "version": 1,
                "target_duration": 60,
                "segments": [
                    {
                        "seg_id": 1,
                        "cuts": [{"shot_id": "c01_s1", "in": 0.0, "out": 5.0}],
                        "transition": "cut",
                        "reason": "r",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    result = validate_edl(project, cfg)
    assert not result.ok
    assert any("可用区间" in e for e in result.errors)
    assert any("相差" in e for e in result.errors)
