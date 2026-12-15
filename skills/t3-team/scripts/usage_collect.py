#!/usr/bin/env python3
"""把本机的会话记录读成一份用量记录（schema 2，只读）——每台机器跑一次，负责人用 usage_report.py --merge 合并。

读 Claude Code 的会话记录（~/.claude/projects）和 Codex 的会话记录（$CODEX_HOME/sessions 或 ~/.codex/sessions）。
标签缺省只用任务书路径或子代理类型和描述；--label-first-line 可显式取首行。

用法：
  python3 usage_collect.py --task <任务目录名> [--also <标记>]… [--since <ISO>] [--until <ISO>]
                           [--machine <名字>] [--env-id <T3 environmentId>] [--t3-home <目录>] [--out <文件>]
                           [--no-label | --label-first-line] [--claude-dir <目录>] [--codex-dir <目录>]
  python3 usage_collect.py --all --since <ISO> --until <ISO> [上面其余参数]

  --since / --until 接受 2026-12-11 或 2026-12-11T08:00:00Z，不带时区按 UTC，左闭右开。
  --out 不给时 JSON 打到标准输出（纯 ASCII，可以整段贴回去）；给人看的小结打到标准错误。
  --env-id 是这台机器的 T3 environmentId，合并时用它核对派出去的包有没有都统计到。
  不给时读 <t3-home>/userdata/environment-id（--t3-home 缺省 ~/.t3），读不到就是空串。
  给了 --since 时，按修改时间预筛文件，并补读识别会话身份所需的旧文件。

负责人会话的全部调用都会算进来；同一个会话先后做过几个任务时，
用 --since / --until 切出这个任务的起止。

会话记录不是公开接口，格式可能随版本变化：读不出来的文件记进 notes，脚本正常退出。
"""
import argparse
import bisect
import collections
import datetime
import json
import os
import re
import socket
import sys
from pathlib import Path

SCHEMA = 2
# 按单次总输入分段的边界，合并时算“过线就整次加价”用，不能改。最后一段是超过末尾边界的。
BAND_BOUNDS = (100000, 128000, 200000, 272000, 500000, 1000000)
TOKEN_FIELDS = ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output")
INPUT_FIELDS = TOKEN_FIELDS[:4]
LABEL_MAX = 80
LEAD_MIN_CALLS = 10

REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
BRIEF_PATH = re.compile(r"briefs[/\\][A-Za-z0-9_./\\-]*?\.md")
BRIEF_SUFFIX = re.compile(r"[A-Za-z0-9_]")
T3_HEADER = re.compile(r"^\s*\[T3 Code:[^\]]*\]")
PARENT_THREAD = re.compile(r'T3 thread "([^"]+)"')
PARENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9:%._-]{0,199}")


def parse_time(text):
    """ISO 时间转成带时区的 datetime；不带时区的按 UTC。读不出来返回 None。"""
    if not isinstance(text, str):
        return None
    try:
        text = re.sub(r"(?<=\d{2}:\d{2}:\d{2})[.,](\d+)",
                      lambda match: "." + match[1][:6].ljust(6, "0"), text.strip())
        stamp = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=datetime.timezone.utc)


def parse_window(since, until):
    start, end = parse_time(since), parse_time(until)
    if (since is not None and start is None) or (until is not None and end is None):
        raise ValueError("时间要写成 2026-12-11 或 2026-12-11T08:00:00Z")
    if start is not None and end is not None and start >= end:
        raise ValueError("起点必须早于终点")
    return start, end


def _iso(stamp):
    return stamp.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if stamp else None


def default_claude_dir():
    return Path.home() / ".claude" / "projects"


def default_codex_dir():
    home = os.environ.get("CODEX_HOME")
    return (Path(home) if home else Path.home() / ".codex") / "sessions"


def _clip(text):
    return re.sub(r"[\r\n\t]+", " ", text).strip()[:LABEL_MAX]


def _first_line(text):
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""


def _brief_path(text):
    """消息里的第一个 briefs/ 路径；文件名以 _ 开头的是各包公用的，没有别的才用它。"""
    found = [match[0].replace("\\", "/") for match in BRIEF_PATH.finditer(text)
             if not BRIEF_SUFFIX.match(text, match.end())]
    own = [path for path in found if not path.rsplit("/", 1)[-1].startswith("_")]
    return (own or found or [""])[0]


def _parent_thread(text):
    header = T3_HEADER.match(text)
    found = PARENT_THREAD.search(header[0]) if header else None
    return found[1] if found and PARENT_ID.fullmatch(found[1]) else None


def _session_label(text, want_label, label_first_line):
    if not want_label:
        return ""
    if text.startswith("[T3 Code:"):
        brief = _brief_path(text)
        return _clip(brief or (_first_line(T3_HEADER.sub("", text)).lstrip("#") if label_first_line else ""))
    return _clip(_first_line(text)) if label_first_line else ""


