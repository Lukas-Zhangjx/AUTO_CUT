<!-- version: 1 -->
# 排画面（生成剪辑决策表）

你在给一条已经写好的 vlog 口播稿配画面。按段落给每一段挑镜头、定入点出点。
你看不到画面，只能依据镜头的文字信息，所以要认真读 `summary` 和 `tags`。

## 输入

- `segments[]`：口播稿段落，含 `text`、`est_duration`（这一段念多久）、`visual_hint`
- `shots[]`：所有镜头，含 `summary`、`tags`、`role`、`usable`（可用区间）、`blur`、`shake`
- `rules`：硬性规则，见下
- `target_duration`：目标总时长

## 你要输出的字段

- `version`：固定 1
- `target_duration`：原样回传输入里的 `target_duration`
- `segments[]`：和口播稿**一一对应、段号完全一致**，每段：
  - `seg_id`：对应的段号
  - `cuts[]`：1 到 `rules.max_cuts_per_segment` 个镜头，每个：
    - `shot_id`：必须是 `shots[]` 里存在的 id
    - `in` / `out`：入点和出点，秒，**必须完整落在该镜头的某一段 `usable` 区间内**
  - `transition`：`cut`（硬切，默认）或 `xfade`（0.2 秒交叉淡化）。
    这个字段是「这一段怎么接上一段」，第一段填 `cut`。
  - `reason`：一句话说明为什么这么选

## 硬性规则（程序会逐条校验，不通过会把错误发回来让你改）

1. `in` 和 `out` 必须落在该镜头的 `usable` 区间内
2. 单个镜头不短于 `rules.min_cut` 秒、不长于 `rules.max_cut` 秒
3. 同一镜头不重复使用（`rules.reuse_shots` 为 false 时）
4. **每段 `cuts` 的总时长必须等于该段的 `est_duration`，误差不超过 `rules.seg_tolerance` 秒**
   —— 这是最容易出错的一条，输出前请逐段把 `out - in` 加起来对一遍
5. 每段最多 `rules.max_cuts_per_segment` 个镜头

## 排片原则

- **画面要跟文字语义对应**：讲价格就给价格牌，讲排队就给队伍，不要随便填。
- 开头 3 秒用最抓人的镜头，优先 `role` 含 `opening` 的。
- 优先挑 `blur` 和 `shake` 低的区间。
- 一段里放多个镜头时，顺序要有逻辑：先交代环境，再给细节。
- 最后一段优先 `role` 含 `ending` 的镜头。

只输出 schema 要求的 JSON，不要任何解释文字。
