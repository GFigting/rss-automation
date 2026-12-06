#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""场景 2：竞品 / 行业监控（增量 + 关键词过滤 + 本地笔记推送）

流程：
  1. 读取 OPML 里所有源
  2. 抓取当前文章集合，与 state 中已见过的文章 ID 对比，得出「新增文章」
  3. 用关键词规则过滤（产品发布 / 定价变化 / 融资 / 收购，可自定义）
  4. 命中的文章生成「摘要 + 原文链接」写入本地笔记目录
  5. 首次运行只建立基线，不发通知

用法：
  python automation/scenario2_competitor_monitor.py
  python automation/scenario2_competitor_monitor.py --opml feeds/en-startups.opml
  python automation/scenario2_competitor_monitor.py --rules automation/rules.json
  python automation/scenario2_competitor_monitor.py --dry-run     # 不发笔记，只打印
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import dataclasses
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET

try:
    import feedparser
except ImportError:  # pragma: no cover
    sys.exit("缺少 feedparser：pip install feedparser")

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0 Safari/537.36")

DEFAULT_RULES = {
    "产品发布": [
        "launch", "launches", "released", "release", "releases", "announc",
        "introducing", "unveil", "beta", "ga", "v1", "v2", "open source",
        "open-source", "上线", "发布", "推出", "公测", "开源",
    ],
    "定价变化": [
        "pricing", "price", "plans", "tier", "discount", "billing", "subscription",
        "free tier", "paywall", "涨价", "降价", "定价", "收费", "免费额度", "套餐",
    ],
    "融资": [
        "funding", "raised", "raise", "series a", "series b", "series c", "seed",
        "valuation", "investor", "invest", "cap table", "fund", "融资", "获投",
        "领投", "估值", "轮融",
    ],
    "收购": [
        "acqui", "merger", "acquisition", "acquires", "acquired", "buyout",
        "shut down", "shutdown", "sunset", "收购", "并购", "合并", "关停", "出售",
    ],
}

MAX_AGE_HOURS_DEFAULT = 72          # 只关注最近 72 小时的新文章
STATE_VERSION = 2
MAX_SEEN_IDS = 20000                # state 里保留的 ID 上限，防止无限膨胀


# ---------------------------------------------------------------- 工具函数


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()


TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
SENT_RE = re.compile(r"(?<=[。！？.!?])\s+")


def html_to_text(raw: str | None) -> str:
    if not raw:
        return ""
    return WS_RE.sub(" ", html.unescape(TAG_RE.sub(" ", raw))).strip()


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
            continue
        return stamp.astimezone(now.tzinfo)
    return None


def load_opml(path: str) -> list[tuple[str, str]]:
    if path.startswith(("http://", "https://")):
        body, err = fetch(path, 20.0)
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
        if not url or url in seen:
            continue
        seen.add(url)
        feeds.append(((node.get("title") or node.get("text") or url).strip(), url))
    return feeds


