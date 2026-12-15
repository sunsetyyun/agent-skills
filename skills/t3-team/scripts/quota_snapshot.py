#!/usr/bin/env python3
"""T3 Code 额度快照（只读）——任务负责人派发前看一眼“哪个额度池还有余量”。

打印本机每个已启用 provider 的额度窗口：还剩几点、离重置多久，并给出 够用 / 偏紧 / 告急 / 用尽 的判断。
判断只回答一个问题：剩下的额度撑不撑得到重置。已用了多少本身不是判据。
另外打印本机负载（可用内存、正在写入的会话数），派重型包前看一眼。可选打印候选模型的标价，用来分档。

用法：
  python3 quota_snapshot.py                    # 额度窗口
  python3 quota_snapshot.py --prices           # 另加当前模型的标价表（单次输入过线整次加价的模型，行尾标出那一档）
  python3 quota_snapshot.py --prices --models <模型 id>,<模型 id>
  python3 quota_snapshot.py --save  <文件>     # 任务开始时存一份
  python3 quota_snapshot.py --since <文件>     # 任务结束时对比，得到本任务期间的账户级增量
  python3 quota_snapshot.py --t3-home <目录>   # T3 数据目录不在 ~/.t3 时
  python3 quota_snapshot.py --rates <文件>     # 点数折美元的比率文件，缺省 ~/.config/t3-team/rates.json

数据来自 T3 Code 的内部缓存（<t3-home>/caches/<provider>.json 的 usageLimits、
userdata/model-manifest.json、userdata/usage-model-rates.json）。这些不是公开接口，格式可能
随 T3 版本变化：读不到时脚本说明缺了什么并正常退出——不要因此中断任务，改为请用户看一眼
T3 设置页或那家 provider 自己的用量页。

百分比是账户级的：同一账户的其他窗口、其他机器也在消耗同一个池。

比率文件是本机自己量出来的（量法见 references/routing.md「额度判断」），不进仓库。格式：
  { "<账户指纹>": { "<窗口 id>": <每点折合的美元数>, "measuredAt": "<量的日期>" } }
窗口 id 在快照 --save 出来的文件里能看到（“provider/窗口 id”的后半段）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import socket
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


def load(path: Path, encoding="utf-8"):
    try:
        return json.loads(path.read_text(encoding=encoding))
    except (OSError, ValueError):
        return None


def parse_ts(text):
    if not isinstance(text, str):
        return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    # 不带时区的按 UTC 处理，免得和带时区的时间相减时报错。
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def span(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 5400:
        return f"{seconds / 60:.0f} 分钟"
    if seconds < 172800:
        return f"{seconds / 3600:.1f} 小时"
    return f"{seconds / 86400:.1f} 天"


def judge(window: dict, now: datetime) -> dict:
    """把一个额度窗口算成：已用、剩余、判断、说明。判断看“剩余额度撑不撑得到重置”。"""
    used = window.get("usedPercent")
    total = (window.get("windowDurationMins") or 0) * 60
    resets = parse_ts(window.get("resetsAt"))
    out = {
        "id": window.get("id") or window.get("label"),
        "label": window.get("label") or window.get("id") or "?",
        "used": used,
        "left": None,
        "resetsAt": window.get("resetsAt"),
        "level": "未知",
        "note": "",
    }
    if not isinstance(used, (int, float)):
        return out
    left = max(0.0, 100.0 - used)
    out["left"] = left
    if resets is None or total <= 0:
        # 不知道什么时候重置，只能看绝对剩余。
        out["level"] = "用尽" if left <= 0 else "告急" if left <= 3 else "偏紧" if left <= 10 else "够用"
        return out
    remaining = (resets - now).total_seconds()
    if remaining <= 0:
        out["level"] = "待刷新"
        out["note"] = "已过重置时间，数字是重置前的"
        return out
    elapsed = max(0.0, total - remaining)
    time_left_pct = 100.0 * remaining / total
    if left <= 0:
        level = "用尽"
    elif left <= 3 and time_left_pct > 2:
        level = "告急"
    elif left <= 15 and left < 0.5 * time_left_pct:
        level = "告急"
    elif used >= 30 and left < time_left_pct:
        level = "偏紧"
    else:
        level = "够用"
    notes = [f"{span(remaining)}后重置", f"窗口还剩 {time_left_pct:.0f}% 的时间"]
    if used > 0 and elapsed > 0 and level in ("偏紧", "告急"):
        to_empty = elapsed * left / used
        if to_empty < remaining:
            notes.append(f"按目前速度约 {span(to_empty)}后用完")
    out["level"] = level
    out["note"] = " · ".join(notes)
    return out


def fingerprint(auth: dict) -> str:
    """账户指纹：只用来比较两台机器是不是同一个额度池，不暴露账户本身。"""
    key = auth.get("email") or auth.get("workspaceId") or ""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:6] if key else "未知"


def collect(t3_home: Path, now: datetime) -> dict:
    providers, disabled = [], []
    cache_dir = t3_home / "caches"
    files = sorted(cache_dir.glob("*.json")) if cache_dir.is_dir() else []
    for path in files:
        data = load(path)
        if not isinstance(data, dict) or "driver" not in data:
            continue
        name = data.get("instanceId") or path.stem
        if not data.get("enabled"):
            disabled.append(name)
            continue
        auth = data.get("auth") or {}
        limits = data.get("usageLimits") or {}
        checked = parse_ts(limits.get("checkedAt"))
        providers.append(
            {
                "instanceId": name,
                "driver": data.get("driver"),
                "displayName": data.get("displayName") or name,
                "status": data.get("status") or "?",
                "plan": auth.get("type") or auth.get("label") or "未知订阅",
                "account": fingerprint(auth),
                "ageSeconds": (now - checked).total_seconds() if checked else None,
                "windows": [judge(w, now) for w in limits.get("windows") or [] if isinstance(w, dict)],
            }
        )
    return {
        "takenAt": now.isoformat(timespec="seconds"),
        "host": socket.gethostname(),
        "foundCaches": bool(files),
        "providers": providers,
        "disabled": disabled,
    }


def long_context_tiers(entry: dict) -> str:
    """单次输入过线就整次加价的档：键正好以 _tokens 结尾的才算（_batches、_priority 之类是别的计费方式）。"""
    lines = sorted(int(m.group(1)) for m in (re.fullmatch(r"input_cost_per_token_above_(\d+)k_tokens", key) for key in entry) if m)
    out = ""
    for line in lines:
        cost_in = entry.get(f"input_cost_per_token_above_{line}k_tokens")
        cost_out = entry.get(f"output_cost_per_token_above_{line}k_tokens")
        if not _price_number(cost_in):
            continue
        if not _price_number(cost_out):
            base = entry.get("output_cost_per_token")
            cost_out = base if _price_number(base) else 0
        out += f"  单次输入过 {line}K：${round(cost_in * 1e6, 4):g} / ${round(cost_out * 1e6, 4):g}（整次调用按这一档）"
    return out


def _price_number(value):
    return type(value) in (int, float) and value >= 0 and (type(value) is int or math.isfinite(value))


def price_rows(t3_home: Path, wanted: list[str], drivers: set) -> list[str]:
    rates = load(t3_home / "userdata" / "usage-model-rates.json", encoding="utf-8-sig") or {}
    table = rates.get("document") if isinstance(rates, dict) else None
    if not isinstance(table, dict):
        return ["  （读不到标价表 userdata/usage-model-rates.json）"]
    if not wanted:
        manifest = (load(t3_home / "userdata" / "model-manifest.json") or {}).get("manifest") or {}
        current = manifest.get("currentModels") or {}
        # 只列本机已启用的 provider 的当前模型；别的用 --models 指定。
        for driver, models in current.items() if isinstance(current, dict) else ():
            if driver in drivers:
                wanted += [m for m in models or [] if isinstance(m, str) and m not in wanted]
    rows = []
    for model in wanted:
        entry = table.get(model)
        if not isinstance(entry, dict) or not all(_price_number(entry.get(f"{side}_cost_per_token"))
                                                  for side in ("input", "output")):
            rows.append(f"  {model:<28} （标价表里没有完整的基础价）")
            continue
        cost_in = entry["input_cost_per_token"] * 1e6
        cost_out = entry["output_cost_per_token"] * 1e6
        rows.append(f"  {model:<28} {cost_in:>6.2f} / {cost_out:>6.2f}" + long_context_tiers(entry))
    return rows or ["  （没有可列的模型，用 --models 指定）"]


# 已知的会话记录位置（相对用户主目录）。本机装了别的 agent CLI 时在这里加一行。
SESSION_GLOBS = ((".claude/projects", "*/*.jsonl"), (".codex/sessions", "**/rollout-*.jsonl"))


def machine_load() -> str:
    """本机负载：可用内存，和最近三分钟还在写入的会话数（别的负责人、别的子任务也算在里面）。"""
    parts = []
    try:
        info = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            name, _, rest = line.partition(":")
            info[name] = int(rest.split()[0])
        parts.append(f"内存可用 {info['MemAvailable'] / 1048576:.1f} / {info['MemTotal'] / 1048576:.1f} GB")
    except (OSError, ValueError, KeyError, IndexError):
        pass  # 不是 Linux，或读不到：不报内存。
    cutoff, active = time.time() - 180, 0
    for folder, pattern in SESSION_GLOBS:
        root = Path.home() / folder
        if not root.is_dir():
            continue
        for path in root.glob(pattern):
            try:
                active += path.stat().st_mtime >= cutoff
            except OSError:
                continue
    parts.append(f"近 3 分钟在写入的会话 {active} 个（含本窗口）")
    return "本机负载：" + " · ".join(parts)


def render(snap: dict, rates: dict) -> list[str]:
    lines = [f"T3 额度快照 · {snap['takenAt']} · 本机 {snap['host']}"]
    if not snap["foundCaches"]:
        lines.append("没找到 T3 的 provider 缓存（caches/*.json）。请用户看 T3 设置页或那家 provider 自己的用量页，或用 --t3-home 指定目录。")
        return lines
    tight = []
    for p in snap["providers"]:
        lines.append(f"[{p['instanceId']}] {p['displayName']} · {p['plan']} · 账户指纹 {p['account']} · {p['status']}")
        if not p["windows"]:
            lines.append("  （这个 provider 没有额度数据：可能按量计费，或缓存里还没有）")
        rate = rates.get(p["account"]) if isinstance(rates.get(p["account"]), dict) else {}
        for w in p["windows"]:
            if isinstance(w["left"], (int, float)):
                amount = f"还剩 {w['left']:>3.0f} 点"
                per_point = rate.get(w["id"])
                if isinstance(per_point, (int, float)) and w["level"] != "待刷新":
                    amount += f"（约 ${w['left'] * per_point:.0f}）"
            else:
                amount = "还剩 ? 点"
            lines.append(f"  {w['label']:<16} {amount} · {w['level']}" + (f" · {w['note']}" if w["note"] else ""))
            if w["level"] in ("偏紧", "告急", "用尽"):
                tight.append(f"{p['instanceId']} 的 {w['label']} {w['level']}")
        age = p["ageSeconds"]
        if age is not None and age > 1800:
            lines.append(f"  （数字是 {span(age)}前的，可能已变化）")
    if snap["disabled"]:
        lines.append("未启用的 provider：" + "、".join(snap["disabled"]))
    if tight:
        lines.append("提示：" + "；".join(tight) + "。池紧时把更多的活交给便宜的档或换池，不是负责人自己做——负责人每次请求最贵。")
    else:
        lines.append("提示：各池都够用。")
    return lines


def flatten(snap: dict) -> dict:
    return {
        f"{p['instanceId']}/{w['id']}": {"label": w["label"], "used": w["used"], "resetsAt": w["resetsAt"]}
        for p in snap["providers"]
        for w in p["windows"]
    }


def same_window(prev_resets, cur_resets) -> bool:
    """两次快照是否落在同一个额度窗口。T3 每次刷新给出的重置时间会差几毫秒到几秒，所以留十分钟的容差。"""
    a, b = parse_ts(prev_resets), parse_ts(cur_resets)
    if a is None or b is None:
        return prev_resets == cur_resets
    return abs((b - a).total_seconds()) <= 600


def delta_rows(before: dict, snap: dict) -> list[str]:
    old, new = before.get("pools") or {}, flatten(snap)
    rows = [f"与 {before.get('takenAt', '?')} 的存档对比（账户级增量，含同账户其他窗口的消耗）"]
    for key, cur in new.items():
        prev = old.get(key)
        name = f"{key.split('/')[0]} · {cur['label']}"
        if not prev or not isinstance(prev.get("used"), (int, float)) or not isinstance(cur["used"], (int, float)):
            rows.append(f"  {name:<30} 现在 {cur['used']}%（存档里没有可比的数）")
        elif not same_window(prev.get("resetsAt"), cur["resetsAt"]):
            rows.append(f"  {name:<30} {prev['used']:.0f}% → {cur['used']:.0f}%（期间窗口已重置，不能直接相减）")
        else:
            rows.append(f"  {name:<30} {prev['used']:.0f}% → {cur['used']:.0f}%（{cur['used'] - prev['used']:+.0f} 点）")
    return rows


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="T3 Code 额度快照（只读）")
    parser.add_argument("--t3-home", default=str(Path.home() / ".t3"))
    parser.add_argument("--prices", action="store_true", help="另打印模型标价")
    parser.add_argument("--models", default="", help="逗号分隔的模型 id；缺省取本机已启用 provider 的当前模型")
    parser.add_argument("--save", help="把本次快照存成 JSON，供之后 --since 对比")
    parser.add_argument("--since", help="与之前 --save 的文件对比")
    parser.add_argument("--rates", default=str(Path.home() / ".config" / "t3-team" / "rates.json"), help="点数折美元的比率文件")
    args = parser.parse_args()

    t3_home = Path(args.t3_home).expanduser()
    snap = collect(t3_home, datetime.now(timezone.utc))
    rates = load(Path(args.rates).expanduser())
    lines = render(snap, rates if isinstance(rates, dict) else {})
    lines.append(machine_load())
    if args.since:
        before = load(Path(args.since).expanduser())
        lines += delta_rows(before, snap) if isinstance(before, dict) else [f"读不到存档 {args.since}"]
    if args.prices:
        wanted = [m.strip() for m in args.models.split(",") if m.strip()]
        lines.append("模型标价（美元 / 百万 token，输入 / 输出；订阅额度不按这个扣，只用来分档）")
        lines += price_rows(t3_home, wanted, {p["driver"] for p in snap["providers"]})
    if args.save:
        target = Path(args.save).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps({"takenAt": snap["takenAt"], "host": snap["host"], "pools": flatten(snap)}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        lines.append(f"已存档：{target}")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