def _read_session(path, notes, read, *args):
    try:
        return read(path, *args)
    except OSError as error:
        notes.append(f"读不了会话文件 {path.name}：{type(error).__name__}")
        return None


def _session_rows(stream):
    """无效行返回空记录，让调用方按会话记录行数。读错误交给文件级处理。"""
    for raw in stream:
        try:
            line = raw.decode("utf-8-sig")
            entry = json.loads(line)
        except (ValueError, RecursionError):
            yield "", None
            continue
        yield line, entry if isinstance(entry, dict) else None


def _invalid_usage_note(notes, sessions):
    if sessions:
        ids = "、".join(sid[:8] for _, sid in sorted(sessions))
        notes.append(f"有 {len(sessions)} 个命中的会话因为用量数据全部不合法没有收进来：{ids}")


def _nonnegative_int(value):
    return type(value) is int and value >= 0


def _older_than(path, since):
    """会话文件最后一次写入早于时间窗口起点，里面不会有窗口内的调用。"""
    return since is not None and path.stat().st_mtime < since.timestamp()


def _needles(keys):
    """标记在记录里可能出现的两种写法：原样，或被 JSON 转成 \\uXXXX。"""
    forms = []
    for key in keys:
        for form in (json.dumps(key, ensure_ascii=False)[1:-1], json.dumps(key)[1:-1]):
            if form not in forms:
                forms.append(form)
    return forms


def _mentions_any(path, needles):
    """整个文件里有没有任一标记。没有的会话一定不收，省掉逐行解析。"""
    raw = [n.encode("utf-8") for n in needles]
    overlap = max(len(n) for n in raw)
    tail = b""
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1 << 18)
            if not chunk:
                return False
            # 第二个判断接住跨两块的标记。
            seam = tail + chunk[:overlap]
            if any(n in chunk or n in seam for n in raw):
                return True
            tail = chunk[-overlap:]


def _claude_tokens(usage):
    if not isinstance(usage, dict):
        return None
    split = usage.get("cache_creation", {})
    if not isinstance(split, dict):
        return None
    if not ({"input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"} & usage.keys()
            or {"ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"} & split.keys()):
        return None
    write_5m = split.get("ephemeral_5m_input_tokens", 0)
    write_1h = split.get("ephemeral_1h_input_tokens", 0)
    write_total = usage.get("cache_creation_input_tokens", 0)
    if not _nonnegative_int(write_total):
        return None
    if not {"ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"} & split.keys():
        write_5m = write_total
    tokens = {
        "input": usage.get("input_tokens", 0),
        "cache_read": usage.get("cache_read_input_tokens", 0),
        "cache_write_5m": write_5m,
        "cache_write_1h": write_1h,
        "output": usage.get("output_tokens", 0),
    }
    if not all(_nonnegative_int(value) for value in tokens.values()):
        return None
    return tokens


def _scan_claude(path, keys, needles):
    """读一个会话文件：每次请求的用量、首条用户消息、工具调用、命中数。"""
    out = {"first_text": "", "t0": "", "hits": 0, "tools": {}, "skipped_usage": 0, "bad_lines": 0}
    usage_rows, request_ids = [], {}
    with path.open("rb") as handle:
        for number, (line, entry) in enumerate(_session_rows(handle)):
            if entry is None:
                out["bad_lines"] += 1
                continue
            stamp = entry.get("timestamp")
            if isinstance(stamp, str) and not out["t0"]:
                out["t0"] = stamp
            message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
            kind = entry.get("type")
            if kind == "user":
                if needles and any(n in line for n in needles):
                    out["hits"] += 1
                if not out["first_text"] and not entry.get("isMeta"):
                    content = message.get("content")
                    if isinstance(content, list):
                        content = "\n".join(str(p.get("text", "")) for p in content
                                            if isinstance(p, dict) and p.get("type") == "text")
                    if isinstance(content, str):
                        out["first_text"] = REMINDER.sub("", content).strip()
            elif kind == "assistant":
                request, message_id = entry.get("requestId"), message.get("id")
                model = message.get("model") or ""
                if not isinstance(request, str):
                    request = ""
                if not isinstance(message_id, str):
                    message_id = ""
                if message_id and request:
                    request_ids.setdefault(message_id, request)
                if "usage" in message and not (isinstance(model, str) and model.startswith("<")):
                    tokens = _claude_tokens(message["usage"])
                    if tokens is None or not (request or message_id) or not isinstance(model, str):
                        out["skipped_usage"] += 1
                    else:
                        usage_rows.append((request, message_id, parse_time(stamp), model or "?", tokens))
                parts = message.get("content")
                for index, part in enumerate(parts if isinstance(parts, list) else []):
                    if not isinstance(part, dict) or part.get("type") != "tool_use":
                        continue
                    name = part.get("name")
                    if not isinstance(name, str):
                        continue
                    given = part.get("input") if isinstance(part.get("input"), dict) else {}
                    target = None
                    if name.endswith("delegate_task"):
                        wanted = given.get("target") if isinstance(given.get("target"), dict) else {}
                        target = (str(wanted.get("environmentId") or "local"),
                                  str(wanted.get("providerInstanceId") or ""),
                                  str(wanted.get("model") or ""))
                    has_key = False
                    if keys:
                        text = json.dumps(given, ensure_ascii=False)
                        has_key = any(k in text for k in keys)
                    call_id = part.get("id")
                    if not isinstance(call_id, str) or not call_id:
                        call_id = "%s:%d:%d" % (path.stem, number, index)
                    short = name.split("__")[-1] if name.startswith("mcp__") else name
                    out["tools"][call_id] = (parse_time(stamp), short, has_key, target)
    out["usage_rows"], out["request_ids"] = usage_rows, request_ids
    return out


