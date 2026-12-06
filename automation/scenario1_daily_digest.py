#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""场景 1：每日 AI 摘要日报（零部署版）

流程：读取 OPML → 并发抓取所有源 → 只保留最近 N 小时的文章 →
按主题分组（思考 / 文化 / 技术 / 时事）→ 生成中文摘要日报 Markdown。

用法：
  python automation/scenario1_daily_digest.py
  python automation/scenario1_daily_digest.py --opml feeds/cn-essays.opml --hours 24
  python automation/scenario1_daily_digest.py --opml feeds/cn-essays.opml --opml feeds/cn-podcasts.opml
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

try:
    import feedparser
except ImportError:  # pragma: no cover
    sys.exit("缺少 feedparser：pip install feedparser")

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0 Safari/537.36")

# ---------------------------------------------------------------- 主题分组

TOPICS = {
    "思考": [
        "随笔", "思考", "杂文", "评论", "观点", "反思", "长文", "essay", "opinion",
        "哲学", "心理", "认知", "学习", "方法论", "读书", "书评", "人生", "写作",
        "memory", "personal", "note",
    ],
    "文化": [
        "文化", "历史", "社会", "人类学", "艺术", "设计", "摄影", "电影", "音乐",
        "书", "文学", "旅行", "生活方式", "food", "culture", "history", "society",
        "podcast", "播客", "访谈", "专访",
    ],
    "技术": [
        "技术", "编程", "开发", "代码", "开源", "工程", "架构", "算法", "数据库",
        "前端", "后端", "工具", "软件", "ai", "llm", "agent", "model", "dev",
        "engineering", "programming", "code", "oss", "framework", "rust", "python",
        "golang", "kubernetes", "docker",
    ],
    "时事": [
        "新闻", "时事", "政策", "经济", "财经", "行业", "市场", "公司", "产品发布",
        "融资", "收购", "报道", "news", "policy", "economy", "market", "startup",
        "funding", "layoff", "regulation", "本周", "今日",
    ],
}

TAG_ORDER = ["思考", "技术", "时事", "文化"]


def classify(title: str, text: str) -> str:
    """按关键词命中数给文章打主题标签，命中不足时归入「思考」。"""
    hay = f"{title} {text}".lower()
    scores = {tag: sum(1 for k in keys if k in hay) for tag, keys in TOPICS.items()}
    best = max(scores, key=lambda t: (scores[t], -TAG_ORDER.index(t)))
    if scores[best] == 0:
        return "思考"
    return best


# ---------------------------------------------------------------- OPML / 抓取


def load_opml(path: str) -> list[tuple[str, str]]:
    if path.startswith(("http://", "https://")):
        _, body, err = fetch(path, 20.0)
        if err or not body:
            raise RuntimeError(f"无法下载 OPML {path}: {err}")
        try:
            tree = ET.fromstring(body)
        except ET.ParseError as exc:
            raise RuntimeError(f"OPML 解析失败 {path}: {exc}") from exc
    else:
        tree = ET.parse(path)
    feeds: list[tuple[str, str]] = []
    seen: set[str] = set()
    for node in tree.iter("outline"):
        url = (node.get("xmlUrl") or "").strip()
        if not url:
            continue
        name = (node.get("title") or node.get("text") or url).strip()
        if url in seen:
            continue
        seen.add(url)
        feeds.append((name, url))
    return feeds


TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def html_to_text(raw: str | None) -> str:
    if not raw:
        return ""
    text = html.unescape(TAG_RE.sub(" ", raw))
    return WS_RE.sub(" ", text).strip()


def pick_text(entry) -> str:
    for key in ("content", "summary", "description"):
        value = entry.get(key)
        if not value:
            continue
        if isinstance(value, list):
            value = " ".join(part.get("value", "") for part in value)
        text = html_to_text(value)
        if len(text) >= 60:
            return text
    return html_to_text(entry.get("title"))


def entry_time(entry, now: dt.datetime) -> dt.datetime | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        st = entry.get(key)
        if not st:
            continue
        try:
            y, m, d, hh, mi, ss = st[:6]
            stamp = dt.datetime(y, m, d, hh, mi, ss, tzinfo=dt.timezone.utc)
        except (ValueError, TypeError, OverflowError):
            continue  # 某些源给出 0000 / 9999 之类的非法时间戳，跳过
        return stamp.astimezone(now.tzinfo)
    return None


