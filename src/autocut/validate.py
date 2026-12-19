"""validate：校验 AI 写的 JSON 文件，输出可读的错误列表。

Agent 模式下 Claude Code 自己写 analysis.json / script.json / edl.json，
写完必须跑一遍这里的校验；不通过就按报错修改，直到通过。
校验分两层：
    1. 结构层：Pydantic 模型，字段名、类型、取值范围
    2. 关系层：段号对不对得上、镜头存不存在、时长差多少（EDL 用 plan 的硬规则）

依赖：config、paths、models、ingest、analyze、plan、script。
"""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import ValidationError

from .analyze import analyze_load_tasks
from .config import Config
from .ingest import ingest_load
from .models import Analysis, Edl, Script, models_load_json
from .paths import ProjectPaths
from .plan import plan_validate
from .script import script_check_duration, script_estimate_duration

VALIDATE_NAMES = ("analysis", "script", "edl")


@dataclass(frozen=True)
class ValidateResult:
    """一次校验的结果。"""

    name: str
    ok: bool
    errors: list[str]
    warnings: list[str]

    def text(self) -> str:
        """拼成可读报告。"""
        lines: list[str] = []
        if self.ok:
            lines.append(f"{self.name} 校验通过")
        else:
            lines.append(f"{self.name} 校验失败，{len(self.errors)} 个问题：")
            lines += [f"- {e}" for e in self.errors]
        if self.warnings:
            lines.append("提醒：")
            lines += [f"- {w}" for w in self.warnings]
        return "\n".join(lines)


def _format_validation_error(exc: ValidationError) -> list[str]:
    """把 Pydantic 的报错转成「字段路径：原因」的可读形式。"""
    out: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "(根)"
        out.append(f"{loc}：{err['msg']}")
    return out


def validate_analysis(project: ProjectPaths, cfg: Config) -> ValidateResult:
    """校验 work/analysis.json。

    除结构校验外，还检查：片段和镜头是否与 prepare 生成的任务文件一致、
    语义字段是否真的填了、可用区间是否够长。

    参数：
        project: 项目路径
        cfg:     全部配置
    返回：ValidateResult
    """
    errors: list[str] = []
    warnings: list[str] = []

    if not project.analysis_json.is_file():
        return ValidateResult(
            "analysis",
            False,
            [f"文件不存在：{project.analysis_json}。请先按 prompts/analyze_shot.md 写。"],
            [],
        )

    try:
        analysis = models_load_json(Analysis, project.analysis_json)
    except ValidationError as exc:
        return ValidateResult("analysis", False, _format_validation_error(exc), [])

    try:
        tasks = analyze_load_tasks(project)
    except Exception as exc:
        return ValidateResult("analysis", False, [str(exc)], [])

    expected_shots = {ts.shot_id: ts for task in tasks for ts in task.shots}
    actual_shots = {s.shot_id: s for s in analysis.shots()}

    missing = sorted(set(expected_shots) - set(actual_shots))
    extra = sorted(set(actual_shots) - set(expected_shots))
    if missing:
        errors.append(f"少了这些镜头：{', '.join(missing)}")
    if extra:
        errors.append(f"多了这些不存在的镜头：{', '.join(extra)}")

    for shot_id, shot in actual_shots.items():
        task_shot = expected_shots.get(shot_id)
        if task_shot is None:
            continue
        # 本地算出的时间和质量分不允许被改
        if abs(shot.start - task_shot.start) > 0.05 or abs(shot.end - task_shot.end) > 0.05:
            errors.append(
                f"{shot_id}：时间范围被改了（任务文件是 "
                f"[{task_shot.start:.2f}, {task_shot.end:.2f}]），这两个字段不要改"
            )
        if not shot.summary.strip():
            errors.append(f"{shot_id}：summary 是空的")
        if not shot.usable:
            warnings.append(f"{shot_id}：没给 usable 区间，排片时会按整段处理")
        for lo, hi in shot.usable:
            if hi - lo < cfg.plan.min_cut:
                warnings.append(
                    f"{shot_id}：可用区间 [{lo:.2f}, {hi:.2f}] 只有 {hi - lo:.2f}s，"
                    f"短于单镜头下限 {cfg.plan.min_cut}s，排片时用不上"
                )

    try:
        manifest = ingest_load(project)
        known_clips = {c.clip_id for c in manifest.clips}
        wrong = [c.clip_id for c in analysis.clips if c.clip_id not in known_clips]
        if wrong:
            errors.append(f"这些片段 id 在 ingest.json 里不存在：{', '.join(wrong)}")
    except Exception as exc:  # ingest.json 缺失本身会在别处报，这里只提醒
        warnings.append(str(exc))

    return ValidateResult("analysis", not errors, errors, warnings)


def _check_segment_shots(project: ProjectPaths, script: Script, cfg: Config) -> list[str]:
    """核对每段指定的 shot_id 是否真实存在、可用时长够不够。

    analysis.json 还没写出来时跳过这项（写稿前就想校验格式是合理的）。

    参数：
        project: 项目路径
        script:  口播稿
        cfg:     全部配置
    返回：错误列表
    """
    if not project.analysis_json.is_file():
        return []

    try:
        analysis = models_load_json(Analysis, project.analysis_json)
    except ValidationError:
        # analysis.json 本身的问题由 validate_analysis 去报，这里不重复
        return []

    from .script import script_usable_seconds_of

    known = {s.shot_id: s for s in analysis.shots()}
    errors: list[str] = []

    for seg in script.segments:
        if not seg.shot_id:
            errors.append(
                f"第 {seg.seg_id} 段没写 shot_id。每段都要指定打算配哪个镜头，"
                f"找不到合适的镜头就把这一段删掉，不要写素材里没有的内容"
            )
            continue

        shot = known.get(seg.shot_id)
        if shot is None:
            errors.append(
                f"第 {seg.seg_id} 段的 shot_id «{seg.shot_id}» 不存在；"
                f"可选：{'、'.join(sorted(known)) or '（没有镜头）'}"
            )
            continue

        usable = script_usable_seconds_of(shot)
        if usable + 0.01 < min(seg.est_duration, cfg.plan.min_cut):
            errors.append(
                f"第 {seg.seg_id} 段要 {seg.est_duration:.1f}s，"
                f"但 «{seg.shot_id}» 只有 {usable:.1f}s 可用，配不上"
            )

    return errors


