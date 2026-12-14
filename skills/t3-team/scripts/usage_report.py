#!/usr/bin/env python3
"""T3 团队分工的用量统计（只读）——负责人和每个子任务各花了多少。

数据来自本机 Claude Code 的会话记录（~/.claude/projects/<项目>/<会话>.jsonl）：每次请求的 token 用量，
和会话里 Claude Code 自己记的折算金额。金额按标价折算，不是订阅实际扣费。只统计这一种会话记录；
别家 agent CLI 的会话不在里面。

用法：
  python3 usage_report.py --task <任务目录名>        # 一个任务：负责人、各子任务、负责人占比
  python3 usage_report.py --task <名> --days 14      # 往回找多少天的会话，默认 7
  python3 usage_report.py --between <起> <止>        # 这段时间本机所有会话的合计（量额度比率用），ISO 时间

怎么认会话：
  子任务 = 第一条消息里带任务目录名的子任务会话（brief 路径里有它）；
  负责人 = 派发过带这个目录名的 delegate_task，或有十次以上工具调用提到它的会话，从第一次提到它的那次调用算起。

看不到的：别的机器上的会话，别家 provider 的子任务。会话记录不是公开接口，格式可能随版本变化：
读不出来时脚本说明情况并正常退出，不要因此中断任务。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

# 各类 token 相对输入价的权重：输入、输出、缓存读、缓存写（1 小时）、缓存写（5 分钟）。
WEIGHTS = (1.0, 5.0, 0.05, 2.0, 1.25)
# 会话里没有折算金额时的兜底：从 T3 的标价表里取这个模型的输入标价，结果标“估”。不在脚本里写死模型和价格。
LIST_PRICES: dict = {}
REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
CHILD_ROLE = re.compile(r"Act as the (\w+) sub-agent")
BRIEF_PATH = re.compile(r"(briefs/[^\s，。`\"']+)")


def parse_ts(text):
    if not isinstance(text, str):
        return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def weighted(tokens_in, tokens_out, cache_read, cache_write_1h, cache_write_5m) -> float:
    w = WEIGHTS
    return tokens_in * w[0] + tokens_out * w[1] + cache_read * w[2] + cache_write_1h * w[3] + cache_write_5m * w[4]


def parse_session(path: Path, key: str | None):
    """读一个会话：每次请求的用量、第一条消息、工具调用、折算金额。"""
    s = {"sid": path.stem[:8], "first": None, "last": None, "text": None, "reqs": {}, "cost": None,
         "tools": [], "key_calls": 0, "key_first": None, "delegated": 0}
    try:
        handle = path.open(encoding="utf-8", errors="replace")
    except OSError:
        return None
    with handle:
        for line in handle:
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if not isinstance(o, dict):
                continue
            ts = parse_ts(o.get("timestamp"))
            if ts:
                s["first"] = s["first"] or ts
                s["last"] = ts
            kind = o.get("type")
            if kind == "cost-state":
                s["cost"] = o
                continue
            if o.get("isSidechain"):
                continue
            msg = o.get("message") if isinstance(o.get("message"), dict) else {}
            if kind == "assistant":
                usage = msg.get("usage") or {}
                rid = o.get("requestId") or msg.get("id")
                if rid and usage and ts:
                    split = usage.get("cache_creation") or {}
                    write_1h, write_5m = split.get("ephemeral_1h_input_tokens"), split.get("ephemeral_5m_input_tokens")
                    if write_1h is None and write_5m is None:
                        write_1h, write_5m = usage.get("cache_creation_input_tokens", 0), 0
                    # 同一次请求会写多条记录，最后一条的用量是完整的。
                    s["reqs"][rid] = (ts, msg.get("model"), o.get("effort"), usage.get("input_tokens", 0),
                                      usage.get("output_tokens", 0), usage.get("cache_read_input_tokens", 0), write_1h or 0, write_5m or 0)
                for part in msg.get("content") or []:
                    if isinstance(part, dict) and part.get("type") == "tool_use":
                        name = (part.get("name") or "").split("__")[-1]
                        s["tools"].append((ts, name))
                        if key and key in json.dumps(part.get("input") or {}, ensure_ascii=False):
                            s["key_calls"] += 1
                            s["key_first"] = s["key_first"] or ts
                            if name == "delegate_task":
                                s["delegated"] += 1
            elif kind == "user" and s["text"] is None:
                content = msg.get("content")
                if isinstance(content, list):
                    content = " ".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
                text = " ".join(REMINDER.sub("", content if isinstance(content, str) else "").split())
                if text:
                    s["text"] = text
    return s if s["first"] else None


def unit_prices(session: dict) -> dict:
    """每个模型的“加权 token 单价”，从这个会话自己记的折算金额反推，所以和 Claude Code 的记账一致。"""
    prices = {}
    for model, u in ((session["cost"] or {}).get("modelUsage") or {}).items():
        if not isinstance(u, dict) or not isinstance(u.get("costUSD"), (int, float)):
            continue
        write_1h = u.get("cacheCreationEphemeral1hInputTokens")
        write_5m = u.get("cacheCreationEphemeral5mInputTokens") or 0
        if write_1h is None:
            write_1h = u.get("cacheCreationInputTokens", 0)
        total = weighted(u.get("inputTokens", 0), u.get("outputTokens", 0), u.get("cacheReadInputTokens", 0), write_1h, write_5m)
        if total > 0:
            prices[model] = u["costUSD"] / total
    return prices


def load_list_prices(t3_home: Path) -> None:
    try:
        table = json.loads((t3_home / "userdata" / "usage-model-rates.json").read_text(encoding="utf-8")).get("document")
    except (OSError, ValueError, AttributeError):
        return
    if isinstance(table, dict):
        LIST_PRICES.update({m: e["input_cost_per_token"] for m, e in table.items()
                            if isinstance(e, dict) and isinstance(e.get("input_cost_per_token"), (int, float))})


def fallback_price(model) -> float:
    return LIST_PRICES.get(model, 0.0)


def summarize(session: dict, since=None, until=None) -> dict:
    prices = unit_prices(session)
    out = {"n": 0, "ctx": 0, "out": 0, "usd": 0.0, "est": False, "who": Counter(), "start": None, "end": None, "by_model": Counter()}
    for ts, model, effort, t_in, t_out, c_read, w_1h, w_5m in session["reqs"].values():
        if (since and ts < since) or (until and ts >= until) or (model or "").startswith("<"):
            continue
        price = prices.get(model)
        if price is None:
            price, out["est"] = fallback_price(model), True
        usd = price * weighted(t_in, t_out, c_read, w_1h, w_5m)
        out["n"] += 1
        out["ctx"] += t_in + c_read + w_1h + w_5m
        out["out"] += t_out
        out["usd"] += usd
        out["by_model"][model] += usd
        out["who"][f"{model or '?'} · {effort or '?'}"] += 1
        out["start"] = min(out["start"], ts) if out["start"] else ts
        out["end"] = max(out["end"], ts) if out["end"] else ts
    return out


def sessions(projects: Path, newer_than: float, key: str | None):
    if not projects.is_dir():
        return
    for path in sorted(projects.glob("*/*.jsonl")):
        try:
            if path.stat().st_mtime < newer_than:
                continue
        except OSError:
            continue
        parsed = parse_session(path, key)
        if parsed:
            yield parsed


def row(role: str, session: dict, m: dict, extra: str = "") -> str:
    who = m["who"].most_common(1)[0][0] if m["who"] else "?"
    when = f"{m['start']:%m-%d %H:%M}→{m['end']:%H:%M}" if m["start"] else "-"
    money = f"{m['usd']:8.2f}" + ("估" if m["est"] else "  ")
    avg_ctx = m["ctx"] / m["n"] / 1000 if m["n"] else 0
    return f"{role:<6} {session['sid']}  {who:<28} {when:<18} {m['n']:>5} {avg_ctx:>7.0f}K {m['out'] / 1000:>6.0f}K {money}  {extra}"


def report_task(projects: Path, key: str, days: float) -> list[str]:
    leads, children = [], []
    for s in sessions(projects, time.time() - days * 86400, key):
        text = s["text"] or ""
        is_child = "sub-agent" in text[:400]
        if is_child and key in text:
            children.append(s)
        elif not is_child and (s["delegated"] or s["key_calls"] >= 10):
            leads.append(s)
    lines = [f"任务 {key} · 本机会话记录 · 近 {days:g} 天（时间为 UTC，金额为标价折算）"]
    if not leads and not children:
        return lines + ["没找到提到这个任务目录名的会话。检查名字，或用 --days 放宽范围。"]
    lines.append(f"{'角色':<6} {'会话':<8}  {'模型 · effort':<28} {'起止':<18} {'请求':>5} {'均上下文':>6} {'输出':>6} {'折算$':>8}")
    lead_usd = child_usd = 0.0
    tools = Counter()
    for s in sorted(leads, key=lambda x: x["key_first"] or x["first"]):
        m = summarize(s, since=s["key_first"])
        lead_usd += m["usd"]
        whole = (s["cost"] or {}).get("totalCostUSD")
        extra = "自首次提到该任务起" + (f"；整个会话 ${whole:.2f}" if isinstance(whole, (int, float)) else "")
        lines.append(row("负责人", s, m, extra))
        tools.update(name for ts, name in s["tools"] if ts and s["key_first"] and ts >= s["key_first"])
    for s in sorted(children, key=lambda x: x["first"]):
        m = summarize(s)
        child_usd += m["usd"]
        role = CHILD_ROLE.search(s["text"] or "")
        brief = BRIEF_PATH.search(s["text"] or "")
        lines.append(row("子任务", s, m, " · ".join(x for x in (role.group(1) if role else "", brief.group(1) if brief else "") if x)))
    total = lead_usd + child_usd
    share = f"{100 * lead_usd / total:.0f}%" if total else "-"
    lines.append(f"合计：负责人 ${lead_usd:.2f} · 子任务 ${child_usd:.2f}（{len(children)} 个）· 负责人占比 {share}")
    if tools:
        lines.append("负责人自己的工具调用：" + "、".join(f"{name} {count}" for name, count in tools.most_common(7)))
    lines.append("没算进来的：别的机器上的会话、别家 provider 的子任务；负责人会话里的压缩和 native 子代理只计入“整个会话”。")
    lines.append("金额按会话自记的总额反推单价再分摊，个别会话有两成上下的偏差；看占比和量级，不当精确账。")
    return lines


def report_between(projects: Path, start: datetime, end: datetime) -> list[str]:
    by_model, count, estimated = Counter(), 0, False
    for s in sessions(projects, start.timestamp() - 86400, None):
        m = summarize(s, since=start, until=end)
        count += m["n"]
        estimated = estimated or (m["est"] and m["n"] > 0)
        by_model.update(m["by_model"])
    lines = [f"{start:%Y-%m-%d %H:%M} 到 {end:%Y-%m-%d %H:%M}（UTC）本机所有会话：{count} 次请求"]
    lines += [f"  {(model or '?'):<24} ${usd:8.2f}" for model, usd in by_model.most_common()]
    lines.append(f"合计 ${sum(by_model.values()):.2f}" + ("（部分会话没有折算记录，按标价估）" if estimated else ""))
    lines.append("除以这段时间某个额度窗口涨的点数，就是那个窗口每个点折合多少美元。同一账户在别的机器上有活动时会偏低。")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description="T3 团队分工的用量统计（只读）")
    parser.add_argument("--task", help="任务目录名（brief 路径里出现的那一段）")
    parser.add_argument("--between", nargs=2, metavar=("起", "止"), help="统计一段时间里本机所有会话，ISO 时间")
    parser.add_argument("--days", type=float, default=7.0, help="--task 往回找多少天，默认 7")
    parser.add_argument("--projects-dir", default=str(Path.home() / ".claude" / "projects"))
    parser.add_argument("--t3-home", default=str(Path.home() / ".t3"), help="T3 数据目录，只用来读标价表做兜底估价")
    args = parser.parse_args()

    # Windows 控制台的默认编码打不出中文，统一按 UTF-8 输出。
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    load_list_prices(Path(args.t3_home).expanduser())
    projects = Path(args.projects_dir).expanduser()
    if not projects.is_dir():
        print(f"没找到会话记录目录 {projects}。这台机器上可能没有 Claude Code 的会话，或用 --projects-dir 指定。")
        return 0
    if args.between:
        start, end = parse_ts(args.between[0]), parse_ts(args.between[1])
        if not start or not end or end <= start:
            print("--between 要两个 ISO 时间，前早后晚，例如 2026-12-08T03:35:00+00:00 2026-12-08T08:10:00+00:00")
            return 0
        print("\n".join(report_between(projects, start, end)))
    elif args.task:
        print("\n".join(report_task(projects, args.task.strip().strip("/"), args.days)))
    else:
        parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
