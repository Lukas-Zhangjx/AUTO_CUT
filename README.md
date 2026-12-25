# AutoCut

把一个文件夹里的多个空镜片段，自动粗剪成一条 2 分钟以内的 9:16 竖屏视频，
同时生成一份与画面逐段对齐的中文口播稿，供你之后自己配音。

和 AutoClip 方向相反：AutoClip 把一个长视频切成多个高光片段，
AutoCut 把多个短片段合成一条完整视频，并且**以文稿为主线来排画面**。

## 两种运行模式

|  | Agent 模式（默认） | API 模式 |
| --- | --- | --- |
| 谁当 AI | 仓库里的 Claude Code，直接看帧图、写 JSON | 程序调用云端 API：Gemini（默认）、DeepSeek、Claude |
| 怎么启动 | 在仓库打开 Claude Code，说「剪 超市比价」 | `autocut script` → 改稿 → `autocut video` |
| API key | 不需要，用 Claude 订阅额度 | 需要对应模型的 key |
| 适合 | 日常出片、边剪边聊着改稿 | 无人值守、批量跑 |
| 实际剪辑 | FFmpeg 按 `edl.json` 执行 | 同左 |

两种模式共用同一套本地流水线和文件格式，剪辑都由 FFmpeg 按 `edl.json` 执行，
区别只在谁来写决策文件。`prompts/*.md` 也共用，风格和规则只维护一份。

## 装起来

需要 macOS、Python 3.11+、FFmpeg。

```bash
brew install ffmpeg python@3.12
git clone https://github.com/Lukas-Zhangjx/AUTO_CUT.git
cd AUTO_CUT
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e .                 # API 模式再加 '.[api]'
autocut doctor                   # 检查环境
```

有 uv 的话 `uv venv --python 3.12 && uv pip install -e .` 等价，快一些。

`projects/` 和 `.env` 都不进 git，所以新克隆下来是空的——素材和 API key 要自己放。
不确定装好没有就跑 `autocut doctor`，它会逐项告诉你缺什么。

旧版 macOS 上 `brew install ffmpeg` 可能卡在依赖下载失败（典型报错是某个依赖
「下载失败 / 404」，实际是系统根证书过期、验不过镜像的证书链），加上 Homebrew
自带的根证书重试即可：

```bash
HOMEBREW_FORCE_BREWED_CA_CERTIFICATES=1 brew install ffmpeg
```

Homebrew 的 `ffmpeg` 没有编进 libass 和 libzimg，于是**烧不了字幕**（缺 `ass` 滤镜）、
**处理不了 HDR 素材**（缺 `zscale` 滤镜）。两者都不影响其余功能：
字幕用 `--subs none`（`script.srt` 照常输出），HDR 见下面 `[ingest] hdr`。
两样都要的话装 `brew install ffmpeg-full`，代价是再编一百来个依赖。
`autocut doctor` 会告诉你当前这份缺什么。

API 模式还要配 key：

```bash
cp .env.example .env    # 然后填上当前 provider 需要的那一个
```

## 用起来

### 1. 建项目、放素材

```bash
autocut new 2026-12-supermarkt
```

把片段放进 `clips/`，**文件名就是片段描述**：

```
projects/2026-12-supermarkt/
├── brief.txt            # 可选：主题、想讲的点、段子、目标时长
└── clips/
    ├── 01_Lidl门口_推车进门.mp4
    ├── 02_黄油货架_价格牌特写.mov
    ├── 03_Aldi同款黄油_对比.mp4
    └── 收银台排队.mp4   # 没有序号也可以
```

文件名规则：`[序号_]描述.扩展名`。序号可选，有序号时作为"建议顺序"传给 AI，
但 AI 可以调整。描述用中文写，下划线或空格分隔关键词。
支持 mp4、mov、m4v（含 iPhone 的 HEVC 和 HDR 素材）。

`brief.txt` 全部字段可选，自由文本即可：

```
主题：德国超市一周比价，Lidl vs Aldi
想讲的点：黄油差了 30 分；收银员语速特别快
风格：何广智式自嘲
目标时长：60 秒
```

### 2. 第一步：出脚本

**Agent 模式**：在仓库里打开 Claude Code，说

> 剪 2026-12-supermarkt

它会看帧图、写口播稿，然后**停下来把脚本贴给你**，等你改。

**API 模式**：

```bash
autocut script 2026-12-supermarkt --provider gemini
```