def _claude_requests(scan, aliases):
    requests = {}
    for request, message_id, stamp, model, tokens in scan["usage_rows"]:
        request = scan["request_ids"].get(message_id) or request
        if not request and len(aliases.get(message_id, ())) == 1:
            request = next(iter(aliases[message_id]))
        key = ("request", request) if request else ("message", message_id)
        previous = requests.get(key)
        if previous is not None:
            tokens = {field: max(value, previous[2][field]) for field, value in tokens.items()}
        requests[key] = stamp, model, tokens
    return requests


def _in_window(stamp, since, until):
    if since is None and until is None:
        return True
    if stamp is None:
        return False
    return (since is None or stamp >= since) and (until is None or stamp < until)


def _model_usage(calls):
    """[(模型, 用量)] → 每个模型的合计、最大单次总输入和分段。"""
    models = {}
    for model, use in calls:
        total = sum(use[f] for f in INPUT_FIELDS)
        entry = models.setdefault(model, {"calls": 0, "max_call_input": 0, **dict.fromkeys(TOKEN_FIELDS, 0),
                                          "reasoning": 0, "bands": {}})
        entry["calls"] += 1
        entry["max_call_input"] = max(entry["max_call_input"], total)
        upper = next((b for b in BAND_BOUNDS if total <= b), None)
        band = entry["bands"].setdefault(upper, {"le": upper, "calls": 0, **dict.fromkeys(TOKEN_FIELDS, 0)})
        band["calls"] += 1
        for field in TOKEN_FIELDS:
            entry[field] += use[field]
            band[field] += use[field]
    for entry in models.values():
        entry["bands"] = [entry["bands"][k] for k in sorted(entry["bands"], key=lambda b: (b is None, b or 0))]
    return models


def _claude_session(scan, sid, role, parent, label, aliases, seen_requests, conflicts, since, until):
    """把扫描结果做成一条会话记录；窗口内没有（未被别的会话算过的）调用时返回 None。"""
    calls, stamps = [], []
    for request, (stamp, model, use) in _claude_requests(scan, aliases).items():
        # 恢复会话时历史可能被复制到新文件，同一次请求只算一次。
        if not _in_window(stamp, since, until):
            continue
        owner = seen_requests.get(request)
        if owner is not None:
            owner_id, owner_role, owner_use = owner
            if owner_role != role:
                conflicts[((owner_id, owner_role), (sid, role))] += 1
            for field in TOKEN_FIELDS:
                owner_use[field] = max(owner_use[field], use[field])
            continue
        seen_requests[request] = (sid, role, use)
        calls.append((model, use))
        if stamp:
            stamps.append(stamp)
    if not calls:
        return None
    return {
        "provider": "claude", "id": sid, "role": role, "parent": parent, "label": label,
        "started": _iso(min(stamps)) if stamps else None, "ended": _iso(max(stamps)) if stamps else None,
        "hits": 0 if role == "native" else scan["hits"], "tools": {}, "models": calls,
        "caveats": {key: scan[key] for key in ("skipped_usage", "bad_lines") if scan[key]},
    }