def fetch(url: str, timeout: float) -> tuple[bytes | None, str | None]:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/rss+xml, application/xml, application/atom+xml, */*",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read(), None
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------- 数据结构


@dataclasses.dataclass
class Hit:
    feed: str
    feed_url: str
    title: str
    link: str
    when: str
    rule: str
    matched: list[str]
    excerpt: str

    @property
    def uid(self) -> str:
        base = self.link or self.title
        return sha1(base)


def match_rules(title: str, text: str, rules: dict[str, list[str]]) -> tuple[str | None, list[str]]:
    hay = f"{title}\n{text}".lower()
    best_rule, best_terms, best_score = None, [], 0
    for rule, keywords in rules.items():
        terms = sorted({k for k in keywords if (
            re.search(r"(?<![a-z0-9_])" + re.escape(k.lower()) + r"(?![a-z0-9_])", hay)
            if k.isascii() else k.lower() in hay
        )})
        if len(terms) > best_score:
            best_rule, best_terms, best_score = rule, terms, len(terms)
    return best_rule, best_terms


def summarize(excerpt: str, limit: int = 220) -> str:
    if not excerpt:
        return ""
    parts = [s.strip() for s in SENT_RE.split(excerpt) if s.strip()]
    out = " ".join(parts[:3]) if parts else excerpt
    return out[:limit].rstrip() + "…" if len(out) > limit else out


# ---------------------------------------------------------------- 状态文件


def state_path(explicit: str | None) -> str:
    if explicit:
        return explicit if os.path.isabs(explicit) else os.path.join(REPO_ROOT, explicit)
    return os.path.join(REPO_ROOT, "automation", "state", "monitor_state.json")


def load_state(path: str) -> dict:
    if not os.path.exists(path):
        return {"version": STATE_VERSION, "seen_ids": [], "last_run": None,
                "baseline_built_at": None, "runs": 0}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:  # noqa: BLE001
        print(f"警告：状态文件损坏（{exc}），本轮按首次运行重建基线")
        return {"version": STATE_VERSION, "seen_ids": [], "last_run": None,
                "baseline_built_at": None, "runs": 0}
    data.setdefault("version", STATE_VERSION)
    data.setdefault("seen_ids", [])
    data.setdefault("runs", 0)
    return data


def save_state(path: str, state: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    state["seen_ids"] = state["seen_ids"][-MAX_SEEN_IDS:]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False)
    os.replace(tmp, path)


# ---------------------------------------------------------------- 抓取


def scan_feed(name: str, url: str, now: dt.datetime, max_age_hours: int,
              timeout: float) -> tuple[str, str, list[dict], str]:
    body, err = fetch(url, timeout)
    if err:
        return name, url, [], err
    parsed = feedparser.parse(body)
    if not parsed.entries and parsed.bozo and not parsed.version:
        return name, url, [], f"解析失败：{parsed.bozo_exception}"

    cutoff = now - dt.timedelta(hours=max_age_hours)
    items: list[dict] = []
    for entry in parsed.entries[:40]:
        when = entry_time(entry, now)
        if when is None or not cutoff <= when <= now:
            continue
        title = html_to_text(entry.get("title")) or "(无标题)"
        link = (entry.get("link") or "").strip()
        text = pick_text(entry)
        uid = sha1(link or f"{name}|{title}")
        items.append({
            "uid": uid,
            "title": title,
            "link": link,
            "when": when.isoformat() if when else "",
            "text": text[:2000],
        })
    return name, url, items, ""


# ---------------------------------------------------------------- 笔记输出


def write_note(hits: list[Hit], out_dir: str, now: dt.datetime,
               feeds_total: int, feeds_ok: int, baseline: bool) -> str:
    os.makedirs(out_dir, exist_ok=True)
    fname = f"{now.strftime('%Y-%m-%d_%H%M')}_monitor.md"
    path = os.path.join(out_dir, fname)

    lines = [
        f"# 竞品 / 行业监控 · {now.strftime('%Y-%m-%d %H:%M')}",
        "",
        f"> 源 {feeds_total} · 抓取成功 {feeds_ok} · "
        f"本轮命中 {len(hits)} 条 · "
        + ("首轮建立基线，未做增量比对" if baseline else "增量比对，只列新增命中"),
        "",
    ]

    if not hits:
        lines += ["_本轮没有命中监控关键词的新文章。_", ""]
    else:
        grouped: dict[str, list[Hit]] = {}
        for h in hits:
            grouped.setdefault(h.rule, []).append(h)
        for rule in sorted(grouped, key=lambda r: (-len(grouped[r]), r)):
            items = grouped[rule]
            lines.append(f"## {rule}（{len(items)} 条）")
            lines.append("")
            for h in items:
                stamp = h.when[:16].replace("T", " ") if h.when else "时间未知"
                lines.append(f"### {h.title}")
                lines.append(f"{h.feed} · {stamp} · 命中词：`{'`, `'.join(h.matched)}`")
                lines.append("")
                if h.excerpt:
                    lines.append(f"> {h.excerpt}")
                    lines.append("")
                if h.link:
                    lines.append(f"[原文]({h.link})")
                    lines.append("")

    lines += ["---", f"_脚本：automation/scenario2_competitor_monitor.py_", ""]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    return path


def append_latest_note(path: str, text: str) -> None:
    """把本轮结果同时追加到 notes/latest.md，方便每天只看一个文件。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(text)


# ---------------------------------------------------------------- 主流程


def main() -> int:
    ap = argparse.ArgumentParser(description="场景 2：竞品 / 行业监控")
    ap.add_argument("--opml", action="append", default=None,
                    help="OPML 文件，可重复；默认 feeds/en-startups.opml")
    ap.add_argument("--rules", default=None, help="自定义关键词规则 JSON")
    ap.add_argument("--max-age-hours", type=int, default=MAX_AGE_HOURS_DEFAULT,
                    help="只看最近 N 小时的文章，默认 72")
    ap.add_argument("--state", default=None, help="状态文件路径")
    ap.add_argument("--out", default=os.path.join(REPO_ROOT, "output", "monitor"),
                    help="监控笔记目录，默认 output/monitor")
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--timeout", type=float, default=20.0)
    ap.add_argument("--dry-run", action="store_true", help="不写笔记、不更新状态")
    ap.add_argument("--rebuild-baseline", action="store_true", help="清空状态重新建基线")
    args = ap.parse_args()

    rules = DEFAULT_RULES
    if args.rules:
        rp = args.rules if os.path.isabs(args.rules) else os.path.join(REPO_ROOT, args.rules)
        with open(rp, "r", encoding="utf-8") as fh:
            rules = json.load(fh)

    opmls = args.opml or ["feeds/en-startups.opml"]
    feeds: list[tuple[str, str]] = []
    seen_url: set[str] = set()
    for opml in opmls:
        path = opml if os.path.isabs(opml) else os.path.join(REPO_ROOT, opml)
        if not path.startswith(("http://", "https://")) and not os.path.exists(path):
            sys.exit(f"OPML 不存在：{path}")
        for name, url in load_opml(path):
            if url in seen_url:
                continue
            seen_url.add(url)
            feeds.append((name, url))

    st_path = state_path(args.state)
    if args.rebuild_baseline and os.path.exists(st_path) and not args.dry_run:
        os.remove(st_path)
    state = load_state(st_path)
    seen_ids = set(state.get("seen_ids", []))
    baseline = not state.get("baseline_built_at")

    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))  # Asia/Shanghai
    print(f"源 {len(feeds)} 个 · 关键词规则 {len(rules)} 组 · "
          f"窗口 {args.max_age_hours} 小时 · 已见过文章 {len(seen_ids)}")

    new_hits: list[Hit] = []
    new_ids: list[str] = []
    feeds_ok = 0
    failures: list[tuple[str, str]] = []

    with cf.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = [pool.submit(scan_feed, n, u, now, args.max_age_hours, args.timeout)
                for n, u in feeds]
        for fut in cf.as_completed(futs):
            name, url, items, err = fut.result()
            if err:
                failures.append((name, err))
                continue
            feeds_ok += 1
            for it in items:
                uid = it["uid"]
                if uid in seen_ids:
                    continue
                seen_ids.add(uid)  # 同轮跨源去重，避免 HN 多个 feed 重复推送
                new_ids.append(uid)
                rule, terms = match_rules(it["title"], it["text"], rules)
                if not rule:
                    continue
                new_hits.append(Hit(
                    feed=name, feed_url=url, title=it["title"], link=it["link"],
                    when=it["when"], rule=rule, matched=terms,
                    excerpt=summarize(it["text"]),
                ))

    new_hits.sort(key=lambda h: h.when, reverse=True)

    if baseline:
        print("首次运行：建立基线，本轮不推送历史文章。")
        push_hits: list[Hit] = []
    else:
        push_hits = new_hits

    out_dir = args.out if os.path.isabs(args.out) else os.path.join(REPO_ROOT, args.out)
    if not args.dry_run:
        note_path = write_note(push_hits, out_dir, now, len(feeds), feeds_ok, baseline)
        latest = os.path.join(out_dir, "latest.md")
        head = (f"\n## {now.strftime('%Y-%m-%d %H:%M')} 增量命中 {len(push_hits)} 条"
                f"（发现新增 {len(new_ids)} 篇，命中 {len(new_hits)} 篇）\n")
        body = "".join(
            f"- **[{h.rule}] {h.title}** — {h.feed} · {h.when[:16].replace('T', ' ')}  \n"
            f"  {h.excerpt}  \n  <{h.link}>\n"
            for h in push_hits
        ) or "- 本轮无命中\n"
        append_latest_note(latest, head + body)

        state["seen_ids"].extend(new_ids)
        state["runs"] = int(state.get("runs", 0)) + 1
        state["last_run"] = now.isoformat()
        if baseline:
            state["baseline_built_at"] = now.isoformat()
        save_state(st_path, state)

        if not baseline:
            print(f"本轮笔记：{note_path}")
        print(f"状态文件：{st_path}（已记录文章 {len(set(state['seen_ids']))} 篇）")
    else:
        print(f"dry-run：将新增 {len(new_ids)} 篇，命中 {len(new_hits)} 篇")
        for h in new_hits[:20]:
            print(f"  [{h.rule}] {h.title} — {h.feed}")

    if failures:
        print(f"抓取失败 {len(failures)} 个源：")
        for name, err in failures[:15]:
            print(f"  - {name}: {err}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
