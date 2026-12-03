# AutoCut 项目说明与开发规范

AutoCut 把一个文件夹里的多个空镜片段，自动粗剪成一条 2 分钟以内的 9:16 竖屏视频，
同时生成一份与画面逐段对齐的中文口播稿，供作者之后自己配音。

技术文档：<https://claude.ai/artifact/AL98GmKPzFWFSnAbSvvCoR>

---

# 第一部分：Agent 模式流程（Claude Code 读这里）

本仓库有两种运行模式，**Agent 模式是默认模式**：由你（仓库里的 Claude Code）直接充当 AI，
看帧图、写口播稿、排画面，不需要任何 API key。API 模式由程序调用云端模型，适合无人值守。

两种模式共用同一套本地流水线和文件格式，剪辑都由 FFmpeg 按 `edl.json` 执行，
区别只在谁来写决策文件。

## 触发说法

* 「剪 XX」「剪一下 XX 项目」→ 走完整流程，到第 5 步停下等用户确认
* 「自动剪 XX」→ 跳过人工确认，直接出片
* XX 是 `config.toml` 里 `projects_dir` 下的文件夹名；用户也可以直接给一个完整路径
* 找不到项目时，运行 `autocut projects` 列出已有项目让用户选

## 六步流程

1. 运行 `autocut prepare <项目>`：完成 ingest、切镜头、抽帧、质量分，
   并在 `work/tasks/` 下生成任务文件（每个片段一个，写明文件名描述、帧图片路径、要输出的字段）。
2. 读 `work/tasks/*.json` 里的帧图，按 `prompts/analyze_shot.md` 写 `work/analysis.json`，
   运行 `autocut validate analysis <项目>`。
3. 按 `prompts/write_script.md` 写 `work/script.json`，运行 `autocut validate script <项目>`。
4. 按 `prompts/plan_edl.md` 写 `work/edl.json`，运行 `autocut validate edl <项目>`；
   不通过就按报错修改，直到通过。
5. 运行 `autocut review <项目>` 生成审稿文件和低清预览，然后**停下来等用户**。
6. 用户确认或提出修改，改完后运行 `autocut render <项目>` 出片。

字段格式用 `autocut schema <analysis|script|edl>` 打印，不要凭记忆写字段名。

## 硬规则

* **不直接处理视频**：所有剪辑决定只写进 `work/edl.json`，由 FFmpeg 执行
* **不改动 `clips/` 里的原始文件**：所有处理都在 `cache/` 的代理文件上做
* **不跳过人工确认**：除非用户明确说「自动剪」或带 `--auto`
* **看图限制**：只看 `cache/frames/` 下的缩略图，每个镜头最多 2 张，节省订阅额度
* **不编造画面**：文件名描述是作者写的真实描述，优先采信；看图只做补充和校验

`prompts/*.md` 两种模式共用：API 模式把它们当 system prompt，Agent 模式把它们当任务说明。
风格和规则只维护一份，改规则改 prompt 文件，不要写死在代码里。

---

# 第二部分：开发规范

本规范定义本项目（Python CLI + FFmpeg 视频流水线）的开发规范，
所有人工开发与 Claude Code 辅助开发均须遵循。

## 分支规范

* 禁止直接在 `main` / `master` 分支上提交代码
* **不管是新功能、Bug 修复，还是对现有功能的调整/优化，哪怕改动很小，都必须先拉分支，禁止因为"只是小调整"就直接在 `main` 上改**
* 所有开发必须先创建功能分支：
  * 新功能：`feature/描述`，例如 `feature/ingest-hdr`
  * Bug 修复：`bugfix/描述`，例如 `bugfix/edl-duration-drift`
  * 功能调整/优化：同样用 `feature/描述`，例如 `feature/frame-count-tune`
* 完成开发并提交后，询问用户是否需要 merge 回主分支

## 编码规范

### 文件组织

* 每个独立功能模块必须有独立的 `.py` 文件
* 禁止将不同功能的代码混写在同一文件中
* 新增大功能时，必须新建对应文件，不得追加到现有功能文件里

### 模块目录结构（架构解耦）

