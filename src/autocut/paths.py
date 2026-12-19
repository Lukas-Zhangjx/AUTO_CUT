"""项目路径解析：把「项目名」变成一组确定的目录和文件路径。

单个项目运行后的目录结构：
    projects/2026-12-supermarkt/
    ├── brief.txt
    ├── clips/
    ├── cache/        # proxy/、frames/、分析缓存
    ├── work/         # ingest.json、analysis.json、script.json、edl.json、tasks/
    ├── review/       # script.md、plan.md、preview.mp4
    └── output/       # rough_cut.mp4、script.md、script.srt、edl.json

依赖：config（读 projects_dir）。不依赖任何流水线模块。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

VIDEO_SUFFIXES = (".mp4", ".mov", ".m4v")

# 配音音频支持的格式；m4a 是 iPhone 语音备忘录和剪映导出的默认格式
AUDIO_SUFFIXES = (".m4a", ".mp3", ".wav", ".aac", ".flac")


class ProjectNotFoundError(FileNotFoundError):
    """项目文件夹不存在时抛出，消息里带上已有项目列表。"""


@dataclass(frozen=True)
class ProjectPaths:
    """一个项目的全部路径。所有字段都是绝对路径。"""

    root: Path

    # ---- 目录 ----
    @property
    def clips(self) -> Path:
        """原始素材目录，只读，流水线绝不改动里面的文件。"""
        return self.root / "clips"

    @property
    def cache(self) -> Path:
        return self.root / "cache"

    @property
    def proxy_dir(self) -> Path:
        return self.cache / "proxy"

    @property
    def frames_dir(self) -> Path:
        return self.cache / "frames"

    @property
    def analysis_cache_dir(self) -> Path:
        return self.cache / "analysis"

    @property
    def work(self) -> Path:
        return self.root / "work"

    @property
    def tasks_dir(self) -> Path:
        return self.work / "tasks"

    @property
    def voice(self) -> Path:
        """按段落放的配音音频，文件名就是段号：01.m4a、02.wav……"""
        return self.root / "voice"

    @property
    def review(self) -> Path:
        return self.root / "review"

    @property
    def output(self) -> Path:
        return self.root / "output"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    # ---- 文件 ----
    @property
    def brief(self) -> Path:
        return self.root / "brief.txt"

    @property
    def config(self) -> Path:
        """项目内可选的配置覆盖文件。"""
        return self.root / "config.toml"

    @property
    def ingest_json(self) -> Path:
        return self.work / "ingest.json"

    @property
    def analysis_json(self) -> Path:
        return self.work / "analysis.json"

    @property
    def script_json(self) -> Path:
        return self.work / "script.json"

    @property
    def edl_json(self) -> Path:
        return self.work / "edl.json"

    @property
    def review_script_md(self) -> Path:
        return self.review / "script.md"

    @property
    def review_plan_md(self) -> Path:
        return self.review / "plan.md"

    @property
    def review_preview(self) -> Path:
        return self.review / "preview.mp4"

    @property
    def out_video(self) -> Path:
        return self.output / "rough_cut.mp4"

    @property
    def out_script_md(self) -> Path:
        return self.output / "script.md"

    @property
    def out_srt(self) -> Path:
        return self.output / "script.srt"

    @property
    def out_edl(self) -> Path:
        return self.output / "edl.json"

    @property
    def usage_log(self) -> Path:
        return self.logs / "usage.jsonl"

    def rel(self, path: Path) -> str:
        """把绝对路径转成相对项目根目录的路径字符串，用于写进 JSON。"""
        return str(Path(path).resolve().relative_to(self.root.resolve()))

    def abs(self, rel_path: str) -> Path:
        """把 JSON 里的相对路径还原成绝对路径。"""
        return self.root / rel_path

    def make_dirs(self) -> None:
        """创建流水线需要的所有目录（已存在则跳过）。"""
        for d in (
            self.clips,
            self.proxy_dir,
            self.frames_dir,
            self.analysis_cache_dir,
            self.tasks_dir,
            self.voice,
            self.review,
            self.output,
            self.logs,
        ):
            d.mkdir(parents=True, exist_ok=True)


def paths_projects_root(projects_dir: str) -> Path:
    """把配置里的 projects_dir 解析成绝对路径，支持 ~ 和相对路径。"""
    return Path(projects_dir).expanduser().resolve()


def paths_list_projects(projects_dir: str) -> list[str]:
    """列出 projects_dir 下所有看起来像项目的文件夹名（含 clips/ 子目录的）。"""
    root = paths_projects_root(projects_dir)
    if not root.is_dir():
        return []
    names = [p.name for p in sorted(root.iterdir()) if p.is_dir() and (p / "clips").is_dir()]
    return names


def paths_resolve_project(name: str, projects_dir: str) -> ProjectPaths:
    """把项目名或完整路径解析成 ProjectPaths。

    参数：
        name:         项目文件夹名，或一个完整/相对路径
        projects_dir: 配置里的素材项目根目录
    返回：ProjectPaths
    抛出：ProjectNotFoundError（找不到时，消息里列出已有项目）
    """
    # 只有明确带路径分隔符或 ~ 时才按路径解释：否则在仓库根目录跑
    # `autocut run projects` 会误把 ./projects 当成项目本身
    looks_like_path = name.startswith(("~", "/", "./", "../")) or "/" in name
    candidate = Path(name).expanduser()
    if looks_like_path and candidate.is_dir():
        return ProjectPaths(root=candidate.resolve())

    root = paths_projects_root(projects_dir) / name
    if root.is_dir():
        return ProjectPaths(root=root)

    existing = paths_list_projects(projects_dir)
    hint = "、".join(existing) if existing else "（还没有项目，用 autocut new <名称> 新建）"
    raise ProjectNotFoundError(f"找不到项目 «{name}»。已有项目：{hint}")


def paths_create_project(name: str, projects_dir: str) -> ProjectPaths:
    """新建项目文件夹和空的 brief.txt。

    参数：
        name:         项目名
        projects_dir: 素材项目根目录
    返回：ProjectPaths
    抛出：FileExistsError（同名项目已存在）
    """
    root = paths_projects_root(projects_dir) / name
    if root.exists():
        raise FileExistsError(f"项目 «{name}» 已存在：{root}")

    project = ProjectPaths(root=root)
    project.make_dirs()
    project.brief.write_text(
        "主题：\n想讲的点：\n风格：\n目标时长：\n",
        encoding="utf-8",
    )
    return project


def paths_find_clips(project: ProjectPaths) -> list[Path]:
    """列出 clips/ 下所有支持的视频文件，按文件名排序。

    排序规则就是文件名的自然顺序，序号写在文件名开头时即为建议顺序。
    """
    if not project.clips.is_dir():
        return []
    return sorted(
        p
        for p in project.clips.iterdir()
        if p.is_file() and p.suffix.lower() in VIDEO_SUFFIXES and not p.name.startswith(".")
    )