def _collect_claude(root, keys, since, until, want_label, label_first_line, invalid_sessions):
    source = {"dir": str(root), "found": root.is_dir(), "files": 0, "matched": 0}
    sessions, delegations, notes = [], collections.Counter(), []
    if not source["found"]:
        return sessions, source, delegations, notes
    needles = _needles(keys)

    matched = []
    aliases = collections.defaultdict(set)
    for path in sorted(root.glob("*/*.jsonl")):
        source["files"] += 1
        older = _read_session(path, notes, _older_than, since)
        if older is None:
            continue
        subs = sorted((path.parent / path.stem / "subagents").rglob("agent-*.jsonl"))
        subs = [sub for sub in subs if _read_session(sub, notes, _older_than, since) is False]
        if older and not subs:
            continue
        if keys and not _read_session(path, notes, _mentions_any, needles):
            continue
        scan = _read_session(path, notes, _scan_claude, keys, needles)
        if scan and (scan["hits"] or not keys):
            children = []
            for sub in subs:
                inner = _read_session(sub, notes, _scan_claude, keys, needles)
                if inner:
                    children.append((sub, inner))
            matched.append((path, scan, children))
            for item in [scan, *(inner for _, inner in children)]:
                for message_id, request in item["request_ids"].items():
                    aliases[message_id].add(request)
    # 按开始时间排，复制过来的历史算在最早的那个会话上。
    matched.sort(key=lambda item: (item[1]["t0"], str(item[0])))

    seen_requests, seen_calls, conflicts = {}, set(), collections.Counter()
    for path, scan, subs in matched:
        sid, text = path.stem, scan["first_text"]
        t3 = text.startswith("[T3 Code:")
        label = _session_label(text, want_label, label_first_line)
        if t3 and (not keys or any(k in text for k in keys)):
            role = "child"
        elif not keys:
            role = "other"
        else:
            tools = list(scan["tools"].values())
            # 首条不含标记的 T3 会话多半是别的任务的子任务，读得再多也不算；自己派过带标记的活才是这边的负责人。
            if any(t[3] and t[2] for t in tools) or (not t3 and sum(t[2] for t in tools) >= LEAD_MIN_CALLS):
                role = "lead"
            else:
                role = "mention"
        session = _claude_session(scan, sid, role, _parent_thread(text), label,
                                  aliases, seen_requests, conflicts, since, until)
        if role == "lead" and session:
            counts = collections.Counter()
            for call_id, (stamp, name, marked, target) in scan["tools"].items():
                if call_id in seen_calls or not _in_window(stamp, since, until):
                    continue
                seen_calls.add(call_id)
                if target and marked:
                    delegations[(*target, sid)] += 1
                counts[name] += 1
            session["tools"] = dict(counts.most_common())
        if session:
            sessions.append(session)
            source["matched"] += 1
        elif scan["skipped_usage"] and not scan["usage_rows"]:
            invalid_sessions.add(("claude", sid))

        # 连子目录一起找：workflow 起的子代理在 subagents/workflows/wf_*/ 下。
        for sub, inner in subs:
            try:
                meta = json.loads(sub.with_name(sub.stem + ".meta.json").read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                meta = {}
            meta = meta if isinstance(meta, dict) else {}
            label = _clip("%s:%s" % (meta.get("agentType") or "?", meta.get("description") or "")) if want_label else ""
            native_id = sub.stem[len("agent-"):]
            native = _claude_session(inner, native_id, "native", sid, label,
                                     aliases, seen_requests, conflicts, since, until)
            if native:
                native["parent_role"] = role
                sessions.append(native)
            elif inner["skipped_usage"] and not inner["usage_rows"]:
                invalid_sessions.add(("claude", native_id))
    for ((owner_id, owner_role), (other_id, other_role)), count in conflicts.items():
        notes.append(f"会话 {owner_id[:8]}（{owner_role}）和 {other_id[:8]}（{other_role}）"
                     f"重复 {count} 次请求，计入 {owner_id[:8]}（{owner_role}）。")
    for session in sessions:
        session["models"] = _model_usage(session["models"])
    return sessions, source, delegations, notes


# ---------- Codex 记录的读法 ----------

_CODEX_TOKEN_FIELDS = (
    "input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens",
)
_CODEX_BAND_FIELDS = (
    "calls", "input", "cache_read", "cache_write_5m", "cache_write_1h", "output",
)
_CODEX_BANDS = (100000, 128000, 200000, 272000, 500000, 1000000, None)
_CODEX_SCAFFOLD = re.compile(r"\A# AGENTS\.md instructions for [^\n]+\s*<INSTRUCTIONS>")
_CODEX_ROLLOUT_ID = re.compile(r"rollout-(?:\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}|\d+)-(.+)\.jsonl")


def _codex_tokens(usage):
    if not isinstance(usage, dict) or "input_tokens" not in usage or "output_tokens" not in usage:
        return None
    counts = tuple(usage.get(field, 0) for field in _CODEX_TOKEN_FIELDS)
    if not all(_nonnegative_int(count) for count in counts):
        return None
    if counts[1] > counts[0] or counts[3] > counts[2]:
        return None
    return counts


def _codex_difference(new, old):
    return tuple(current - previous for current, previous in zip(new, old))


def _codex_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part["text"] for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    return ""


def _codex_identity(payload, timestamp, line, file):
    item_id = payload.get("call_id") or payload.get("id")
    return item_id if isinstance(item_id, str) and item_id else (timestamp, file.name, line)


def _codex_first_message(message, keys, want_label, label_first_line):
    t3 = message.startswith("[T3 Code:")
    child = t3 and (not keys or any(key in message for key in keys))
    return child, t3 and not child, _parent_thread(message), _session_label(message, want_label, label_first_line)


def _codex_tool(payload, keys):
    name = payload.get("name")
    if not isinstance(name, str):
        name = ""
    arguments = payload.get("arguments", payload.get("input", ""))
    raw_arguments = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
    is_delegation = name.endswith("delegate_task")
    if isinstance(arguments, str) and (is_delegation or "arguments" in payload):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            arguments = None
    decoded = json.dumps(arguments, ensure_ascii=False) if arguments is not None else ""
    hit = any(key in raw_arguments or key in decoded for key in keys)
    delegation = None
    if is_delegation:
        target = arguments.get("target") if isinstance(arguments, dict) else None
        if not isinstance(target, dict):
            target = {}
        fields = (target.get("environmentId"), target.get("providerInstanceId"), target.get("model"))
        delegation = tuple(value if isinstance(value, str) and value else default
                           for value, default in zip(fields, ("local", "", "")))
    return re.sub(r"^mcp__.+?__", "", name), hit, delegation


def _codex_check_total(filename, source, calls, baseline, last, notes):
    if baseline is None or last is None:
        return False
    summed = tuple(sum(call[2][index] for call in calls.values()) for index in range(len(_CODEX_TOKEN_FIELDS)))
    delta = _codex_difference(summed, _codex_difference(last, baseline))
    if any(delta):
        fields = ", ".join(f"{field}={amount:+d}" for field, amount in zip(_CODEX_TOKEN_FIELDS, delta))
        notes.append(f"{filename}：逐次增量减 {source} 累计增量为 {fields}。")
    return any(delta)


def _codex_split_calls(calls):
    for stamp, model, increment, last_usage in calls:
        if last_usage is None or last_usage == increment:
            yield stamp, model, increment, False
            continue
        remainder = _codex_difference(increment, last_usage)
        # 余量仍须满足缓存包含于输入、推理包含于输出。
        if _codex_tokens(dict(zip(_CODEX_TOKEN_FIELDS, remainder))) is not None:
            yield stamp, model, last_usage, False
            yield stamp, model, remainder, True
        else:
            yield stamp, model, increment, True


def _codex_read_file(file, keys, since, until, want_label, label_first_line, force_token_count, unassigned):
    notes = []
    session_id = None
    active_model = None
    turn_models = {}
    first = event_first = None
    hits, event_hits = set(), set()
    tools = {}
    records, counts = {}, {}
    record_base = record_end = count_base = count_end = None
    bad_usage = bad_lines = 0
    with file.open("rb") as stream:
        for line_number, (_, row) in enumerate(_session_rows(stream), 1):
            if row is None or not isinstance(row.get("payload"), dict):
                bad_lines += 1
                continue
            kind, payload = row.get("type"), row["payload"]
            subtype = payload.get("type")
            stamp = row.get("timestamp")
            if not isinstance(stamp, str):
                stamp = None
            turn_id = payload.get("turn_id")
            if not isinstance(turn_id, str):
                turn_id = None
            if kind == "session_meta":
                session_id = payload.get("id") or payload.get("session_id")
            elif kind == "turn_context" and isinstance(payload.get("model"), str) and payload["model"]:
                active_model = payload["model"]
                if turn_id:
                    turn_models[turn_id] = active_model
            elif kind == "response_item":
                item_id = _codex_identity(payload, stamp, line_number, file)
                if subtype == "message" and payload.get("role") == "user":
                    message = _codex_text(payload.get("content"))
                    if _CODEX_SCAFFOLD.match(message) and message.rstrip().endswith("</environment_context>"):
                        continue
                    if first is None:
                        first = _codex_first_message(message, keys, want_label, label_first_line)
                    if any(key in message for key in keys):
                        hits.add(("message", item_id))
                elif subtype in ("function_call_output", "custom_tool_call_output"):
                    if any(key in _codex_text(payload.get("output")) for key in keys):
                        hits.add(("output", item_id))
                elif subtype in ("function_call", "custom_tool_call"):
                    tools.setdefault(item_id, _codex_tool(payload, keys) + (stamp,))
            elif kind == "event_msg" and subtype == "user_message":
                message = _codex_text(payload.get("message"))
                if _CODEX_SCAFFOLD.match(message) and message.rstrip().endswith("</environment_context>"):
                    continue
                if event_first is None:
                    event_first = _codex_first_message(message, keys, want_label, label_first_line)
                if any(key in message for key in keys):
                    event_hits.add(("event_message", _codex_identity(payload, stamp, line_number, file)))
            elif kind == "token_usage_record" or (kind == "event_msg" and subtype == "token_count"):
                model = payload.get("model")
                if not isinstance(model, str) or not model:
                    model = turn_models.get(turn_id) or active_model
                if kind == "token_usage_record":
                    increment = _codex_tokens(payload.get("usage"))
                    if increment is None:
                        bad_usage += 1
                        continue
                    total = _codex_tokens(payload.get("thread_token_usage"))
                    if total is not None:
                        if record_base is None:
                            record_base = _codex_difference(total, increment)
                        record_end = total
                    response = payload.get("response_id")
                    if not isinstance(response, str) or not response:
                        response = (stamp, model, increment)
                    records.setdefault(response, (stamp, model, increment, None))
                else:
                    info = payload.get("info")
                    if info is None:
                        continue  # token_count 也会只更新额度窗口，没有模型用量。
                    if not isinstance(info, dict):
                        bad_usage += 1
                        continue
                    total = _codex_tokens(info.get("total_token_usage"))
                    if total is None:
                        bad_usage += 1
                        continue
                    last_usage = _codex_tokens(info.get("last_token_usage"))
                    if count_base is None:
                        count_base = _codex_difference(total, last_usage) if last_usage is not None else total
                        count_end = count_base
                        if last_usage is None:
                            notes.append(f"{file.name}：首条 token_count 缺少 last_token_usage，以首条累计为基线。")
                    increment = _codex_difference(total, count_end)
                    count_end = total
                    if not any(increment):
                        continue
                    if _codex_tokens(dict(zip(_CODEX_TOKEN_FIELDS, increment))) is None:
                        bad_usage += 1
                        continue
                    counts.setdefault((stamp, total), (stamp, model, increment, last_usage))

    if not isinstance(session_id, str) or not session_id:
        unassigned.append(f"{file.name}：缺少有效会话标识，已跳过。")
        return None
    if first is None:
        first = event_first
        hits.update(event_hits)
    use_records = bool(records) and not force_token_count
    calls = records if use_records else counts
    mismatch = False
    if records:
        mismatch = _codex_check_total(file.name, "thread_token_usage", records, record_base, record_end, notes)
        mismatch |= _codex_check_total(file.name, "token_count", records, count_base, count_end, notes)
    if bad_usage:
        notes.append(f"{file.name}：跳过 {bad_usage} 条无效用量。")
    selected = {}
    unknown_model = invalid_time = 0
    for call_id, (stamp, model, tokens, last_usage) in calls.items():
        when = parse_time(stamp)
        if when is None:
            invalid_time += 1
            continue
        if not _in_window(when, since, until):
            continue
        unknown_model += not model
        selected[(use_records, call_id)] = when.astimezone(datetime.timezone.utc), model or "unknown", tokens, last_usage
    if unknown_model or invalid_time:
        notes.append(f"{file.name}：{unknown_model} 次调用缺少模型，{invalid_time} 次调用时间无效而跳过。")
    caveats = {"total_mismatch": int(mismatch), "skipped_usage": bad_usage, "bad_lines": bad_lines}
    has_usage = bool(records) or count_base is not None
    return session_id, first, hits, tools, selected, use_records if calls else None, has_usage, caveats, notes


def _codex_models(calls):
    models = {}
    for _, name, (gross, cached, output, reasoning), _ in calls:
        model = models.setdefault(name, {"counts": collections.Counter(), "bands": {}, "max_call_input": 0})
        values = dict(zip(_CODEX_BAND_FIELDS, (1, gross - cached, cached, 0, 0, output)))
        model["counts"].update(values)
        model["counts"]["reasoning"] += reasoning
        model["max_call_input"] = max(model["max_call_input"], gross)
        band = bisect.bisect_left(_CODEX_BANDS, gross, hi=len(_CODEX_BANDS) - 1)
        model["bands"].setdefault(band, collections.Counter()).update(values)
    return {
        name: {
            **model["counts"],
            "max_call_input": model["max_call_input"],
            "bands": [{"le": _CODEX_BANDS[index], **band} for index, band in sorted(model["bands"].items())],
        }
        for name, model in sorted(models.items())
    }


def _codex_collect(sessions_dir, keys, since, until, want_label, force_token_count, label_first_line=False,
                   invalid_sessions=None):
    source = {"dir": str(sessions_dir), "found": sessions_dir.is_dir(), "files": 0, "matched": 0}
    result = {"sessions": [], "source": source, "delegations": [], "notes": []}
    if not source["found"]:
        return result
    keys = tuple(key for key in (keys or ()) if key)
    since = parse_time(since) if isinstance(since, str) else since
    until = parse_time(until) if isinstance(until, str) else until
    grouped = {}
    needles = _needles(keys)
    files, active_ids = [], set()
    unassigned = result["notes"]
    for file in sorted(sessions_dir.rglob("rollout-*.jsonl")):
        source["files"] += 1
        try:
            active = not _older_than(file, since)
        except OSError as error:
            unassigned.append(f"读不了会话文件 {file.name}：{type(error).__name__}")
            continue
        found = _CODEX_ROLLOUT_ID.fullmatch(file.name)
        sid = found[1] if found else None
        files.append((file, active, sid))
        if active and sid:
            active_ids.add(sid)

    candidates = []
    for file, active, sid in files:
        if active or sid in active_ids:
            hit = _read_session(file, unassigned, _mentions_any, needles) if keys else True
            if hit is not None:
                candidates.append((file, sid, hit))

    def read(file):
        return _read_session(file, unassigned, _codex_read_file, keys, since, until,
                             want_label, label_first_line, force_token_count, unassigned)

    loaded = {file: read(file) for file, _, hit in candidates if hit}
    # 同一个会话续写出的文件可能不含标记：文件名里带着命中会话号的也读，免得漏掉它的调用。
    matched_ids = {parsed[0] for parsed in loaded.values() if parsed}
    loaded.update({file: read(file) for file, sid, hit in candidates if not hit
                   and (sid in matched_ids if sid else any(s in file.name for s in matched_ids))})
    # 按文件名（时间戳开头）的顺序合并，首条用户消息取最早那个文件里的。
    for file in sorted(loaded):
        parsed = loaded[file]
        if parsed is None:
            continue
        session_id, first, hits, tools, calls, records, has_usage, caveats, notes = parsed
        session = grouped.setdefault(session_id, {"first": None, "hits": set(), "tools": {}, "calls": {},
                                                  "files": 0, "sources": set(), "has_usage": False,
                                                  "caveats": collections.Counter(), "notes": []})
        if session["first"] is None:
            session["first"] = first
        session["hits"].update(hits)
        session["tools"].update(tools)
        session["calls"].update(calls)
        session["files"] += 1
        if records is not None:
            session["sources"].add(records)
        session["has_usage"] |= has_usage
        session["caveats"].update(caveats)
        session["notes"].extend(notes)

    delegations = collections.Counter()
    for session_id, session in grouped.items():
        hits = len(session["hits"])
        if keys and not hits:
            continue
        child, foreign, parent, label = session["first"] or (False, False, None, "")
        tools = session["tools"].values()
        marked_delegation = any(marked and target is not None for _, marked, target, _ in tools)
        if child:
            role = "child"
        elif not keys:
            role = "other"
        elif marked_delegation or (not foreign and sum(marked for _, marked, _, _ in tools) >= LEAD_MIN_CALLS):
            role = "lead"
        else:
            role = "mention"
        calls = list(_codex_split_calls(session["calls"].values()))
        if not calls:
            if invalid_sessions is not None and session["caveats"]["skipped_usage"] and not session["has_usage"]:
                invalid_sessions.add(("codex", session_id))
            continue
        if role == "lead":
            delegations.update((*target, session_id) for _, marked, target, stamp in tools
                               if marked and target and _in_window(parse_time(stamp), since, until))
        times = [when for when, _, _, _ in calls]
        caveats = session["caveats"]
        caveats["multi_file"] = session["files"] if session["files"] > 1 else 0
        caveats["mixed_sources"] = int(len(session["sources"]) > 1)
        caveats["gap_calls"] = sum(gap for _, _, _, gap in calls)
        result["notes"].extend(session["notes"])
        result["sessions"].append({
            "provider": "codex", "id": session_id, "role": role, "parent": parent, "label": label,
            "started": _iso(min(times)),
            "ended": _iso(max(times)),
            "hits": hits,
            "tools": dict(sorted(collections.Counter(
                name for name, _, _, stamp in tools if _in_window(parse_time(stamp), since, until)
            ).items())) if role == "lead" else {},
            "models": _codex_models(calls),
            "caveats": {key: count for key, count in caveats.items() if count},
        })
    result["sessions"].sort(key=lambda session: (session["started"], session["id"]))
    source["matched"] = len(result["sessions"])
    result["delegations"] = [
        {"env": env, "provider": provider, "model": model, "lead": lead, "count": count}
        for (env, provider, model, lead), count in sorted(delegations.items())
    ]
    return result


def collect_codex(sessions_dir, keys, since=None, until=None, want_label=True, label_first_line=False):
    """Collect Codex sessions, selecting calls whose UTC timestamps lie in [since, until)."""
    invalid_sessions = set()
    result = _codex_collect(sessions_dir, keys, since, until, want_label, force_token_count=False,
                            label_first_line=label_first_line, invalid_sessions=invalid_sessions)
    _invalid_usage_note(result["notes"], invalid_sessions)
    return result


# ---------- 合成一台机器的记录 ----------

def _local_env_id(t3_home):
    home = Path(t3_home).expanduser() if t3_home else Path.home() / ".t3"
    try:
        return (home / "userdata" / "environment-id").read_text(encoding="utf-8-sig", errors="replace").strip()
    except OSError:
        return ""


def collect(keys, since=None, until=None, claude_dir=None, codex_dir=None, machine=None, env_id="", want_label=True,
            t3_home=None, label_first_line=False):
    """采集本机用量，返回 schema 2 的顶层对象。keys 为 None 或空时不按标记筛（等于 --all）。"""
    keys = [k for k in (keys or []) if k]
    start, end = parse_window(since, until)
    claude_dir = Path(claude_dir).expanduser() if claude_dir else default_claude_dir()
    codex_dir = Path(codex_dir).expanduser() if codex_dir else default_codex_dir()

    invalid_sessions = set()
    sessions, claude_source, delegations, notes = _collect_claude(
        claude_dir, keys, start, end, want_label, label_first_line, invalid_sessions)
    codex = _codex_collect(codex_dir, keys, start, end, want_label, force_token_count=False,
                           label_first_line=label_first_line, invalid_sessions=invalid_sessions)
    for item in codex["delegations"]:
        delegations[(item["env"], item["provider"], item["model"], item["lead"])] += item["count"]
    sessions += codex["sessions"]
    notes += codex["notes"]
    invalid_sessions.difference_update((s["provider"], s["id"]) for s in sessions)
    _invalid_usage_note(notes, invalid_sessions)
    return {
        "schema": SCHEMA,
        "task": keys[0] if keys else "",
        "keys": keys,
        "machine": machine or socket.gethostname(),
        "env_id": env_id or _local_env_id(t3_home),
        "collected_at": _iso(datetime.datetime.now(datetime.timezone.utc)),
        "since": since or None,
        "until": until or None,
        "sources": {"claude": claude_source, "codex": codex["source"]},
        "sessions": sessions,
        "delegations": [{"env": env, "provider": provider, "model": model, "lead": lead, "count": count}
                        for (env, provider, model, lead), count in sorted(delegations.items())],
        "notes": notes,
    }


def _write_atomic(target, text):
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name("%s.tmp-%d" % (target.name, os.getpid()))
    temp.write_text(text, encoding="utf-8")
    os.replace(str(temp), str(target))


def _summary(record):
    lines = []
    for provider in ("claude", "codex"):
        mine = [s for s in record["sessions"] if s["provider"] == provider]
        roles = collections.Counter(s["role"] for s in mine)
        calls = sum(m["calls"] for s in mine for m in s["models"].values())
        found = "" if record["sources"][provider]["found"] else "（没有记录目录）"
        detail = " · ".join("%s %d" % (r, roles[r]) for r in ("lead", "child", "native", "mention", "other") if roles[r])
        lines.append("%s%s：%d 个会话（%s），%d 次调用" % (provider, found, len(mine), detail or "无", calls))
    lines.append("notes %d 条" % len(record["notes"]))
    return "\n".join(lines)


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(
        description="采集本机会话记录的 token 用量（只读）", formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="负责人会话的全部调用都会算进来；同一个会话先后做过几个任务时，\n用 --since / --until 切出这个任务的起止。")
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--task", help="任务目录名")
    scope.add_argument("--all", action="store_true", help="不按标记筛，要同时给 --since 和 --until")
    parser.add_argument("--also", action="append", default=[], help="另给的标记，可重复")
    parser.add_argument("--since", help="ISO 时间，含起点，不带时区按 UTC")
    parser.add_argument("--until", help="ISO 时间，不含终点，不带时区按 UTC")
    parser.add_argument("--machine", help="缺省取主机名")
    parser.add_argument("--env-id", default="", help="这台机器的 T3 environmentId；缺省从 --t3-home 读")
    parser.add_argument("--t3-home", help="T3 数据目录，缺省 ~/.t3")
    parser.add_argument("--out", help="写到文件；缺省打到标准输出")
    parser.add_argument("--no-label", action="store_true", help="label 一律写空串")
    parser.add_argument("--label-first-line", action="store_true", help="没有任务书路径时允许标签取首行")
    parser.add_argument("--claude-dir", help="缺省 ~/.claude/projects")
    parser.add_argument("--codex-dir", help="缺省 $CODEX_HOME/sessions 或 ~/.codex/sessions")
    args = parser.parse_args()

    if args.all:
        if not (args.since and args.until):
            parser.error("--all 要同时给 --since 和 --until")
        if args.also:
            parser.error("--also 只能和 --task 一起用")
        keys = []
    else:
        task = args.task.strip().strip("/\\")
        if not task:
            parser.error("--task 不能是空的")
        keys = [task] + args.also
    try:
        record = collect(keys, since=args.since, until=args.until, claude_dir=args.claude_dir,
                         codex_dir=args.codex_dir, machine=args.machine, env_id=args.env_id,
                         want_label=not args.no_label, t3_home=args.t3_home, label_first_line=args.label_first_line)
    except ValueError as error:
        parser.error(str(error))

    if not record["env_id"]:
        print("没读到本机的 T3 environmentId，合并时对不上派发记录，用 --env-id 给。", file=sys.stderr)
    if args.out:
        target = Path(args.out).expanduser()
        _write_atomic(target, json.dumps(record, ensure_ascii=False, indent=1) + "\n")
        print("已写入 %s" % target, file=sys.stderr)
    else:
        print(json.dumps(record, ensure_ascii=True))
    print(_summary(record), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
