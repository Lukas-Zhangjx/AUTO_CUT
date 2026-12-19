"""数据模型：所有落盘 JSON 的唯一定义处。

本模块是整个流水线的数据契约，不依赖任何其他 autocut 模块。
时间统一用秒（float），相对于代理文件的开头。

落盘文件与模型的对应关系：
    work/ingest.json    → IngestManifest
    work/tasks/<id>.json→ ShotTask
    work/analysis.json  → Analysis
    work/script.json    → Script
    work/edl.json       → Edl
"""

from __future__ import annotations

from enum import Enum
from pathlib import Path
from typing import Annotated, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# 时间戳：非负秒数
Seconds = Annotated[float, Field(ge=0.0)]

_T = TypeVar("_T", bound=BaseModel)


class ShotRole(str, Enum):
    """镜头在成片里的推荐用途。"""

    OPENING = "opening"      # 开场
    DETAIL = "detail"        # 细节
    TRANSITION = "transition"  # 过渡
    ENDING = "ending"        # 结尾


class Transition(str, Enum):
    """段落之间的转场方式。"""

    CUT = "cut"      # 硬切
    XFADE = "xfade"  # 交叉淡化


class _Base(BaseModel):
    """项目内所有模型的基类：禁止多余字段，保证 AI 写错字段名时报错而不是静默丢弃。"""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


# --------------------------------------------------------------------------
# ingest：导入与标准化的产物
# --------------------------------------------------------------------------


class ClipMedia(_Base):
    """单个素材片段的媒体信息与代理文件位置。"""

    clip_id: str = Field(description="片段 id，按排序生成，如 c01")
    file: str = Field(description="clips/ 下的原始文件名")
    order: int | None = Field(default=None, description="文件名里的序号，没有则为 None")
    description: str = Field(description="文件名里的描述，去掉序号和扩展名")
    duration: Seconds = Field(description="代理文件时长")
    source_width: int
    source_height: int
    source_fps: float
    rotation: int = Field(default=0, description="原始文件的旋转角，ffprobe 读出")
    is_hdr: bool = Field(default=False, description="是否需要 tone mapping")
    proxy: str = Field(description="代理文件相对项目根目录的路径")
    source_hash: str = Field(description="原始文件内容 hash，用于缓存失效判断")


class IngestManifest(_Base):
    """work/ingest.json：所有片段的导入结果。"""

    version: int = 1
    width: int = Field(description="代理文件宽")
    height: int = Field(description="代理文件高")
    fps: int
    clips: list[ClipMedia] = Field(default_factory=list)

    def clip_by_id(self, clip_id: str) -> ClipMedia | None:
        """按 clip_id 找片段，找不到返回 None。"""
        return next((c for c in self.clips if c.clip_id == clip_id), None)


# --------------------------------------------------------------------------
# analyze：画面理解的产物
# --------------------------------------------------------------------------


class FrameRef(_Base):
    """一张抽出来的关键帧。"""

    path: str = Field(description="缩略图相对项目根目录的路径")
    time: Seconds = Field(description="该帧在代理文件里的时间戳")


class ShotMetrics(_Base):
    """本地算出的画面质量分，0 到 1，越小越好。"""

    blur: float = Field(ge=0.0, le=1.0, description="模糊分，拉普拉斯方差归一化")
    shake: float = Field(ge=0.0, le=1.0, description="抖动分，相邻帧差归一化")