def validate_script(project: ProjectPaths, cfg: Config) -> ValidateResult:
    """校验 work/script.json。

    检查段号连续、文字非空、估时与本地算法是否接近、全片时长是否超限，
    以及每一段有没有指到一个真实存在的镜头。

    最后这条是治幻觉的：模型写过「吃完就去退杯」，可素材里根本没有退杯子的画面，
    它自己给的 visual_hint 还是「店员分装烤肠」，自相矛盾。逼它为每段写一个
    `shot_id`，并在这里核对镜头是否存在、素材够不够长，能把一部分无中生有挡下来。

    参数：
        project: 项目路径
        cfg:     全部配置
    返回：ValidateResult
    """
    errors: list[str] = []
    warnings: list[str] = []

    if not project.script_json.is_file():
        return ValidateResult(
            "script",
            False,
            [f"文件不存在：{project.script_json}。请先按 prompts/write_script.md 写。"],
            [],
        )

    try:
        script = models_load_json(Script, project.script_json)
    except ValidationError as exc:
        return ValidateResult("script", False, _format_validation_error(exc), [])

    for seg in script.segments:
        local = script_estimate_duration(seg.text, script.chars_per_sec)
        if abs(local - seg.est_duration) > 0.6:
            warnings.append(
                f"第 {seg.seg_id} 段 est_duration 写的是 {seg.est_duration:.1f}s，"
                f"按 {script.chars_per_sec} 字/秒算应该是 {local:.1f}s；"
                f"以本地估算为准，plan 之前会自动改掉"
            )
        if not seg.visual_hint.strip():
            warnings.append(f"第 {seg.seg_id} 段没写 visual_hint，排片时少一条线索")

    errors += _check_segment_shots(project, script, cfg)
    warnings += script_check_duration(script, cfg.script)
    if script.total_duration() > cfg.script.max_duration:
        errors.append(
            f"全片预计 {script.total_duration():.1f}s，超过上限 {cfg.script.max_duration}s"
        )

    return ValidateResult("script", not errors, errors, warnings)


def validate_edl(project: ProjectPaths, cfg: Config) -> ValidateResult:
    """校验 work/edl.json。

    结构校验之外，跑一遍 plan 的全部硬规则（可用区间、单镜头时长、
    镜头复用、每段画面与朗读时长的差）。

    参数：
        project: 项目路径
        cfg:     全部配置
    返回：ValidateResult
    """
    warnings: list[str] = []

    if not project.edl_json.is_file():
        return ValidateResult(
            "edl",
            False,
            [f"文件不存在：{project.edl_json}。请先按 prompts/plan_edl.md 写。"],
            [],
        )

    try:
        edl = models_load_json(Edl, project.edl_json)
    except ValidationError as exc:
        return ValidateResult("edl", False, _format_validation_error(exc), [])

    missing: list[str] = []
    if not project.analysis_json.is_file():
        missing.append(f"缺少 {project.analysis_json.name}，无法校验镜头是否存在")
    if not project.script_json.is_file():
        missing.append(f"缺少 {project.script_json.name}，无法校验段落时长")
    if missing:
        return ValidateResult("edl", False, missing, [])

    try:
        analysis = models_load_json(Analysis, project.analysis_json)
        script = models_load_json(Script, project.script_json)
    except ValidationError as exc:
        return ValidateResult(
            "edl", False, ["analysis.json 或 script.json 本身不合法："] + _format_validation_error(exc), []
        )

    issues = plan_validate(edl, script, analysis, cfg.plan)
    errors = [str(issue) for issue in issues]

    total = edl.duration()
    if total > cfg.script.max_duration:
        errors.append(f"全片画面 {total:.1f}s，超过上限 {cfg.script.max_duration}s")
    elif total > cfg.script.target_duration * 1.3:
        warnings.append(f"全片画面 {total:.1f}s，明显超过目标 {cfg.script.target_duration}s")

    return ValidateResult("edl", not errors, errors, warnings)


def validate_run(name: str, project: ProjectPaths, cfg: Config) -> ValidateResult:
    """按名称跑对应的校验。

    参数：
        name:    analysis | script | edl
        project: 项目路径
        cfg:     全部配置
    返回：ValidateResult
    抛出：KeyError（名称不认识）
    """
    table = {
        "analysis": validate_analysis,
        "script": validate_script,
        "edl": validate_edl,
    }
    if name not in table:
        raise KeyError(f"未知校验目标 «{name}»，可选：{', '.join(VALIDATE_NAMES)}")
    return table[name](project, cfg)


def validate_all(project: ProjectPaths, cfg: Config) -> list[ValidateResult]:
    """依次校验三个文件，用于 render 前的总检查。"""
    return [validate_run(name, project, cfg) for name in VALIDATE_NAMES]


__all__ = [
    "VALIDATE_NAMES",
    "ValidateResult",
    "validate_all",
    "validate_analysis",
    "validate_edl",
    "validate_run",
    "validate_script",
]