两种模式都产出 `review/script.md`——带时间码的口播稿，**直接改里面的文字即可**，
段号 `[n]` 不要动。

脚本这一步会先算**素材预算**：可用画面总秒数决定稿子最长能写多少。
不允许复用镜头时，稿子超过素材长度，后面排片必然放不下，所以这一步就会警告你。

### 3. 第二步：出片

改完脚本后：

```bash
autocut video 2026-12-supermarkt --provider gemini
```

它会先回填你改的文字，重算每段时长，再排画面、出片。
Agent 模式下就跟 Claude 说「出片」。

产物都在 `output/` 下：`rough_cut.mp4`（1080×1920）、`script.md`、`script.srt`、`edl.json`。

只想回填不想出片，用 `autocut sync <项目>`。

### 4. 第三步（可选）：配音对齐

**要配音的话，第二步可以跳过**——按估算排的那版画面反正要被重排，排了是白排。
定完稿直接去出音频，放进 `voice/`，然后：

```bash
autocut voice 2026-12-supermarkt
```

**画面会按每段配音的真实长度重剪**，字幕时间码也跟着走。自己录音和用 TTS
（剪映、火山引擎之类）走的是同一条路，区别只在音频哪来的。

```
projects/2026-12-supermarkt/voice/
├── 01.m4a      # 段号对应 review/script.md 里的 [1]
├── 02.m4a
└── ...
```

文件名带段号就行，`01.m4a`、`1.wav`、`seg_03.mp3` 都认，支持 m4a/mp3/wav/aac/flac。

**剪映只能整条导出音轨**，那就把整条给它，`--track` 会按停顿自动切开：

```bash
autocut voice 2026-12-supermarkt --track ~/Downloads/配音.m4a
```

注意不能按字幕时间码切——剪映按自然语速朗读，每句的实际长度和字幕时间码对不上，
照时间码切会把话截断。所以是靠检测句间停顿找真实边界。切出来的句数和稿子段数
对不上时会报错，并告诉你调哪个参数：切多了（句内换气被当成停顿）把
`[voice] silence_min` 调大，切少了（句间停顿太轻）把 `silence_db` 调高。

为什么需要这一步：流水线按每秒 4 个汉字估时长，真念起来一定不是这个数。
剪映这类工具**不会**把语音拉伸去填满字幕格子——它按自然语速念，生成多长就是多长。
所以声画必然越走越偏，除非反过来让画面迁就声音。

所以要配音时的流程是：

```bash
autocut script 2026-12-supermarkt --provider gemini   # 出稿，讨论定稿
# 拿定稿去剪映/火山引擎出音频，按段号放进 voice/
autocut voice 2026-12-supermarkt                      # 直接按真实时长排片 + 出片
```

某段配音比画面长时，三级兜底：先把这段画面放宽到镜头全长（吃掉 `usable` 掐掉的
保守部分），还不够就从没用过的镜头补一个，再不够就复用已用过的镜头——复用不理想，
但比成片末尾有声无画强。素材实在撑不住会明确告诉你是哪几段。

## 命令

| 命令 | 作用 |
| --- | --- |
| `autocut new <名称>` | 建项目文件夹和空的 brief.txt |
| `autocut demo <名称>` | 生成一个带合成素材的示例项目，没素材也能先试跑 |
| `autocut projects` | 列出已有项目和各自进行到哪一步 |
| `autocut script <项目>` | **第一步**：出脚本，停下来等你改 |
| `autocut video <项目>` | **第二步**：按（改过的）脚本排片并出片 |
| `autocut sync <项目>` | 把 review/script.md 的改动回填进 work/script.json |
| `autocut voice <项目>` | 按 voice/ 下的真实配音重排画面并出片 |
| `autocut run <项目>` | 不分阶段，一口气跑到审稿（旧的一体式流程） |
| `autocut render <项目> [--subs burn\|none]` | 读取修改后的文稿和 EDL，出成片 |
| `autocut plan <项目> [--only 3]` | 重排全部或某一段的画面 |
| `autocut analyze <项目> [--force]` | 重新分析素材 |
| `autocut doctor` | 检查运行环境 |

Agent 模式用到的命令（主要由 Claude Code 调用）：

