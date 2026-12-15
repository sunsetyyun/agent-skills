#!/usr/bin/env python3
"""T3 团队分工的用量统计（只读）——负责人和派出去的活各花了多少。

数据来自各机器的用量记录（usage_collect.py 采的 schema 1 或 2：Claude Code 和 Codex 的会话记录）。
金额按 T3 标价表折算。派发覆盖不足或计入的模型缺价时，隐藏负责人占比。

用法：
  python3 usage_report.py --task <任务目录名>        # 只采本机，直接出表
  python3 usage_report.py --task <名> --days 14      # 只看最近多少天的调用
  python3 usage_report.py --task <名> --since <起> [--until <止>]   # 只算这段时间里的调用，ISO 时间，不带时区按 UTC
  python3 usage_report.py --merge <目录>             # 合并目录里各机器的记录出表
  python3 usage_report.py --between <起> <止>        # 这段时间本机所有会话的合计（量额度比率用），ISO 时间
  python3 usage_report.py --days <N>                 # 同上，最近 N 天

  --exclude <会话号前缀>   剔除会话（连同它的 native 子代理），可重复
  --include <会话号前缀>   把指定的 mention 会话（只是提到任务名的）连同它的 native 子代理算进“派出去的活”，可重复
  --include-mentions       mention 会话全部算进“派出去的活”
  --top <N>                花得最多的会话列几条，默认 12
  --json <文件>            把合并后的数另写成 JSON
  --projects-dir <目录>    Claude 会话目录，默认 ~/.claude/projects
  --codex-dir <目录>       Codex 会话目录，默认 $CODEX_HOME/sessions 或 ~/.codex/sessions
  --t3-home <目录>         T3 数据目录（读标价表和本机 environmentId），默认 ~/.t3

负责人会话的全部调用都会算进来；同一个会话先后做过几个任务时，
用 --task 加 --since / --until 切出这个任务的起止（多台机器时，在 usage_collect.py 上给同样的两个参数）。

多台机器的用法：每台机器跑 usage_collect.py --task <名> --out <文件>（装了 T3 的机器会自己认出
environmentId，认不出时加 --env-id <id>），把几份结果放进同一个目录再 --merge。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # 脚本目录在仓库里，不留 __pycache__。
sys.path.insert(0, str(Path(__file__).resolve().parent))
from usage_collect import BAND_BOUNDS, INPUT_FIELDS, TOKEN_FIELDS, collect, parse_time, parse_window  # noqa: E402

PRICE_KEYS = {
    "input": "input_cost_per_token",
    "cache_read": "cache_read_input_token_cost",
    "cache_write_5m": "cache_creation_input_token_cost",
    "cache_write_1h": "cache_creation_input_token_cost_above_1hr",
    "output": "output_cost_per_token",
}
# 正好以 _tokens 结尾的才是长上下文加价线；后面再带 _batches、_priority 之类的是别的计费方式。
LINE_KEY = re.compile(r"(?:%s)_above_(\d+)k_tokens" % "|".join(PRICE_KEYS.values()))
DATE_SUFFIX = re.compile(r"-\d{8}$")


# ---------- 标价与折算 ----------

def load_rates(t3_home: Path):
    path = t3_home / "userdata" / "usage-model-rates.json"
    try:
        table = json.loads(path.read_text(encoding="utf-8-sig")).get("document")
    except (OSError, ValueError, AttributeError):
        table = None
    return path, table if isinstance(table, dict) else {}


def number(value):
    if type(value) in (int, float) and value >= 0 and (type(value) is int or math.isfinite(value)):
        return value
    return None


def find_entry(rates: dict, model: str):
    for name in (model, DATE_SUFFIX.sub("", model)):
        entry = rates.get(name)
        if isinstance(entry, dict) and number(entry.get("input_cost_per_token")) is not None \
                and number(entry.get("output_cost_per_token")) is not None:
            return entry
    return None


def price_lines(entry: dict, notes: set, model: str) -> list:
    """这个模型的加价线（单位：token），只留落在分段边界上的。"""
    lines = set()
    for key in entry:
        match = LINE_KEY.fullmatch(key)
        if not match or number(entry[key]) is None:
            continue
        line = int(match.group(1)) * 1000
        if line in BAND_BOUNDS:
            lines.add(line)
        else:
            notes.add(f"{model} 的加价线 {match.group(1)}K 不在分段边界上，按基础价算")
    return sorted(lines)


def band_cost(entry: dict, band: dict, line, model, notes=None) -> dict:
    """一段里五项各多少美元。line 是这一段够得着的最高加价线，None 表示按基础价。"""
    price = {}
    for field, key in PRICE_KEYS.items():
        value = number(entry.get(f"{key}_above_{line // 1000}k_tokens")) if line else None
        price[field] = number(entry.get(key)) if value is None else value
    if price["cache_write_1h"] is None:
        price["cache_write_1h"] = price["cache_write_5m"]
    for field in ("cache_read", "cache_write_5m", "cache_write_1h"):
        if price[field] is None:
            price[field] = price["input"]
            if notes is not None and band[field]:
                notes.add(f"{model} 缺缓存价，按输入价估算")
    return {field: band.get(field, 0) * price[field] for field in TOKEN_FIELDS}


def price_model(rates: dict, model: str, use: dict, notes: set, unknown: set) -> dict:
    """一个会话里一个模型的金额。标价表里没有时金额是 None。"""
    entry = find_entry(rates, model)
    if entry is None:
        unknown.add(model)
        return {"cost": None, "cost_base": None, "cache_read_cost": 0.0, "calls_above": 0}
    lines = price_lines(entry, notes, model)
    out = {"cost": 0.0, "cost_base": 0.0, "cache_read_cost": 0.0, "calls_above": 0}
    for band in use["bands"]:
        upper = band["le"]
        # 这一段的下界是上一条边界；下界过了线，整段的调用都按加价价。
        below = [b for b in BAND_BOUNDS if upper is None or b < upper]
        lower = below[-1] if below else 0
        line = max((x for x in lines if x <= lower), default=None)
        parts = band_cost(entry, band, line, model, notes)
        out["cost"] += sum(parts.values())
        out["cost_base"] += sum(band_cost(entry, band, None, model).values())
        out["cache_read_cost"] += parts["cache_read"]
        if line:
            out["calls_above"] += band["calls"]
    return out


# ---------- 取数 ----------

def fields(data, where, **expected):
    if not isinstance(data, dict):
        raise ValueError(f"{where} 应为对象")
    for key, types in expected.items():
        name = f"{where}.{key}"
        if key not in data:
            raise ValueError(f"{name} 缺字段")
        types = types if isinstance(types, tuple) else (types,)
        if type(data[key]) not in types or (int in types and type(data[key]) is int and data[key] < 0):
            raise ValueError(f"{name} 类型或取值不对")


def strings(values, where):
    if not all(isinstance(value, str) for value in values):
        raise ValueError(f"{where} 的各项应为字符串")


def counts(values, where):
    for key, value in values.items():
        if type(value) is not int or value < 0:
            raise ValueError(f"{where}.{key} 应为非负整数")


def validate_record(data):
    schema = data["schema"]
    if type(schema) is not int:
        raise ValueError("schema 要是数字 1 或 2")
    if schema not in (1, 2):
        raise ValueError(f"不认识的 schema {schema}")
    nullable_text = (str, type(None))
    fields(data, "$", task=str, keys=list, machine=str, env_id=str, collected_at=str,
           since=nullable_text, until=nullable_text, sources=dict, sessions=list, delegations=list, notes=list)
    strings(data["keys"], "$.keys")
    strings(data["notes"], "$.notes")
    if not data["machine"]:
        raise ValueError("$.machine 不能为空")
    if parse_time(data["collected_at"]) is None:
        raise ValueError("$.collected_at 要 ISO 时间")
    try:
        parse_window(data["since"], data["until"])
    except ValueError as error:
        raise ValueError(f"$.since / $.until：{error}") from None
    for provider in ("claude", "codex"):
        fields(data["sources"].get(provider), f"$.sources.{provider}", dir=str, found=bool, files=int, matched=int)
    for index, d in enumerate(data["delegations"]):
        where = f"$.delegations[{index}]"
        fields(d, where, env=str, provider=str, model=str, count=int)
        if schema == 2:
            fields(d, where, lead=str)
            if not d["lead"]:
                raise ValueError(f"{where}.lead 不能为空")
    roles = ("lead", "child", "mention", "other")
    band_fields = dict.fromkeys(("calls", *TOKEN_FIELDS), int)
    for index, s in enumerate(data["sessions"]):
        where = f"$.sessions[{index}]"
        fields(s, where, provider=str, id=str, role=str, parent=nullable_text, label=str, started=nullable_text,
               ended=nullable_text, hits=int, tools=dict, models=dict)
        if not s["id"] or s["provider"] not in ("claude", "codex") or s["role"] not in (*roles, "native"):
            raise ValueError(f"{where} 的 id、provider 或 role 取值不对")
        counts(s["tools"], f"{where}.tools")
        if schema == 2:
            fields(s, where, caveats=dict)
            counts(s["caveats"], f"{where}.caveats")
            if s["role"] == "native":
                fields(s, where, parent=str, parent_role=str)
                if not s["parent"] or s["parent_role"] not in roles:
                    raise ValueError(f"{where} 的 parent 或 parent_role 取值不对")
        for model, use in s["models"].items():
            model_path = f"{where}.models[{model!r}]"
            fields(use, model_path, max_call_input=int, reasoning=int, bands=list, **band_fields)
            previous, sums = -1, Counter()
            for pos, band in enumerate(use["bands"]):
                band_path = f"{model_path}.bands[{pos}]"
                fields(band, band_path, le=(int, type(None)), **band_fields)
                upper = band["le"]
                if upper not in (*BAND_BOUNDS, None):
                    raise ValueError(f"{band_path}.le 取值不对")
                order = len(BAND_BOUNDS) if upper is None else BAND_BOUNDS.index(upper)
                if order <= previous:
                    raise ValueError(f"{band_path}.le 未按边界递增")
                previous = order
                sums.update({key: band[key] for key in band_fields})
            for key in band_fields:
                if sums[key] != use[key]:
                    raise ValueError(f"{model_path}.bands 的 {key} 相加不等于合计")


def machine_key(record):
    return ("env", record["env_id"]) if record["env_id"] else ("machine", record["machine"])


def select_records(records):
    reminders = []
    keyed = [entry for entry in records if entry[1]["keys"]]
    if keyed and len(keyed) != len(records):
        names = sorted({r["machine"] for _, r in records if not r["keys"]})
        reminders.append("这些机器的记录是不按标记筛（--all）采的，和任务记录混在一起，没有计入：" + "、".join(names))
        records = keyed
    if len({r["task"] for _, r in records}) > 1:
        raise ValueError("用量记录的任务不同：\n" + "\n".join(f"{path}：{r['task']!r}" for path, r in records))
    latest = {}
    origins = {}
    for path, record in records:
        key = machine_key(record)
        for session in record["sessions"]:
            identity = (session["provider"], session["id"])
            previous_key, previous_path = origins.setdefault(identity, (key, path))
            if key != previous_key:
                raise ValueError(f"{previous_path} 和 {path} 都有 {identity[0]} 会话 {identity[1]}，"
                                 "像是同一台机器交了两份记录，留一份。")
        window = parse_window(record["since"], record["until"])
        stamp = parse_time(record["collected_at"])
        if key in latest:
            old_path, _, old_window, old_stamp = latest[key]
            if window != old_window:
                raise ValueError(f"同一台机器的记录时间段不同：{old_path}、{path}")
            if stamp <= old_stamp:
                continue
        latest[key] = (path, record, window, stamp)
    selected = [entry[1] for entry in latest.values()]
    duplicate_names = Counter(r["machine"] for r in selected)
    for r in selected:
        name = r["machine"]
        r["display_machine"] = f"{name} ({r['env_id'][:8]})" if duplicate_names[name] > 1 and r["env_id"] else name
    return selected, reminders


def load_records(folder: Path):
    records, skipped = [], []
    for path in sorted(folder.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict) or "schema" not in data:
            skipped.append(path.name)
            continue
        try:
            validate_record(data)
        except ValueError as error:
            raise ValueError(f"{path}：{error}") from None
        records.append((path, data))
    selected, reminders = select_records(records)
    return selected, skipped, reminders


def selection_reminders(sessions, option, prefixes):
    candidates = {(s["machine"], s["provider"], s["id"]) for s in sessions}
    natives = [s for s in sessions if s["role"] == "native"]
    candidates.update((s["machine"], s["provider"], s["parent"]) for s in natives if s["parent"])
    reminders = []
    for prefix in prefixes:
        if any(s["id"].startswith(prefix) and not (s["parent"] or "").startswith(prefix) for s in natives):
            reminders.append(f"{option} {prefix} 对上了 native 会话号，native 要用父会话号。")
        matches = sorted((machine, sid) for machine, _, sid in candidates if sid.startswith(prefix))
        if not matches:
            reminders.append(f"{option} {prefix} 没有对上任何会话")
        elif len(matches) > 1:
            reminders.append(f"{option} {prefix} 对上多个会话：" + "、".join(f"{m} {sid[:12]}" for m, sid in matches))
    return reminders


def delegation_coverage(records, lead, work):
    included_leads = {(s["machine_key"], s["id"]) for s in lead}
    targets = {r["env_id"]: machine_key(r) for r in records if r["env_id"]}
    names = {machine_key(r): r.get("display_machine", r["machine"]) for r in records}
    children = Counter(s["machine_key"] for s in work if s["role"] != "native")
    missing, dispatched = Counter(), Counter()
    for record in records:
        origin = machine_key(record)
        for d in record["delegations"]:
            if not d["count"] or (record["schema"] == 2 and (origin, d["lead"]) not in included_leads):
                continue
            target = origin if d["env"] == "local" else targets.get(d["env"])
            if target is None:
                missing[d["env"]] += d["count"]
            else:
                dispatched[target] += d["count"]
    no_children, reminders = [], []
    for target, count in sorted(dispatched.items()):
        actual = children[target]
        if count and not actual:
            no_children.append(
                f"往 {names[target]} 派过 {count} 个包，它的记录里没有计入的子任务会话。"
                "检查那台机器采集时的 --task 和时间段；看是不是被 --exclude 剔掉了，"
                "或被认成了只是提到任务名的会话（见上表，用 --include 算进来）。")
        elif actual < count:
            reminders.append(f"往 {names[target]} 派过 {count} 个包，计入了 {actual} 个子任务会话；"
                             "少的可能是派发失败、被取消，或没统计到。")
    return missing, no_children, reminders


def gather(records: list, rates: dict, excluded: list, include_mentions: bool, included: list) -> dict:
    """把几份记录合成两边的账。"""
    notes, unknown, reminders = set(), set(), []
    all_mode = all(not r["keys"] for r in records)
    by_id = {}
    for record in records:
        identity = machine_key(record)
        machine = record.get("display_machine", record["machine"])
        for session in record["sessions"]:
            key = (identity, session["provider"], session["id"])
            by_id.setdefault(key, dict(session, machine=machine, machine_key=identity))
    sessions = list(by_id.values())

    prefixes = tuple(p for p in excluded if p)
    wanted = tuple(p for p in included if p)
    reminders += selection_reminders(sessions, "--exclude", prefixes)
    reminders += selection_reminders(sessions, "--include", wanted)
    dropped = []
    if prefixes:
        kept = []
        for s in sessions:
            gone = s["id"].startswith(prefixes) or (s["role"] == "native" and (s.get("parent") or "").startswith(prefixes))
            (dropped if gone else kept).append(s)
        sessions = kept
        if dropped:
            reminders.append(f"按 --exclude 剔除了 {len(dropped)} 个会话：" + "、".join(f"{s['machine']} {s['id'][:8]}" for s in dropped))

    for s in sessions:
        s["priced"] = {m: price_model(rates, m, use, notes, unknown) for m, use in s["models"].items()}
    lead, work, mentions, pulled = [], [], [], []
    for s in sessions:
        owner_id, owner_role = s["id"], s["role"]
        if s["role"] == "native":
            owner_id = s["parent"] or ""
            owner = by_id.get((s["machine_key"], s["provider"], owner_id))
            owner_role = owner["role"] if owner else s.get("parent_role", "other")
        if all_mode:
            work.append(s)
        elif s["role"] == "lead":
            lead.append(s)
        elif owner_role == "mention" and not include_mentions:
            if owner_id.startswith(wanted):
                work.append(s)
                pulled.append(s)
            else:
                mentions.append(s)
        else:
            work.append(s)
    if pulled:
        reminders.append(f"按 --include 计入了 {len(pulled)} 个会话：" + "、".join(f"{s['machine']} {s['id'][:8]}" for s in pulled))
    missing, no_children, partial = delegation_coverage(records, lead, work)
    reminders += partial

    if not all_mode and not lead:
        reminders.append("没有 lead 会话：负责人的花费没有统计到（在负责人那台机器上采集，或用 --also 加标记）")
    if unknown:
        reminders.append("标价表里没有这些模型，金额记为 —：" + "、".join(sorted(unknown)))
    reminders += sorted(notes)
    for record in records:
        reminders += [f"{record.get('display_machine', record['machine'])}：{n}" for n in record["notes"]]
    return {"records": records, "all_mode": all_mode, "lead": lead, "work": work, "mentions": mentions,
            "missing": missing, "no_children": no_children, "reminders": reminders}


# ---------- 汇总 ----------

def session_cost(session: dict):
    costs = [p["cost"] for p in session["priced"].values() if p["cost"] is not None]
    return sum(costs) if costs else None


def add_known(total, value):
    return total if value is None else (total or 0.0) + value


def by_model(sessions: list) -> list:
    rows = {}
    for s in sessions:
        for model, use in s["models"].items():
            priced = s["priced"][model]
            row = rows.setdefault(model, {"model": model, "sessions": 0, "calls": 0, "tokens": 0, "input": 0,
                                          "cache_read": 0, "cache_write": 0, "output": 0, "cost": None,
                                          "cost_base": None, "calls_above": 0, "by_machine": {},
                                          "cache_read_cost": 0.0})
            row["sessions"] += 1
            row["calls"] += use["calls"]
            row["tokens"] += sum(use[f] for f in TOKEN_FIELDS)
            row["input"] += use["input"]
            row["cache_read"] += use["cache_read"]
            row["cache_write"] += use["cache_write_5m"] + use["cache_write_1h"]
            row["output"] += use["output"]
            row["cost"] = add_known(row["cost"], priced["cost"])
            row["cost_base"] = add_known(row["cost_base"], priced["cost_base"])
            row["cache_read_cost"] += priced["cache_read_cost"]
            row["calls_above"] += priced["calls_above"]
            row["by_machine"][s["machine"]] = add_known(row["by_machine"].get(s["machine"]), priced["cost"])
    return sorted(rows.values(), key=lambda r: (-(r["cost"] or 0.0), -r["tokens"]))


def total_cost(rows: list) -> float:
    return sum(r["cost"] or 0.0 for r in rows)


def mention_rows(sessions: list) -> list:
    """没计入的 mention 会话，一行一个；金额含它的 native，就是 --include 之后会多出来的数。"""
    groups = {}
    for s in sessions:
        owner = s["parent"] if s["role"] == "native" else s["id"]
        key = (s["machine_key"], s["provider"], owner)
        row = groups.setdefault(key, {"machine": s["machine"], "id": owner[:8], "hits": 0,
                                     "cost": None, "natives": 0, "label": ""})
        row["cost"] = add_known(row["cost"], session_cost(s))
        if s["role"] == "native":
            row["natives"] += 1
        else:
            row.update(hits=s["hits"], label=s["label"])
    rows = list(groups.values())
    for row in rows:
        if row["cost"] is not None:
            row["cost"] = round(row["cost"], 2)
    return sorted(rows, key=lambda r: -(r["cost"] or 0.0))


def top_sessions(sessions: list, count: int) -> list:
    out = []
    for s in sessions:
        cost = session_cost(s)
        calls = sum(u["calls"] for u in s["models"].values())
        inputs = sum(u[f] for u in s["models"].values() for f in INPUT_FIELDS)
        main_model = max(s["models"], key=lambda m: (s["priced"][m]["cost"] or 0.0, s["models"][m]["calls"]), default="?")
        if len(s["models"]) > 1:
            main_model += f" +{len(s['models']) - 1}"
        out.append({"machine": s["machine"], "id": s["id"][:8], "role": s["role"], "model": main_model, "calls": calls,
                    "uncertain": bool(s.get("caveats")),
                    "avg_input": round(inputs / calls) if calls else 0,
                    "max_input": max((u["max_call_input"] for u in s["models"].values()), default=0),
                    "cost": None if cost is None else round(cost, 2), "label": s.get("label") or ""})
    out.sort(key=lambda r: (-(r["cost"] or 0.0), -r["calls"]))
    return out[:max(0, count)]


# ---------- 输出 ----------

def money(value) -> str:
    return "—" if value is None else f"{value:.2f}"


def model_table(rows: list, machines: bool) -> list:
    head = (f"{'模型':<22} {'会话':>4} {'调用':>6} {'token(M)':>9} {'输出(M)':>7} {'金额$':>9} {'缓存读占额':>6} "
            f"{'均输入(K)':>7} {'过线调用':>4}")
    lines = [head + ("  各机器$" if machines else "")]
    for r in rows:
        share = f"{100 * r['cache_read_cost'] / r['cost']:.0f}%" if r["cost"] else "—"
        inputs = r["input"] + r["cache_read"] + r["cache_write"]
        average = inputs / r["calls"] / 1000 if r["calls"] else 0
        line = (f"{r['model']:<24} {r['sessions']:>5} {r['calls']:>7} {r['tokens'] / 1e6:>9.1f} {r['output'] / 1e6:>9.2f} "
                f"{money(r['cost']):>10} {share:>9} {average:>10.0f} {r['calls_above']:>7}")
        if machines:
            line += "  " + "；".join(f"{name} {money(cost)}" for name, cost in sorted(r["by_machine"].items()))
        if r["cost"] is not None and money(r["cost"]) != money(r["cost_base"]):
            line += f"（不算加价档 {money(r['cost_base'])}）"
        lines.append(line)
    return lines


def title_lines(data: dict, rates_path: Path, rates: dict) -> list:
    machines = {}
    for record in data["records"]:
        name = record.get("display_machine", record["machine"])
        entry = machines.setdefault(name, {"ids": set(), "codex": False})
        entry["ids"].update((s["provider"], s["id"]) for s in record["sessions"])
        entry["codex"] = entry["codex"] or bool(((record.get("sources") or {}).get("codex") or {}).get("found"))
    lines = ["合并了这些机器的记录：" + "；".join(
        f"{name}（{len(e['ids'])} 个会话，{'有' if e['codex'] else '无'} Codex 记录）" for name, e in machines.items())]
    lines.append(f"标价表：{rates_path}" + ("" if rates else "（读不到，金额全部记为 —）"))
    lines.append("金额按标价折算，不是订阅实际扣费。")
    return lines


CAVEAT_TEXT = {
    "multi_file": "读到 {n} 个文件，多文件用量未对账",
    "mixed_sources": "文件分别用了逐次记录和累计记录",
    "total_mismatch": "有 {n} 个文件的逐次用量与累计增量对不上",
    "gap_calls": "有 {n} 次调用的大小是从累计差额推的，是否过加价线可能判错",
    "skipped_usage": "跳过 {n} 条无效用量",
    "bad_lines": "有 {n} 行记录读不出来（文件可能正在写），跳过了",
}


def render(data: dict, rates_path: Path, rates: dict, top: int, period: str = ""):
    """返回（输出的行，--json 的内容）。"""
    work, lead = by_model(data["work"]), by_model(data["lead"])
    work_cost, lead_cost = total_cost(work), total_cost(lead)
    tasks = sorted({r.get("task") for r in data["records"] if r.get("task")})
    counted = data["lead"] + data["work"]
    ranked = top_sessions(counted, top)
    mentioned = mention_rows(data["mentions"])
    uncertain = [{k: s[k] for k in ("machine", "id", "role", "caveats")} for s in counted if s.get("caveats")]
    reminders = []
    for s in uncertain:
        detail = "；".join(CAVEAT_TEXT.get(key, "{key} {n}").format(key=key, n=n) for key, n in s["caveats"].items())
        reminders.append(f"数字可能不准 · {s['machine']} {s['id'][:8]}（{s['role']}）：{detail}。")
    reminders += data["reminders"]
    unpriced = Counter()
    for r in lead + work:
        if r["cost"] is None:
            unpriced[r["model"]] += r["calls"]
    missing_price = ""
    if unpriced:
        details = "、".join(f"{model} {n} 次" for model, n in sorted(unpriced.items()))
        missing_price = f"缺标价 {sum(unpriced.values())} 次调用（{details}）"
    share_withheld = []
    if data["missing"]:
        share_withheld.append("missing_records")
    if data["no_children"]:
        share_withheld.append("no_child_sessions")
    if unpriced:
        share_withheld.append("unpriced")
    share = None
    lines = []

    if data["all_mode"]:
        calls = sum(r["calls"] for r in work)
        lines.append(f"{period or '不按任务筛'}本机所有会话：{calls} 次调用")
        lines += title_lines(data, rates_path, rates)
        lines += [""] + model_table(work, False)
        if missing_price:
            lines.append(f"已标价小计 ${work_cost:.2f} · {missing_price}，无法计算额度比率。")
        else:
            lines.append(f"合计 ${work_cost:.2f}")
            lines.append("除以这段时间某个额度窗口涨的点数，就是那个窗口每个点折合多少美元。同一账户在别的机器上有活动时会偏低。")
    else:
        lines.append("任务 " + " / ".join(tasks or ["?"]) + " · 用量统计")
        spans = {(r.get("since") or "", r.get("until") or "") for r in data["records"]}
        shown = sorted(spans - {("", "")})
        if shown:
            lines.append("只算这段时间里的调用：" + "；".join(f"{a or '最早'} 到 {b or '现在'}" for a, b in shown))
        if len(spans) > 1:
            reminders.append("各台机器采集时给的时间范围不一样，合计只能当参考。")
        lines += title_lines(data, rates_path, rates)
        lines += ["", "派出去的活（按模型）"] + model_table(work, True)
        lines += ["", "负责人（按模型）"] + model_table(lead, False)
        if mentioned:
            lines += ["", "只是提到任务名的会话（没计入）"]
            for r in mentioned:
                natives = f"（含 {r['natives']} 个 native）" if r["natives"] else ""
                lines.append(f"  {r['machine']}  {r['id']}  命中 {r['hits']:>3}  金额$ {money(r['cost']):>8}{natives}  {r['label']}")
            lines.append("只是提到任务名的会话缺省不计入；确实属于这个任务的，用 --include <会话号前缀> 算进来。")
            lines.append("认不出是哪个会话时，采集时加 --label-first-line。")
        lines += ["", f"花得最多的 {len(ranked)} 条会话",
                  f"{'机器':<14} {'会话':<8} {'角色':<7} {'模型':<24} {'调用':>5} {'均输入K':>7} {'最大K':>6} {'金额$':>9}  label"]
        lines += [f"{r['machine']:<16} {r['id'] + ('*' if r['uncertain'] else ''):<10} {r['role']:<9} {r['model']:<26} {r['calls']:>5} "
                  f"{r['avg_input'] / 1000:>9.0f} {r['max_input'] / 1000:>7.0f} {money(r['cost']):>10}  {r['label']}" for r in ranked]
        if any(r["uncertain"] for r in ranked):
            lines.append("* 这个会话的数字可能不准，原因见下方提醒。")
        lines.append("")
        count = len(data["work"])
        if missing_price:
            lines.append(f"已标价小计：负责人 ${lead_cost:.2f} · 派出去的活 ${work_cost:.2f} · {missing_price}。")
        elif not share_withheld:
            total = work_cost + lead_cost
            share = lead_cost / total if data["lead"] and total else None
            shown = f"{100 * share:.0f}%" if share is not None else "—"
            lines.append(f"合计：负责人 ${lead_cost:.2f} · 派出去的活 ${work_cost:.2f}（{count} 个会话）· 负责人占比 {shown}")
        else:
            lines.append(f"合计：负责人 ${lead_cost:.2f} · 已统计到的派出去的活 ${work_cost:.2f}")
        lines += data["no_children"]
        if data["missing"]:
            for env, number_of in sorted(data["missing"].items()):
                lines.append(f"往 env {env} 派过 {number_of} 个包，这里没有那台机器的记录。")
            lines.append(f"补法：到那台机器上跑 usage_collect.py --task {tasks[0] if tasks else '<任务>'} --out <文件>"
                         "（装了 T3 的机器会自己认出 environmentId，认不出时加 --env-id <id>），把结果放进同一个目录再 --merge。")

    if reminders:
        lines += ["", "提醒："] + [f"  - {r}" for r in reminders]
    if not data["all_mode"]:
        tools = Counter()
        for s in data["lead"]:
            tools.update(s.get("tools") or {})
        if tools:
            lines.append("负责人自己的工具调用：" + "、".join(f"{name} {n}" for name, n in tools.most_common(8)))

    def clean(rows):
        return [{k: (round(v, 2) if k in ("cost", "cost_base") and v is not None else
                     {m: None if c is None else round(c, 2) for m, c in v.items()} if k == "by_machine" else v)
                 for k, v in r.items() if k != "cache_read_cost"} for r in rows]

    summary = {
        "task": tasks[0] if tasks else "",
        "machines": sorted({r.get("display_machine", r["machine"]) for r in data["records"]}),
        "work": clean(work), "lead": clean(lead),
        "work_cost": round(work_cost, 2), "lead_cost": round(lead_cost, 2),
        "lead_share": None if share is None else round(share, 4),
        "share_withheld": share_withheld,
        "uncertain": uncertain,
        "missing_envs": [{"env": env, "count": n} for env, n in sorted(data["missing"].items())],
        "mentions": mentioned,
        "top": [{k: v for k, v in row.items() if k != "uncertain"} for row in ranked],
        "notes": reminders + data["no_children"],
    }
    return lines, summary


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="T3 团队分工的用量统计（只读）", formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="负责人会话的全部调用都会算进来；同一个会话先后做过几个任务时，\n用 --task 加 --since / --until 切出这个任务的起止（多台机器时，在 usage_collect.py 上给同样的两个参数）。")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--task", help="任务目录名（brief 路径里出现的那一段）")
    source.add_argument("--merge", help="合并这个目录里各机器的用量记录")
    source.add_argument("--between", nargs=2, metavar=("起", "止"), help="统计一段时间里本机所有会话，ISO 时间")
    parser.add_argument("--days", type=float, help="只看最近多少天；不带 --task 时统计本机所有会话")
    parser.add_argument("--since", help="和 --task 一起用：只算这个时刻（含）之后的调用，ISO 时间，不带时区按 UTC")
    parser.add_argument("--until", help="和 --task 一起用：只算这个时刻之前的调用")
    parser.add_argument("--projects-dir", default=str(Path.home() / ".claude" / "projects"))
    parser.add_argument("--codex-dir", help="Codex 会话目录")
    parser.add_argument("--t3-home", default=str(Path.home() / ".t3"), help="T3 数据目录，读标价表和本机 environmentId")
    parser.add_argument("--exclude", action="append", default=[], help="剔除的会话号前缀，可重复")
    parser.add_argument("--include", action="append", default=[], help="计入的 mention 会话号前缀，可重复")
    parser.add_argument("--include-mentions", action="store_true", help="mention 会话全部算进派出去的活")
    parser.add_argument("--top", type=int, default=12, help="花得最多的会话列几条")
    parser.add_argument("--json", help="把合并后的数写成 JSON")
    parser.add_argument("--no-label", action="store_true", help="--task 采集时清空全部标签")
    parser.add_argument("--label-first-line", action="store_true", help="--task 采集时没有任务书路径可取首行")
    args = parser.parse_args()

    if args.days is not None and (args.merge or args.between or not math.isfinite(args.days) or args.days <= 0):
        parser.error("--days 要大于 0，不能和 --merge、--between 一起用")
    if args.since or args.until:
        if not args.task or args.days is not None:
            parser.error("--since / --until 只和 --task 一起用，不和 --days 一起用；多台机器时在 usage_collect.py 上给")
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=args.days)).strftime("%Y-%m-%dT%H:%M:%SZ") if args.days else None
    rates_path, rates = load_rates(Path(args.t3_home).expanduser())
    local = {"claude_dir": args.projects_dir, "codex_dir": args.codex_dir, "t3_home": args.t3_home}
    period, skipped, record_reminders = "", [], []

    if args.merge:
        folder = Path(args.merge).expanduser()
        try:
            records, skipped, record_reminders = load_records(folder)
        except ValueError as error:
            parser.error(str(error))
        if not records:
            print(f"{folder} 里没有用量记录（schema 1 或 2 的 *.json）。先在各机器上跑 usage_collect.py --out。")
            if skipped:
                print("跳过的文件：" + "、".join(skipped))
            return 0
    elif args.task:
        task = args.task.strip().strip("/\\")
        if not task:
            parser.error("--task 不能是空的")
        try:
            records = [collect([task], since=args.since if args.since is not None else since, until=args.until,
                               want_label=not args.no_label, label_first_line=args.label_first_line, **local)]
        except ValueError as error:
            parser.error(str(error))
    elif args.between or args.days:
        start, end = (args.between or (since, now.strftime("%Y-%m-%dT%H:%M:%SZ")))
        try:
            begin, finish = parse_window(start, end)
        except ValueError as error:
            parser.error(f"--between：{error}")
        records = [collect(None, since=start, until=end, **local)]
        period = f"{begin.astimezone(timezone.utc):%Y-%m-%d %H:%M} 到 {finish.astimezone(timezone.utc):%Y-%m-%d %H:%M}（UTC）"
    else:
        parser.print_help()
        return 0

    if not args.merge and not any(s["found"] for s in records[0]["sources"].values()):
        print("没找到会话记录目录：" + "、".join(s["dir"] for s in records[0]["sources"].values())
              + "。用 --projects-dir 或 --codex-dir 指定。")
        return 0

    data = gather(records, rates, args.exclude, args.include_mentions, args.include)
    data["reminders"] += record_reminders
    if skipped:
        data["reminders"].append("这些 JSON 不是用量记录，跳过了：" + "、".join(skipped))
    if args.task and not (data["lead"] or data["work"] or data["mentions"] or data["missing"]
                          or records[0]["notes"] or args.include or args.exclude):
        print(f"任务 {records[0]['task']}：没找到提到这个任务目录名的会话。检查名字，或用 --days 放宽范围。")
        return 0
    lines, summary = render(data, rates_path, rates, args.top, period)
    print("\n".join(lines))
    if args.json:
        target = Path(args.json).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(summary, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"已写入 {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
