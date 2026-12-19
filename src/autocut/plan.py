"""plan：生成并校验剪辑决策表（EDL）。

AI 为每一段口播挑 1 到 3 个镜头、给出入点出点，本模块负责：
    1. 组织交给 AI 的上下文
    2. 规则校验，不通过就把具体错误回传给 AI 重试
    3. 仍然不通过时按比例自动修正，并标出哪些段被改过
    4. 不调 AI 的贪心排片，用于自测和降级

依赖：config、models、paths、script。不依赖 llm / render。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .config import Config, PlanConfig
from .models import (
    Analysis,
    Cut,
    Edl,
    EdlSegment,
    Script,
    Shot,
    ShotRole,
    Transition,
    models_dump_json,
    models_load_json,
)
from .paths import ProjectPaths

# 同一段里最多放几个镜头
_MAX_CUTS_PER_SEGMENT = 3


class PlanError(RuntimeError):
    """plan 阶段的可读错误。"""


@dataclass(frozen=True)
class PlanIssue:
    """一条校验错误：定位到段和 cut，便于回传给 AI。"""

    seg_id: int
    cut_index: int | None
    rule: str
    message: str

    def __str__(self) -> str:
        where = f"第 {self.seg_id} 段"
        if self.cut_index is not None:
            where += f" 第 {self.cut_index + 1} 个 cut"
        return f"{where}：{self.message}（规则：{self.rule}）"


def plan_context(script: Script, analysis: Analysis, cfg: Config) -> dict:
    """组织交给 AI 排片的上下文（不带图）。

    参数：
        script:   口播稿
        analysis: 镜头清单
        cfg:      全部配置
    返回：可直接序列化进 prompt 的 dict
    """
    shots = [
        {
            "shot_id": s.shot_id,
            "summary": s.summary,
            "tags": s.tags,
            "role": [r.value for r in s.role],
            "usable": [[round(lo, 2), round(hi, 2)] for lo, hi in s.usable_or_full()],
            "blur": s.blur,
            "shake": s.shake,
        }
        for s in analysis.shots()
    ]
    segments = [
        {
            "seg_id": seg.seg_id,
            "text": seg.text,
            "est_duration": seg.est_duration,
            "visual_hint": seg.visual_hint,
            # 写稿时就为这段挑好的镜头；没有特别理由就用它，保证画面和文字是对的
            "intended_shot_id": seg.shot_id,
        }
        for seg in script.segments
    ]
    return {
        "segments": segments,
        "shots": shots,
        "rules": {
            "min_cut": cfg.plan.min_cut,
            "max_cut": cfg.plan.max_cut,
            "max_cuts_per_segment": _MAX_CUTS_PER_SEGMENT,
            "seg_tolerance": cfg.plan.seg_tolerance,
            "reuse_shots": cfg.plan.reuse_shots,
        },
        "target_duration": cfg.script.target_duration,
    }


# --------------------------------------------------------------------------
# 校验
# --------------------------------------------------------------------------


def plan_validate(
    edl: Edl,
    script: Script,
    analysis: Analysis,
    cfg: PlanConfig,
) -> list[PlanIssue]:
    """按硬性规则校验 EDL。

    校验项：
        1. 段号必须和口播稿一一对应
        2. 入点和出点必须落在镜头的可用区间内
        3. 单个镜头不短于 min_cut、不长于 max_cut
           （该段本身就短于 min_cut 时，按该段时长放宽，否则无解）
        4. 同一镜头默认不重复使用
        5. 每段画面时长与朗读时长相差不超过 seg_tolerance
        6. 每段最多 _MAX_CUTS_PER_SEGMENT 个镜头

    参数：
        edl:      剪辑决策表
        script:   口播稿
        analysis: 镜头清单
        cfg:      plan 配置
    返回：PlanIssue 列表，空列表表示通过
    """
    issues: list[PlanIssue] = []

    script_ids = [s.seg_id for s in script.segments]
    edl_ids = [s.seg_id for s in edl.segments]
    if edl_ids != script_ids:
        issues.append(
            PlanIssue(
                seg_id=0,
                cut_index=None,
                rule="seg_ids",
                message=f"EDL 段号 {edl_ids} 与口播稿段号 {script_ids} 不一致",
            )
        )
        # 段号对不上时后面的逐段校验没有意义
        return issues

    used: dict[str, int] = {}

    for seg in edl.segments:
        target = script.segment_by_id(seg.seg_id)
        if target is None:  # 上面已保证一致，这里只是兜底
            continue

        if len(seg.cuts) > _MAX_CUTS_PER_SEGMENT:
            issues.append(
                PlanIssue(
                    seg_id=seg.seg_id,
                    cut_index=None,
                    rule="max_cuts_per_segment",
                    message=f"用了 {len(seg.cuts)} 个镜头，最多 {_MAX_CUTS_PER_SEGMENT} 个",
                )
            )

        for i, cut in enumerate(seg.cuts):
            shot = analysis.shot_by_id(cut.shot_id)
            if shot is None:
                issues.append(
                    PlanIssue(
                        seg_id=seg.seg_id,
                        cut_index=i,
                        rule="shot_exists",
                        message=f"镜头 «{cut.shot_id}» 在 analysis.json 里不存在",
                    )
                )
                continue

            if not shot.contains(cut.in_, cut.out_):
                usable = ", ".join(f"[{lo:.2f}, {hi:.2f}]" for lo, hi in shot.usable_or_full())
                issues.append(
                    PlanIssue(
                        seg_id=seg.seg_id,
                        cut_index=i,
                        rule="usable_range",
                        message=(
                            f"{cut.shot_id} 的 [{cut.in_:.2f}, {cut.out_:.2f}] "
                            f"不在可用区间 {usable} 内"
                        ),
                    )
                )

            # 段落本身短于 min_cut 时按段长放宽，否则这条规则无解
            min_allowed = min(cfg.min_cut, target.est_duration)
            if cut.duration < min_allowed - 0.01:
                issues.append(
                    PlanIssue(
                        seg_id=seg.seg_id,
                        cut_index=i,
                        rule="min_cut",
                        message=f"{cut.shot_id} 只有 {cut.duration:.2f}s，不足 {min_allowed:.2f}s",
                    )
                )
            if cut.duration > cfg.max_cut + 0.01:
                issues.append(
                    PlanIssue(
                        seg_id=seg.seg_id,
                        cut_index=i,
                        rule="max_cut",
                        message=f"{cut.shot_id} 有 {cut.duration:.2f}s，超过 {cfg.max_cut:.2f}s",
                    )
                )

            used[cut.shot_id] = used.get(cut.shot_id, 0) + 1
            if not cfg.reuse_shots and used[cut.shot_id] == 2:
                issues.append(
                    PlanIssue(
                        seg_id=seg.seg_id,
                        cut_index=i,
                        rule="reuse_shots",
                        message=f"镜头 «{cut.shot_id}» 被重复使用",
                    )
                )

        drift = seg.duration() - target.est_duration
        if abs(drift) > cfg.seg_tolerance + 0.01:
            issues.append(
                PlanIssue(
                    seg_id=seg.seg_id,
                    cut_index=None,
                    rule="seg_tolerance",
                    message=(
                        f"画面 {seg.duration():.2f}s 与朗读 {target.est_duration:.2f}s "
                        f"相差 {drift:+.2f}s，超过 ±{cfg.seg_tolerance}s"
                    ),
                )
            )

    return issues


def plan_issues_text(issues: list[PlanIssue]) -> str:
    """把校验错误拼成可读文本，用于回传给 AI 或打印给用户。"""
    if not issues:
        return "校验通过"
    return "\n".join(f"- {issue}" for issue in issues)


# --------------------------------------------------------------------------
# 自动修正
# --------------------------------------------------------------------------


def _fit_cut(shot: Shot, want: float, cfg: PlanConfig, start_hint: float | None = None) -> Cut | None:
    """在某个镜头的可用区间里切出一段尽量接近 want 秒的 cut。

    参数：
        shot:       镜头
        want:       想要的时长
        cfg:        plan 配置
        start_hint: 希望的起点；None 时取区间中段偏前的位置
    返回：Cut，找不到足够长的区间时返回 None
    """
    want = min(max(want, 0.1), cfg.max_cut)
    best: tuple[float, float] | None = None

    for lo, hi in shot.usable_or_full():
        span = hi - lo
        if span <= 0:
            continue
        take = min(want, span)
        if best is None or take > (best[1] - best[0]):
            if start_hint is not None and lo <= start_hint <= hi - take:
                best = (start_hint, start_hint + take)
            else:
                # 稍微避开区间开头，开头更容易有残留的晃动
                offset = min((span - take) / 3, 0.5)
                best = (lo + offset, lo + offset + take)

    if best is None:
        return None
    return Cut(shot_id=shot.shot_id, **{"in": round(best[0], 3), "out": round(best[1], 3)})


def plan_autofix(
    edl: Edl,
    script: Script,
    analysis: Analysis,
    cfg: PlanConfig,
) -> tuple[Edl, list[int]]:
    """按比例修正时长对不上的段落，返回修正后的 EDL 和被改过的段号。

    只动时长，不换镜头：把该段每个 cut 按同一比例伸缩，再夹回可用区间。
    夹回之后仍然差太多的段落会出现在返回的段号列表里，由 review 标出来。

    参数：
        edl:      剪辑决策表
        script:   口播稿
        analysis: 镜头清单
        cfg:      plan 配置
    返回：(修正后的 Edl, 被改过的段号)
    """
    fixed_segments: list[EdlSegment] = []
    touched: list[int] = []

    for seg in edl.segments:
        target = script.segment_by_id(seg.seg_id)
        if target is None:
            fixed_segments.append(seg)
            continue

        drift = seg.duration() - target.est_duration
        if abs(drift) <= cfg.seg_tolerance:
            fixed_segments.append(seg)
            continue

        ratio = target.est_duration / max(seg.duration(), 0.001)
        new_cuts: list[Cut] = []
        for cut in seg.cuts:
            shot = analysis.shot_by_id(cut.shot_id)
            if shot is None:
                new_cuts.append(cut)
                continue
            want = min(max(cut.duration * ratio, 0.1), cfg.max_cut)
            fitted = _fit_cut(shot, want, cfg, start_hint=cut.in_)
            new_cuts.append(fitted or cut)

        fixed_segments.append(
            EdlSegment(
                seg_id=seg.seg_id,
                cuts=new_cuts,
                transition=seg.transition,
                reason=seg.reason,
            )
        )
        touched.append(seg.seg_id)

    return (
        Edl(
            version=edl.version,
            target_duration=edl.target_duration,
            segments=fixed_segments,
        ),
        touched,
    )


# --------------------------------------------------------------------------
# 本地贪心排片（不调 AI）
# --------------------------------------------------------------------------


def _shot_score(shot: Shot, want_role: ShotRole | None, wanted_text: str = "") -> float:
    """给镜头打分，越小越优先。

    依次考虑：画面说明跟这一段文字对不对得上、角色是否匹配、画质分。
    语义匹配权重最高——配错画面比画面糊更难接受。

    参数：
        shot:        候选镜头
        want_role:   这一段希望的角色（开场/结尾），没有就传 None
        wanted_text: 这一段的文字和画面提示，用来做语义匹配
    返回：分数，越小越优先
    """
    score = shot.blur + shot.shake
    if want_role is not None and want_role in shot.role:
        score -= 1.0
    if wanted_text and _text_overlaps(shot, wanted_text):
        score -= 3.0
    return score


def _text_overlaps(shot: Shot, wanted_text: str) -> bool:
    """镜头的描述或标签是否出现在这一段文字里。

    只做朴素的包含判断：本地排片没有语义模型，而 draft 模式下段落文字
    往往就是镜头描述本身，这点匹配已经够把画面跟文字对上了。
    """
    if shot.summary and shot.summary in wanted_text:
        return True
    return any(tag and tag in wanted_text for tag in shot.tags)


def _usable_length(shot: Shot) -> float:
    """镜头最长可用区间的长度。"""
    return max((hi - lo for lo, hi in shot.usable_or_full()), default=0.0)


def plan_draft(script: Script, analysis: Analysis, cfg: Config) -> Edl:
    """不调用 AI，用贪心算法排一份 EDL。

    每段按 est_duration 决定要几个镜头，优先挑画质好、还没用过的镜头；
    镜头不够时允许重复使用，并保证每段时长对齐朗读时长。
    用于自测、`--draft` 和 AI 失败时的降级，正式出片应由 AI 排。

    参数：
        script:   口播稿
        analysis: 镜头清单
        cfg:      全部配置
    返回：Edl
    抛出：PlanError（一个可用镜头都没有）
    """
    shots = analysis.shots()
    if not shots:
        raise PlanError("analysis.json 里没有任何镜头")

    plan_cfg = cfg.plan
    used: set[str] = set()
    segments: list[EdlSegment] = []

    for i, seg in enumerate(script.segments):
        target = seg.est_duration
        # 一段最多 3 个镜头，且每个镜头不超过 max_cut
        n = min(_MAX_CUTS_PER_SEGMENT, max(1, int(-(-target // plan_cfg.max_cut))))
        # 拆得太碎会让每个 cut 短于 min_cut
        while n > 1 and target / n < plan_cfg.min_cut:
            n -= 1

        want_role = ShotRole.OPENING if i == 0 else (
            ShotRole.ENDING if i == len(script.segments) - 1 else None
        )
        # 文字加画面提示一起拿去跟镜头描述比，让画面尽量跟内容对上
        wanted_text = f"{seg.text} {seg.visual_hint}"

        cuts: list[Cut] = []
        remaining = target
        for k in range(n):
            want = remaining / (n - k)
            candidates = [
                s
                for s in shots
                if (s.shot_id not in used or plan_cfg.reuse_shots)
                and _usable_length(s) >= min(want, plan_cfg.min_cut) - 0.01
                and s.shot_id not in {c.shot_id for c in cuts}
            ]
            if not candidates:
                # 镜头用完了就允许复用，总比排不出来好
                candidates = [s for s in shots if s.shot_id not in {c.shot_id for c in cuts}]
            if not candidates:
                candidates = shots

            pick = min(candidates, key=lambda s: _shot_score(s, want_role, wanted_text))
            cut = _fit_cut(pick, want, plan_cfg)
            if cut is None:
                continue
            cuts.append(cut)
            used.add(pick.shot_id)
            remaining -= cut.duration

        if not cuts:
            raise PlanError(f"第 {seg.seg_id} 段排不出任何镜头，素材可能太短")

        segments.append(
            EdlSegment(
                seg_id=seg.seg_id,
                cuts=cuts,
                transition=Transition(cfg.render.transition) if i > 0 else Transition.CUT,
                reason="本地贪心排片：按画质分和角色匹配挑选",
            )
        )

    draft = Edl(
        target_duration=float(cfg.script.target_duration),
        segments=segments,
    )
    # 贪心切出来的时长可能和朗读差一点，统一用自动修正收口
    fixed, _ = plan_autofix(draft, script, analysis, plan_cfg)
    return fixed


# --------------------------------------------------------------------------
# 落盘
# --------------------------------------------------------------------------


def plan_save(edl: Edl, path: Path) -> None:
    """把 EDL 写成 JSON。"""
    models_dump_json(edl, path)


def plan_load(project: ProjectPaths) -> Edl:
    """读取 work/edl.json。

    抛出：PlanError（文件不存在，提示先跑哪一步）
    """
    if not project.edl_json.is_file():
        raise PlanError(
            f"还没有 {project.edl_json.name}。Agent 模式请按 prompts/plan_edl.md 写，"
            f"API 模式请运行：autocut plan {project.root.name}"
        )
    return models_load_json(Edl, project.edl_json)