class Shot(_Base):
    """一个镜头：本地切分得到时间范围和质量分，AI 补充语义字段。"""

    shot_id: str = Field(description="镜头 id，如 c02_s1")
    start: Seconds
    end: Seconds
    usable: list[tuple[Seconds, Seconds]] = Field(
        default_factory=list,
        description="可用区间，去掉开头晃动、对焦中等废片部分",
    )
    summary: str = Field(default="", description="画面描述，一句话")
    tags: list[str] = Field(default_factory=list)
    role: list[ShotRole] = Field(default_factory=list, description="推荐用途")
    focus_x: float = Field(default=0.5, ge=0.0, le=1.0, description="主体横向位置，0 左 1 右")
    blur: float = Field(default=0.0, ge=0.0, le=1.0)
    shake: float = Field(default=0.0, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _check_ranges(self) -> Shot:
        """镜头时间必须递增，可用区间必须落在镜头内。"""
        if self.end <= self.start:
            raise ValueError(f"{self.shot_id}: end({self.end}) 必须大于 start({self.start})")
        for lo, hi in self.usable:
            if hi <= lo:
                raise ValueError(f"{self.shot_id}: 可用区间 [{lo}, {hi}] 的上界必须大于下界")
            # 留 1 帧（约 0.034s）的浮点容差，避免 AI 写 end 时四舍五入被判越界
            if lo < self.start - 0.04 or hi > self.end + 0.04:
                raise ValueError(
                    f"{self.shot_id}: 可用区间 [{lo}, {hi}] 超出镜头范围 "
                    f"[{self.start}, {self.end}]"
                )
        return self

    def usable_or_full(self) -> list[tuple[float, float]]:
        """返回可用区间；AI 没给时退化为整个镜头，保证排片始终有区间可用。"""
        return self.usable or [(self.start, self.end)]

    def contains(self, t_in: float, t_out: float, tol: float = 0.04) -> bool:
        """判断 [t_in, t_out] 是否完整落在某一段可用区间里。"""
        return any(lo - tol <= t_in and t_out <= hi + tol for lo, hi in self.usable_or_full())


class AnalyzedClip(_Base):
    """analysis.json 里的一个片段及其镜头。"""

    clip_id: str
    file: str
    order: int | None = None
    description: str
    duration: Seconds
    shots: list[Shot] = Field(min_length=1)


class Analysis(_Base):
    """work/analysis.json：镜头清单，AI 看图后产出。"""

    clips: list[AnalyzedClip] = Field(min_length=1)

    def shots(self) -> list[Shot]:
        """展平所有片段的镜头，顺序与文件顺序一致。"""
        return [shot for clip in self.clips for shot in clip.shots]

    def shot_by_id(self, shot_id: str) -> Shot | None:
        """按 shot_id 找镜头，找不到返回 None。"""
        return next((s for s in self.shots() if s.shot_id == shot_id), None)

    def clip_of_shot(self, shot_id: str) -> AnalyzedClip | None:
        """找出镜头所属的片段，render 需要据此定位代理文件。"""
        for clip in self.clips:
            if any(s.shot_id == shot_id for s in clip.shots):
                return clip
        return None


# --------------------------------------------------------------------------
# analyze：Agent 模式的任务文件
# --------------------------------------------------------------------------


class ShotTask(_Base):
    """work/tasks/<clip_id>.json：交给 Claude Code 看图的任务说明。

    Agent 模式下 prepare 生成这些文件，Claude 读完后写 analysis.json。
    """

    clip_id: str
    file: str
    order: int | None = None
    description: str = Field(description="文件名描述，画面理解的主要依据")
    duration: Seconds
    prompt_file: str = Field(default="prompts/analyze_shot.md")
    shots: list[ShotTaskShot] = Field(min_length=1)
    output_fields: list[str] = Field(
        default_factory=lambda: ["summary", "tags", "role", "usable", "focus_x"],
        description="需要 AI 填写的字段，其余字段 prepare 已填好",
    )


class ShotTaskShot(_Base):
    """任务文件里的一个镜头：已有的客观信息 + 要看的帧图。"""

    shot_id: str
    start: Seconds
    end: Seconds
    blur: float
    shake: float
    frames: list[FrameRef] = Field(min_length=1)


# --------------------------------------------------------------------------
# script：口播稿
# --------------------------------------------------------------------------


class ScriptSegment(_Base):
    """口播稿的一段：一句话配一组画面。"""

    seg_id: int = Field(ge=1)
    text: str = Field(min_length=1)
    est_duration: float = Field(gt=0.0, description="预计朗读时长，按 chars_per_sec 估算")
    visual_hint: str = Field(default="", description="这一段想配的画面类型")
    shot_id: str = Field(
        default="",
        description=(
            "这一段打算配哪个镜头。写稿时就要指定，逼模型为每句话找到真实存在的画面；"
            "空字符串表示没指定，校验时会报出来"
        ),
    )


class Script(_Base):
    """work/script.json：按段落拆好的中文口播稿。"""

    title: str
    style: str = "default"
    chars_per_sec: float = Field(default=4.0, gt=0.0)
    segments: list[ScriptSegment] = Field(min_length=1)

    @field_validator("segments")
    @classmethod
    def _check_seg_ids(cls, segments: list[ScriptSegment]) -> list[ScriptSegment]:
        """段号必须从 1 开始连续递增，否则 script.md 回填会错位。"""
        expected = list(range(1, len(segments) + 1))
        actual = [s.seg_id for s in segments]
        if actual != expected:
            raise ValueError(f"段号必须从 1 连续递增，实际是 {actual}")
        return segments

    def total_duration(self) -> float:
        """全片预计时长。"""
        return sum(s.est_duration for s in self.segments)

    def segment_by_id(self, seg_id: int) -> ScriptSegment | None:
        """按段号取段落，找不到返回 None。"""
        return next((s for s in self.segments if s.seg_id == seg_id), None)


# --------------------------------------------------------------------------
# plan：剪辑决策表
# --------------------------------------------------------------------------


class Cut(_Base):
    """一个 cut：从某个镜头的 in 点切到 out 点。

    in / out 是 Python 关键字和内建名，字段用 in_ / out_，JSON 里仍是 in / out。
    """

    shot_id: str
    in_: float = Field(alias="in", ge=0.0)
    out_: float = Field(alias="out", gt=0.0)

    @model_validator(mode="after")
    def _check_order(self) -> Cut:
        """out 必须大于 in。"""
        if self.out_ <= self.in_:
            raise ValueError(f"{self.shot_id}: out({self.out_}) 必须大于 in({self.in_})")
        return self

    @property
    def duration(self) -> float:
        """这个 cut 的时长。"""
        return self.out_ - self.in_


class EdlSegment(_Base):
    """剪辑决策表的一段：对应口播稿的同号段落。"""

    seg_id: int = Field(ge=1)
    cuts: list[Cut] = Field(min_length=1)
    transition: Transition = Transition.CUT
    reason: str = Field(default="", description="一句话说明为什么这么选")

    def duration(self) -> float:
        """这一段画面总时长。"""
        return sum(c.duration for c in self.cuts)


class Edl(_Base):
    """work/edl.json：剪辑决策表，render 的唯一输入。"""

    version: int = 1
    target_duration: float = Field(gt=0.0)
    segments: list[EdlSegment] = Field(min_length=1)

    def duration(self) -> float:
        """全片画面总时长。"""
        return sum(s.duration() for s in self.segments)

    def segment_by_id(self, seg_id: int) -> EdlSegment | None:
        """按段号取段落，找不到返回 None。"""
        return next((s for s in self.segments if s.seg_id == seg_id), None)


# ShotTask 里前向引用了 ShotTaskShot，定义完后重建
ShotTask.model_rebuild()


# --------------------------------------------------------------------------
# 落盘与读取
# --------------------------------------------------------------------------


def models_dump_json(model: BaseModel, path: Path) -> None:
    """把模型写成格式化 JSON。

    参数：
        model: 任意 Pydantic 模型
        path:  目标文件，父目录会自动创建
    返回：无
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # by_alias 保证 Cut 写出的是 in / out 而不是 in_ / out_
    path.write_text(
        model.model_dump_json(indent=2, by_alias=True, exclude_none=False) + "\n",
        encoding="utf-8",
    )


def models_load_json(model_cls: type[_T], path: Path) -> _T:
    """读取并校验 JSON 文件。

    参数：
        model_cls: 目标模型类
        path:      JSON 文件
    返回：校验后的模型实例
    抛出：FileNotFoundError（文件不存在）、pydantic.ValidationError（格式不对）
    """
    return model_cls.model_validate_json(path.read_text(encoding="utf-8"))


def models_schema(name: str) -> dict:
    """按名称返回 JSON Schema，供 `autocut schema` 和 API 模式结构化输出使用。

    参数：
        name: analysis | script | edl | task | ingest
    返回：JSON Schema dict
    抛出：KeyError（名称不认识）
    """
    table: dict[str, type[BaseModel]] = {
        "analysis": Analysis,
        "script": Script,
        "edl": Edl,
        "task": ShotTask,
        "ingest": IngestManifest,
    }
    if name not in table:
        raise KeyError(f"未知 schema «{name}»，可选：{', '.join(table)}")
    return table[name].model_json_schema(by_alias=True)
