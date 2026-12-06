# RSS 自动化（场景 1 + 场景 2）

基于本仓库的 OPML 清单，用 `feedparser` + Python 实现 README 中「🤖 配合 Claude Code / Codex 使用」的场景 1 和场景 2。零部署、无账号、无 API Key；产物全部写入本地 `output/`，不改动订阅源清单。

## 环境

- Python 3.10+，依赖 `feedparser`（缺失时 `run_daily.ps1` 会自动安装）
- Windows 下使用框架自带 Python：`C:\Users\LAS\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe`
- 可用环境变量 `RSS_PY` 指向其他 `python.exe`

## 一次运行两个场景

```powershell
pwsh -NoProfile -File automation/run_daily.ps1
```

已注册 DSH 定时任务：**每天 08:00（Asia/Shanghai）** 自动执行并在新会话汇报结果。

## 场景 1：每日中文摘要日报

```powershell
python automation/scenario1_daily_digest.py --opml feeds/cn-essays.opml --hours 24
```

| 环节 | 行为 |
|---|---|
| 读取 | 解析一个或多个 OPML 的 `xmlUrl`，按 URL 去重 |
| 抓取 | 12 线程并发，单源超时 20 秒；跳过无时间戳或不在 `[now-24h, now]` 范围内的文章 |
| 清洗 | 去 HTML 标签、跨源同链接去重、单源最多 6 篇（可用 `--max-per-feed` 调整） |
| 分组 | 关键词命中数决定「思考 / 技术 / 时事 / 文化」四个分区 |
| 摘要 | 取正文前 3 句，最多 150 字；这是**确定性抽取**，不是 LLM 生成 |
| 产物 | `output/daily/YYYY-MM-DD.md`（人读日报）与 `output/daily/YYYY-MM-DD.json`（机器索引，含正文截取） |

可用参数：`--opml`（可重复）、`--hours`、`--out`、`--workers`、`--timeout`、`--max-per-feed`。

## 场景 2：竞品 / 行业监控

```powershell
python automation/scenario2_competitor_monitor.py --opml feeds/en-startups.opml --rules automation/rules.json
```

| 环节 | 行为 |
|---|---|
| 读取 | 解析 OPML 的 `xmlUrl`，按 URL 去重；默认 58 个源 |
| 抓取 | 12 线程并发；只看最近 24 小时（`--max-age-hours` 可调）的文章 |
| 去重 | 文章 ID = SHA1(链接或「源名+标题」)，与 `automation/state/monitor_state.json` 中的已见 ID 比对，只处理新增 |
| 过滤 | `automation/rules.json` 中的四组关键词：产品发布 / 定价变化 / 融资 / 收购；英文词带边界匹配，避免 `plan` 误命中 `plans` 之外的词 |
| 产物 | `output/monitor/<时间戳>_monitor.md`（按规则分组，含摘要 + 原文链接）与 `output/monitor/latest.md`（追加式汇总） |

首次运行只建立基线，不把历史文章当新增推送。修改规则后可用 `--rebuild-baseline` 重跑基线。

常用参数：
- `--rules automation/rules.json` — 换关键词规则
- `--state automation/state/xxx.json` — 用独立状态文件（测试时用）
- `--dry-run` — 只打印命中，不写笔记、不更新状态
- `--rebuild-baseline` — 清空状态，重建基线
- `--max-age-hours 24` — 只看最近 24 小时

## 验证记录（2026-12-06）

### 场景 1

```text
$ python automation/scenario1_daily_digest.py --opml feeds/cn-essays.opml --hours 24
源 185 个，窗口 24 小时，并发 12…
完成：成功 169/185 源，原始文章 27 篇，日报条目 14 条
日报：output/daily/2026-12-06.md
```

Evidence：`output/daily/2026-12-06.md` 第一行记录 `订阅源 185 · 抓取成功 169 · 失败 16 · 新文章 14（去重及单源限流共过滤 13 篇）`，正文按四个主题分区列出标题、时间、摘要与原文链接；末尾列出 16 个失败源及原因（404、SSL 握手超时、XML 格式错误等）。

Finding：185 个源中约 9% 在本次抓取失败，主要来自上游站点改版、SSL 问题与限流；失败不影响其余源产出。

Path：OPML → HTTP 并发抓取 → feedparser 解析 → 时间窗/去重/限流 → 主题分类 → Markdown 日报。

### 场景 2

```text
$ python automation/scenario2_competitor_monitor.py --opml feeds/en-startups.opml --rules automation/rules.json
源 58 个 · 关键词规则 4 组 · 窗口 24 小时 · 已见过文章 332
本轮笔记：output/monitor/2026-12-06_1531_monitor.md
状态文件：automation/state/monitor_state.json（已记录文章 334 篇）
```

Evidence：
- `automation/state/monitor_state.json` 保存已见文章 ID 与 `baseline_built_at`；首轮建立基线时记录 328 篇，随后每轮增量只新增 1–3 个 ID。
- `output/monitor/latest.md` 连续记录每轮运行时间与命中数，多轮增量命中为 0，符合「无新文章命中关键词」的预期。
- 用独立状态文件做演示运行，产出 `output/monitor_demo/2026-12-06_1533_monitor.md`，共 54 条命中（43 条产品发布等），证明关键词过滤与笔记格式生效；演示产物不代表真实增量结果。

Finding：增量去重生效，同一篇文章被 Hacker News 多个 feed 转载时只计一次。关键词规则收紧后，早期「`plan` 误命中 `plant`」类噪声消失。

Path：OPML → HTTP 并发抓取 → feedparser 解析 → SHA1 增量比对 → 关键词规则命中 → Markdown 笔记 + 状态回写。

## 已知限制

- 摘要是正文前 3 句的确定性抽取，不是 LLM 生成；若需要 AI 摘要，可拿 `output/daily/*.json` 的 `items[].text` 交给模型再加工。
- 大量源使用 HTTPS，偶发 SSL 握手超时或 429 限流属于上游行为；失败源会在日报末尾列出，不影响其他源。
- 场景 2 的关键词规则是通用模板，具体竞品名单需按业务在 `automation/rules.json` 里增删。
- 状态文件与日报产物已加入 `.gitignore`，不会污染源清单仓库的 git 状态。