* 代码全部放在 `src/autocut/` 下，一个流水线步骤一个模块文件：
  * `ingest.py` `analyze.py` `script.py` `plan.py` `review.py` `render.py` — 六个流水线步骤
  * `models.py` — Pydantic 数据模型，所有落盘 JSON 的唯一定义处
  * `ffmpeg.py` — 所有 FFmpeg / ffprobe 调用的唯一封装层
  * `config.py` `paths.py` `cache.py` `tasks.py` `validate.py` — 基础设施
  * `llm/` — API 模式的模型调用，`base.py` 定义接口，每个 provider 一个文件
* `cli.py` 只做「组装」：解析参数、调用各模块的公开函数、打印结果，不实现具体业务逻辑
* 模块之间只能通过公开函数交互，禁止 import 对方的私有名（`_` 开头）
* 禁止循环 import；流水线模块只能依赖基础设施模块，不得互相依赖
* 只有 `ffmpeg.py` 可以起 FFmpeg 子进程；只有 `llm/` 下的文件可以发网络请求

### 函数命名

* 公开函数格式：`模块名_功能名`，全小写，单词间用下划线
* 示例：
  * `ingest_scan_clips()` — ingest 模块扫描素材
  * `render_rough_cut()` — render 模块出成片
  * `ffmpeg_probe()` — ffmpeg 模块读取媒体信息
* 模块内部辅助函数以 `_` 开头，不对外暴露
* 禁止使用无意义的通用名称，如 `init()`、`process()`、`handle()`、`run()`

### 代码解耦

* 模块间通过函数接口通信，禁止直接访问其他模块的内部变量
* 模块级可变状态（缓存、句柄）以 `_` 开头，只能通过本模块的公开函数读写
* 跨模块传递数据只用 `models.py` 里的 Pydantic 对象或原生类型，不传裸 dict

### 注释规范

* 每个函数前必须写 docstring，说明功能、参数、返回值
* 关键逻辑行内写行注释，说明为什么这样做（尤其是 FFmpeg 参数和画面计算）
* 模块文件顶部写模块说明注释（功能概述、依赖关系）
* 桩函数必须注释标明 `TODO` 及预期实现内容

### 超时与失败策略

* 禁止任何形式的无限等待或无限重试
* 所有外部调用必须设置有限超时，并处理超时返回值：
  * `subprocess.run()` → 必须带 `timeout=`，捕获 `TimeoutExpired`
  * HTTP / SDK 调用 → 必须带超时，429 限流按服务端给的等待时间退避
  * 重试循环 → 必须有次数上限（AI 校验重试最多 2 次）
* 超时或失败后必须有明确处理：打印可读错误 + 走降级路径（降级模型、跳过、报错退出），不得静默失败
* 示例：

```python
# 错误：无超时，卡死无法恢复
subprocess.run(cmd, check=True)

# 正确：有限超时 + 明确处理
try:
    subprocess.run(cmd, check=True, timeout=timeout_s)
except subprocess.TimeoutExpired as exc:
    raise FFmpegError(f"ffmpeg 超时 {timeout_s}s: {' '.join(cmd)}") from exc
```

### 其他

* 所有落盘 JSON 必须先用 Pydantic 模型校验再写入，禁止直接 `json.dump` 裸 dict
* 时间统一用秒（float），相对于代理文件开头
* 代码里不出现任何 API key，只从 `.env` 或系统环境变量读取
* 路径统一用 `pathlib.Path`，禁止字符串拼路径

## 推送规范

* 每次 `git push` 必须在对话/PR 描述中备注本次推送的改动内容，包括但不限于：
  * 新增了什么（文件、功能、模块）
  * 修改了什么（逻辑变更、配置调整）
  * 删除了什么（废弃代码、文件）
* 禁止只回复"已推送"而不说明具体改动项

## Commit 规范

* 每个 commit 只做一件事
* commit message 格式：`类型: 简短描述`
  * `feat: add hdr tone mapping to ingest`
  * `fix: resolve edl duration drift over 0.3s`
  * `refactor: split llm provider into separate files`
  * `docs: update readme with build instructions`
* message 使用英文，动词开头，小写