def fetch(url: str, timeout: float) -> tuple[int | None, bytes | None, str | None]:
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept": "application/rss+xml, application/xml, application/atom+xml, */*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), None
    except Exception as exc:  # noqa: BLE001
        return None, None, f"{type(exc).__name__}: {exc}"


@dataclass
class Article:
    feed: str
    feed_url: str
    title: str
    link: str
    when: dt.datetime | None
    excerpt: str
    topic: str = "思考"
    uid: str = ""

    def key(self) -> str:
        base = self.link or self.title
        return hashlib.sha1(base.encode("utf-8", "ignore")).hexdigest()


@dataclass
class FeedResult:
    feed: str
    url: str
    ok: bool
    error: str = ""
    items: list[Article] = field(default_factory=list)


def fetch_feed(name: str, url: str, now: dt.datetime, hours: int, timeout: float) -> FeedResult:
    status, body, err = fetch(url, timeout)
    if err:
        return FeedResult(name, url, False, err)
    parsed = feedparser.parse(body)
    if not parsed.entries and parsed.bozo and not parsed.version:
        return FeedResult(name, url, False, f"解析失败：{parsed.bozo_exception}")

    cutoff = now - dt.timedelta(hours=hours)
    kept: list[Article] = []
    for entry in parsed.entries[:40]:
        when = entry_time(entry, now)
        if when is None or not cutoff <= when <= now:
            continue
        title = html_to_text(entry.get("title")) or "(无标题)"
        link = (entry.get("link") or "").strip()
        excerpt = pick_text(entry)
        art = Article(
            feed=name,
            feed_url=url,
            title=title,
            link=link,
            when=when,
            excerpt=excerpt,
        )
        art.topic = classify(title, excerpt)
        art.uid = art.key()
        kept.append(art)
    return FeedResult(name, url, True, "", kept)


# ---------------------------------------------------------------- 摘要生成


SENT_RE = re.compile(r"(?<=[。！？.!?])\s+")


def summarize(excerpt: str, limit: int = 150) -> str:
    """确定性摘要：取前 2-3 句，按字数截断。"""
    if not excerpt:
        return ""
    parts = [s.strip() for s in SENT_RE.split(excerpt) if s.strip()]
    out = " ".join(parts[:3]) if parts else excerpt
    if len(out) > limit:
        out = out[:limit].rstrip() + "…"
    return out


def render_report(results: list[FeedResult], hours: int, now: dt.datetime,
                  max_per_feed: int = 6) -> str:
    ok = [r for r in results if r.ok]
    bad = [r for r in results if not r.ok]
    arts_all = [a for r in ok for a in r.items]

    # 跨源去重：同一篇文章被多个源转载时只保留时间最新的一条
    unique: dict[str, Article] = {}
    for a in arts_all:
        prev = unique.get(a.uid)
        if prev is None or (a.when and prev.when and a.when > prev.when):
            unique[a.uid] = a
    arts = list(unique.values())
    arts.sort(key=lambda a: (a.when or dt.datetime.min.replace(tzinfo=dt.timezone.utc)), reverse=True)

    # 单源限流：Telegram 之类高产源不能淹没整份日报
    per_feed: dict[str, int] = {}
    capped: list[Article] = []
    for a in arts:
        per_feed[a.feed] = per_feed.get(a.feed, 0) + 1
        if per_feed[a.feed] <= max_per_feed:
            capped.append(a)
    dup = len(arts_all) - len(capped)
    arts = capped

    groups: dict[str, list[Article]] = {t: [] for t in TAG_ORDER}
    for a in arts:
        groups.setdefault(a.topic, []).append(a)

    lines = [
        f"# 中文技术圈日报 · {now.strftime('%Y-%m-%d')}",
        "",
        f"> 窗口：最近 {hours} 小时 · 订阅源 {len(results)} · "
        f"抓取成功 {len(ok)} · 失败 {len(bad)} · 新文章 {len(arts)}"
        + (f"（去重及单源限流共过滤 {dup} 篇）" if dup else ""),
        "",
    ]

    def is_link_only(t: str) -> bool:
        return bool(re.match(r"^https?://\S+$", t))

    highlights = [a for a in arts if not is_link_only(a.title)][:8] or arts[:8]
    lines += ["## 今日要点", ""]
    for a in highlights:
        stamp = a.when.strftime("%H:%M") if a.when else "--:--"
        lines.append(f"- **[{a.topic}] {a.title}** — {a.feed}（{stamp}）  ")
        lines.append(f"  <{a.link}>")
    lines.append("")

    for tag in TAG_ORDER:
        items = groups.get(tag, [])
        lines.append(f"## {tag}（{len(items)} 篇）")
        lines.append("")
        if not items:
            lines.append("_本窗口内没有命中该主题的文章。_")
            lines.append("")
            continue
        for a in items:
            stamp = a.when.strftime("%Y-%m-%d %H:%M") if a.when else "时间未知"
            summary = summarize(a.excerpt)
            lines.append(f"### {a.title}")
            lines.append(f"{a.feed} · {stamp}")
            lines.append("")
            if summary:
                lines.append(f"> {summary}")
                lines.append("")
            if a.link:
                lines.append(f"[原文]({a.link})")
                lines.append("")

    if bad:
        lines += ["## 抓取失败的源", ""]
        for r in bad:
            lines.append(f"- {r.feed} — `{r.url}` — {r.error}")
        lines.append("")

    lines += [
        "---",
        f"_生成时间：{now.strftime('%Y-%m-%d %H:%M:%S %z')} · "
        "摘要为确定性抽取（正文前 3 句），可替换为 AI 摘要。_",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="场景 1：每日 RSS 中文摘要日报")
    ap.add_argument("--opml", action="append", default=None,
                    help="OPML 文件，可重复；默认 feeds/cn-essays.opml")
    ap.add_argument("--hours", type=int, default=24, help="文章时间窗口，默认 24 小时")
    ap.add_argument("--out", default=os.path.join(REPO_ROOT, "output", "daily"),
                    help="日报输出目录，默认 output/daily")
    ap.add_argument("--workers", type=int, default=12, help="并发抓取数，默认 12")
    ap.add_argument("--max-per-feed", type=int, default=6,
                    help="单个源最多贡献几篇，默认 6（防止高产源淹没日报）")
    ap.add_argument("--timeout", type=float, default=20.0, help="单源超时秒数")
    args = ap.parse_args()

    opmls = args.opml or [os.path.join(REPO_ROOT, "feeds", "cn-essays.opml")]
    feeds: list[tuple[str, str]] = []
    seen: set[str] = set()
    for opml in opmls:
        path = opml if os.path.isabs(opml) else os.path.join(REPO_ROOT, opml)
        if not path.startswith(("http://", "https://")) and not os.path.exists(path):
            sys.exit(f"OPML 不存在：{path}")
        for name, url in load_opml(path):
            if url in seen:
                continue
            seen.add(url)
            feeds.append((name, url))

    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))  # Asia/Shanghai
    print(f"源 {len(feeds)} 个，窗口 {args.hours} 小时，并发 {args.workers}…")

    results: list[FeedResult] = []
    with cf.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = [pool.submit(fetch_feed, n, u, now, args.hours, args.timeout) for n, u in feeds]
        for fut in cf.as_completed(futs):
            results.append(fut.result())

    results.sort(key=lambda r: (not r.ok, r.feed))
    report = render_report(results, args.hours, now, args.max_per_feed)

    out_dir = args.out if os.path.isabs(args.out) else os.path.join(REPO_ROOT, args.out)
    os.makedirs(out_dir, exist_ok=True)
    day = now.strftime("%Y-%m-%d")
    md_path = os.path.join(out_dir, f"{day}.md")
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write(report)

    arts = [a for r in results if r.ok for a in r.items]
    json_path = os.path.join(out_dir, f"{day}.json")
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump({
            "generated_at": now.isoformat(),
            "hours": args.hours,
            "feeds_total": len(feeds),
            "feeds_ok": sum(1 for r in results if r.ok),
            "articles_raw": len(arts),
            "articles_in_report": len(report.split("\n### ")) - 1,
            "items": [{"feed": a.feed, "title": a.title, "link": a.link,
                       "topic": a.topic, "when": a.when.isoformat() if a.when else None,
                       "uid": a.uid, "text": a.excerpt} for a in arts],
        }, fh, ensure_ascii=False, indent=2)

    ok = sum(1 for r in results if r.ok)
    print(f"完成：成功 {ok}/{len(feeds)} 源，原始文章 {len(arts)} 篇，日报条目 {len(report.split(chr(10) + '### ')) - 1} 条")
    print(f"索引：{json_path}")
    print(f"日报：{md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