| 命令 | 作用 |
| --- | --- |
| `autocut prepare <项目>` | 本地处理素材并生成 `work/tasks/` 任务文件 |
| `autocut schema <analysis\|script\|edl>` | 打印对应文件的 JSON Schema |
| `autocut validate <analysis\|script\|edl> <项目>` | 校验 Claude 写的文件，输出可读的错误列表 |
| `autocut review <项目>` | 生成审稿文件和低清预览 |
| `autocut render <项目>` | 出片，与 API 模式共用 |

各步骤也能单独运行。每步开始前检查上一步的产物是否存在，缺了就提示先跑哪一步。

想不调任何 AI 把流水线跑通（自测、排查问题），加 `--draft`：
语义全部来自文件名描述，口播稿就是描述本身，不是正式出片路径。
手上没素材就先：

```bash
autocut demo 试一下
autocut run 试一下 --draft
autocut render 试一下
```

## 流程与产物

```
第一步  ingest → analyze → script → ⏸ 你改稿
第二步  sync → plan → render
```

停在脚本这一步是故意的：脚本错了，后面排片、出片全白费，
而脚本是整条链路上最便宜、最好改的东西。

前几步的结果都会落盘并缓存，所以改稿、重排不会重新付费看图。

```
projects/2026-12-supermarkt/
├── brief.txt
├── clips/
├── cache/        # proxy/、frames/、分析缓存
├── work/         # ingest.json、analysis.json、script.json、edl.json、tasks/
├── voice/        # 配音，按段号命名：01.m4a、02.m4a……（可选）
├── review/       # script.md、plan.md、preview.mp4
├── logs/         # usage.jsonl（API 模式的 token 用量）
└── output/       # rough_cut.mp4、script.md、script.srt、edl.json
```

## 配置

默认值在仓库根目录的 [config.toml](config.toml)，项目文件夹内放同名文件可以覆盖，
命令行参数再覆盖它。常用的几项：

```toml
[run]
mode = "agent"                # agent | api
projects_dir = "./projects"   # 可改成仓库外的路径，如 "~/Movies/AutoCut"

[script]
target_duration = 60          # 目标时长（秒），上限 120
chars_per_sec = 4.0           # 中文朗读速度估算
style = "default"             # default | 自嘲 | 逻辑喜剧

[render]
subtitles = "burn"            # burn = 烧进画面 | none = 不加；两种都会输出 script.srt
                              # 烧字幕要 ffmpeg 编了 libass；没有就用 --subs none

[llm]
default = "gemini"            # 仅 API 模式
```

口播稿风格放在 `prompts/styles/` 下，每种风格一个文件，加新风格就加文件。

## 成本控制（API 模式）

- 关键帧先缩到短边 768px 再上传，每个镜头最多 3 帧（Agent 模式只给 Claude 看 2 张）
- 每个片段的分析结果按「文件内容 hash + prompt 版本 + 模型名」缓存，
  重跑时只分析新增或改过的片段，改稿、改剪辑表都不需要重新看图
- 每次调用都把 token 用量写进 `logs/usage.jsonl`，CLI 结束时打印本次花费估算
- 遇到 429 按服务端给的等待时间退避重试；免费额度用完就提示切换 provider，不静默失败

Gemini 免费档的数据可能被 Google 用于改进产品，免费额度也可能调整。

## 还没有的

调用 TTS 生成配音（现在要你自己把音频放进 `voice/`，程序不替你生成）、
BGM 卡点、图形界面。

## 开发

规范见 [CLAUDE.md](CLAUDE.md) 第二部分：分支、命名、解耦、注释、超时、commit 格式。

```bash
pip install -e '.[dev]'
pytest                       # 没装 ffmpeg 时会自动跳过端到端测试
```

FFmpeg 只在真正出片的机器上需要。没装它时，依赖 FFmpeg 的测试会自动跳过，
其余测试（数据契约、规则校验、filtergraph 拼装、镜头切分、质量分、API 模式重试）照常跑。

### 持续集成

[.github/workflows/ci.yml](.github/workflows/ci.yml) 在 Ubuntu（Python 3.11 / 3.12）
和 macOS 上各跑一遍完整测试，那边装 FFmpeg 只要一行，所以端到端出片在 CI 里是真跑的。

另有一个 `demo` job：生成合成素材 → `--draft` 跑完六步 → 出片 → 用 ffprobe 断言成片
是 1080×1920 且带音轨，最后把 `output/` 和 `review/` 作为构建产物上传，
可以直接下载看 CI 剪出来的那条片子。整个过程不需要任何 API key。
