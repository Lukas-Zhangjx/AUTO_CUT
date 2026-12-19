"""每段口播必须绑一个真实存在的镜头。

治的是幻觉：模型写过「吃完就去退杯，五欧可不能丢」，素材里根本没有退杯子的画面，
它自己给的 visual_hint 还是「店员分装烤肠」，自相矛盾却一路通过到了成片。
"""

from __future__ import annotations

from autocut.config import Config
from autocut.models import (
    Analysis,
    AnalyzedClip,
    Script,
    ScriptSegment,
    Shot,
    models_dump_json,
)
from autocut.paths import ProjectPaths
from autocut.validate import validate_script


def _analysis() -> Analysis:
    return Analysis(
        clips=[
            AnalyzedClip(
                clip_id="c01",
                file="a.mp4",
                description="热红酒摊",
                duration=6.0,
                shots=[
                    Shot(
                        shot_id="c01_s1",
                        start=0.0,
                        end=6.0,
                        usable=[(0.5, 5.5)],
                        summary="热红酒摊老板递出两杯",
                    )
                ],
            ),
            AnalyzedClip(
                clip_id="c02",
                file="b.mp4",
                description="烤肠摊",
                duration=4.0,
                shots=[
                    Shot(
                        shot_id="c02_s1",
                        start=0.0,
                        end=4.0,
                        usable=[(0.2, 0.9)],
                        summary="烤肠摊招牌",
                    )
                ],
            ),
        ]
    )


def _write(project: ProjectPaths, *segments: ScriptSegment) -> None:
    models_dump_json(_analysis(), project.analysis_json)
    models_dump_json(
        Script(title="t", chars_per_sec=4.0, segments=list(segments)),
        project.script_json,
    )


def test_valid_binding_passes(project: ProjectPaths, cfg: Config) -> None:
    _write(
        project,
        ScriptSegment(
            seg_id=1, text="一杯五欧", est_duration=2.0,
            visual_hint="热红酒摊", shot_id="c01_s1",
        ),
    )
    assert validate_script(project, cfg).ok


def test_missing_shot_id_is_an_error(project: ProjectPaths, cfg: Config) -> None:
    _write(
        project,
        ScriptSegment(seg_id=1, text="一杯五欧", est_duration=2.0, visual_hint="热红酒摊"),
    )
    result = validate_script(project, cfg)
    assert not result.ok
    assert any("没写 shot_id" in e for e in result.errors)


def test_invented_shot_id_is_caught(project: ProjectPaths, cfg: Config) -> None:
    # 「退杯子」这种素材里没有的画面，模型只能编一个 id 出来
    _write(
        project,
        ScriptSegment(
            seg_id=1, text="吃完就去退杯", est_duration=2.0,
            visual_hint="退杯子", shot_id="c09_s1",
        ),
    )
    result = validate_script(project, cfg)
    assert not result.ok
    assert any("c09_s1" in e and "不存在" in e for e in result.errors)
    # 报错要顺带告诉它有哪些可选
    assert any("c01_s1" in e for e in result.errors)


def test_shot_too_short_for_the_line_is_caught(project: ProjectPaths, cfg: Config) -> None:
    # c02_s1 只有 0.7s 可用，配不上 3 秒的台词
    _write(
        project,
        ScriptSegment(
            seg_id=1, text="这段话要念三秒钟那么长", est_duration=3.0,
            visual_hint="烤肠摊", shot_id="c02_s1",
        ),
    )
    result = validate_script(project, cfg)
    assert not result.ok
    assert any("配不上" in e for e in result.errors)


def test_check_is_skipped_without_analysis(project: ProjectPaths, cfg: Config) -> None:
    # 还没看图就想校验稿子的格式，是合理的用法，不该因为缺 analysis.json 报错
    models_dump_json(
        Script(
            title="t",
            chars_per_sec=4.0,
            segments=[ScriptSegment(seg_id=1, text="随便写", est_duration=1.0)],
        ),
        project.script_json,
    )
    assert validate_script(project, cfg).ok


def test_shot_id_survives_markdown_writeback(cfg: Config) -> None:
    """用户改了文字之后，这段绑的镜头不能丢。"""
    from autocut.script import script_apply_markdown, script_to_markdown

    script = Script(
        title="t",
        chars_per_sec=4.0,
        segments=[
            ScriptSegment(
                seg_id=1, text="一杯五欧", est_duration=2.0,
                visual_hint="热红酒摊", shot_id="c01_s1",
            )
        ],
    )
    md = script_to_markdown(script, None, None).replace("一杯五欧", "一杯五欧，还要押金")
    updated, changed = script_apply_markdown(script, md, cfg.script)

    assert changed == [1]
    assert updated.segments[0].shot_id == "c01_s1"
