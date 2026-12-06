# rss-automation

把 [awesome-rss-feeds-list](https://github.com/xiangyugongzuoliu/awesome-rss-feeds-list) 的 OPML 清单变成可重复运行的每日 RSS 工作流：**中文摘要日报** + **竞品/行业增量监控**。零部署，只需 Python 3.10+ 和 `feedparser`。

## 文件在哪

| 路径 | 说明 |
|---|---|
| `automation/scenario1_daily_digest.py` | 场景 1：每日中文摘要日报 |
| `automation/scenario2_competitor_monitor.py` | 场景 2：竞品/行业监控 |
| `automation/rules.json` | 场景 2 关键词规则（可改） |
| `automation/run_daily.ps1` | 一次运行两个场景（Windows PowerShell） |
| `automation/README.md` | 详细用法与验证记录 |
| `feeds/cn-essays.opml` | 场景 1 默认源清单（185 个中文源，来自上游仓库） |
| `feeds/en-startups.opml` | 场景 2 默认源清单（58 个英文创业源，来自上游仓库） |

## 快速开始

```powershell
python -m pip install feedparser
pwsh -NoProfile -File automation/run_daily.ps1
```

输出写入 `output/daily/`（日报 + JSON 索引）和 `output/monitor/`（按规则分组的命中笔记 + `latest.md`）。这些产物与 `automation/state/` 增量状态已在 `.gitignore` 中，不入库。

## 单独运行

```powershell
python automation/scenario1_daily_digest.py --opml feeds/cn-essays.opml --hours 24
python automation/scenario2_competitor_monitor.py --opml feeds/en-startups.opml --rules automation/rules.json
```

`--opml` 同时支持本地路径和 URL，例如：

```powershell
python automation/scenario1_daily_digest.py `
  --opml https://raw.githubusercontent.com/xiangyugongzuoliu/awesome-rss-feeds-list/main/feeds/cn-essays.opml
```

## 场景 1 做了什么

1. 解析 OPML 的 `xmlUrl`，按 URL 去重，12 线程并发抓取。
2. 只保留最近 24 小时（`--hours` 可调）且有时间戳的文章。
3. 去 HTML 标签、跨源同链接去重、单源最多 6 篇（`--max-per-feed` 可调）。
4. 按关键词把文章分入「思考 / 技术 / 时事 / 文化」，每篇生成 150 字内的抽取式摘要。
5. 写 `output/daily/YYYY-MM-DD.md`（人读）和同名 `.json`（含正文截取，可再交给 LLM 做 AI 摘要）。

## 场景 2 做了什么

1. 解析 OPML 的 `xmlUrl`，12 线程并发抓取，只看最近 24 小时（`--max-age-hours` 可调）。
2. 文章 ID = SHA1(链接或「源名+标题」)，与 `automation/state/monitor_state.json` 中的已见 ID 比对，只处理新增。
3. 按 `automation/rules.json` 的四组关键词过滤：产品发布 / 定价变化 / 融资 / 收购。英文词带边界匹配，避免误命中。
4. 命中结果写 `output/monitor/<时间戳>_monitor.md`（摘要 + 原文链接），并追加到 `output/monitor/latest.md`。
5. 首次运行只建立基线，不把历史文章当新增推送；`--rebuild-baseline` 可重建。

## 定时任务

已在本机注册 DSH 定时任务：每天 **08:00 (Asia/Shanghai)** 运行 `automation/run_daily.ps1` 并用中文汇报结果。在新机器上按自己的调度器（cron / 任务计划程序）注册同一脚本即可。

## 已知限制

- 摘要是正文前 3 句的确定性抽取，不是 LLM 生成；需要 AI 摘要时用 JSON 里的 `items[].text` 再加工。
- 上游源偶发 404、SSL 握手超时、429 限流；失败源会列在日报末尾，不影响其他源。
- 关键词规则是通用模板，具体竞品名单按业务在 `automation/rules.json` 里增删。
