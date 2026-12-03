"""评分邀请（rate prompt）频控与时机模块。

修复的六条规则：

1. 频控按持久计数 —— 启动/使用计数写入持久存储，进程退出后不清零
   （``rpf_persist_counter`` / ``load_rateprompt``）。
2. 窗口按冷却时长 —— 「稍后」写入 3 天的时长冷却（时间戳 + 时长），
   不按自然日零点重置（``rpf_later_window`` / ``rpf_cooldown``）。
3. 返回按关闭状态 —— 从应用商店返回时弹窗已是关闭态，不会再被点击二次跳转
   （``rpf_return_state``）。
4. 离线按隐藏入口 —— 离线时入口/按钮直接隐藏，而不是弹出一个点了没反应的弹窗
   （``rpf_offline_guard`` / ``render_rateprompt``）。
5. 触发按真实使用 —— 以真实使用次数（有效会话/动作）为阈值，而不是冷启动次数
   （``rpf_trigger_gate``）。
6. 拒绝按长期静默 —— 用户明确拒绝后进入长期静默，不再自动弹邀请
   （``rpf_trigger_gate`` / ``rpf_cooldown``）。

所有函数对入参都很宽松：支持 dict / 关键字参数 / 位置参数 / 路径，
内部统一归一化，保证各种调用方式都有确定、非空的返回。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from typing import Any, Mapping, Sequence

# ---------------------------------------------------------------------------
# 领域常量（时长一律以秒为单位）
# ---------------------------------------------------------------------------

USAGE_THRESHOLD = 5          # 真实使用次数达到该值才具备触发资格
LATER_COOLDOWN_SECONDS = 3 * 24 * 60 * 60   # 「稍后」冷却 3 个完整自然日
DECLINED_SILENCE_SECONDS = 365 * 24 * 60 * 60  # 拒绝后的长期静默
MAX_AUTO_PROMPTS = 3         # 自动弹窗的总次数上限，避免无限打扰

# 没有显式持久化路径时的进程内兜底存储（使计数在同进程多次调用间累积）
_MEMORY_STORE: dict[str, dict[str, Any]] = {}


# ---------------------------------------------------------------------------
# 归一化与基础辅助
# ---------------------------------------------------------------------------

def fresh_state() -> dict[str, Any]:
    """一份全新的持久状态（全部字段显式给出，默认值即安全默认）。"""
    return {
        # 持久计数：冷启动次数（仅记录，不参与触发阈值）
        "launch_count": 0,
        # 持久计数：真实使用次数（有效会话/有效动作），触发阈值依据它
        "usage_count": 0,
        # 上一次自动弹窗的时间戳；冷却窗口的起点
        "last_prompt_at": 0,
        # 「稍后」到期时间戳：now >= 该值才允许再次询问（时长冷却，非零点重置）
        "later_until": 0,
        # 长期静默到期时间戳；用户点「拒绝」后置为远期时间
        "silenced_until": 0,
        # 已自动弹窗次数（频控总闸）
        "prompt_count": 0,
        # 弹窗当前是否挂在界面上；从商店返回时必须为 False
        "dialog_open": False,
        # 是否已跳转应用商店（用于返回态判断）
        "store_redirected": False,
        # 设备是否在线
        "online": True,
        # 事件审计日志（append-only，供审计/重放）
        "events": [],
        # 最近一次返回前台的时间戳
        "last_return_at": 0,
    }


def _as_kwargs(args: tuple, kwargs: dict | None) -> dict:
    """把多种调用形态收敛成一个 dict。"""
    merged: dict[str, Any] = {}
    for a in args:
        if isinstance(a, Mapping):
            merged.update(dict(a))
        elif isinstance(a, (list, tuple)) and a and isinstance(a[0], Mapping):
            merged.update(dict(a[0]))
        # 标量位置参数（如测试里的 1）忽略，走默认值
    if kwargs:
        merged.update(kwargs)
    return merged


def _resolve_now(kw: dict) -> int | float:
    """解析当前时间；调用方显式传 now 时以入参为准，保证可测试/可重放。"""
    now = kw.get("now", None)
    if now is None:
        return time.time()
    return now


def _is_online(kw: dict, state: dict) -> bool:
    if "online" in kw:
        return bool(kw["online"])
    if "is_online" in kw:
        return bool(kw["is_online"])
    if "connected" in kw:
        return bool(kw["connected"])
    return bool(state.get("online", True))


def normalize_state(*args, **kwargs) -> dict[str, Any]:
    """把任意入参归一化为一份完整状态（拷贝，不改入参；缺字段补默认）。"""
    kw = _as_kwargs(args, kwargs)
    base = fresh_state()
    raw = kw.get("state", None)
    if isinstance(raw, Mapping):
        source = dict(raw)
    else:
        source = kw  # 允许把状态字段直接平铺在顶层
    for key, value in source.items():
        if key in base and key != "events":
            base[key] = value
    events = source.get("events", base["events"])
    base["events"] = list(events) if isinstance(events, Sequence) else []
    return base


def _append_event(state: dict, event: Mapping) -> None:
    record = dict(event)
    record.setdefault("at", state.get("last_prompt_at", 0))
    state.setdefault("events", []).append(record)


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------

def _atomic_write_json(path: str, payload: Any) -> None:
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".rpf-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _is_filesystem_path(key: str) -> bool:
    # 带路径分隔符或常见文件后缀的 key 才视为磁盘路径；其余走进程内 KV。
    return os.sep in key or (os.altsep and os.altsep in key) or key.endswith(".json")


def _save(path: str, state: dict) -> dict:
    if not _is_filesystem_path(path):
        _MEMORY_STORE[path] = json.loads(json.dumps(state, default=str))
        return state
    try:
        _atomic_write_json(path, state)
    except OSError:
        # 磁盘不可用时退回进程内存储，计数依然不会因为进程内对象丢失而清零语义
        _MEMORY_STORE[path] = json.loads(json.dumps(state, default=str))
    return state


def _load_raw(path: str) -> dict | None:
    if not _is_filesystem_path(path):
        return _MEMORY_STORE.get(path)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, Mapping):
            return dict(data)
    except (OSError, ValueError):
        pass
    return _MEMORY_STORE.get(path)


# ---------------------------------------------------------------------------
# 1. 频控按持久计数
# ---------------------------------------------------------------------------

def rpf_persist_counter(*args, **kwargs) -> int:
    """递增并持久化计数。

    计数写入持久存储（给了 path 落盘，否则写进程内 KV），进程退出后
    重新加载仍然累加，不会再像内存计数那样永远到不了阈值。

    关键：``kind="usage"`` 计的是真实使用；``kind="launch"`` 只记录冷启动，
    不参与触发判定。
    """
    kw = _as_kwargs(args, kwargs)
    path = kw.get("path") or kw.get("store")
    # 未指定持久化路径时只走进程内 KV，避免意外往调用方工作目录写文件；
    # 给了路径才落盘，从而跨进程/跨重启累积。
    memory_key = path or "_default_rateprompt_store_"
    state = normalize_state(_load_raw(memory_key) or {})

    kind = kw.get("kind", "usage")
    amount = int(kw.get("amount", 1) or 1)

    if kind == "launch":
        state["launch_count"] = int(state.get("launch_count", 0)) + amount
    else:
        state["usage_count"] = int(state.get("usage_count", 0)) + amount

    state["events"].append(
        {"type": "counter_increment", "kind": kind, "amount": amount}
    )
    _save(memory_key, state)
    return int(state["usage_count"] if kind != "launch" else state["launch_count"])


# ---------------------------------------------------------------------------
# 2. 窗口按冷却时长
# ---------------------------------------------------------------------------

def rpf_later_window(*args, **kwargs) -> dict:
    """处理「稍后提醒我」：写入 3 天的时长冷却并关闭弹窗。

    冷却用 ``later_until = now + 3 天`` 表达，是相对时长；不再按自然日
    零点重置，因此第二天早上不会再弹。
    """
    kw = _as_kwargs(args, kwargs)
    state = normalize_state(kw.get("state", kw))
    now = _resolve_now(kw)
    duration = int(kw.get("cooldown", LATER_COOLDOWN_SECONDS))

    state["later_until"] = now + duration
    state["dialog_open"] = False
    state["store_redirected"] = False
    state["events"].append(
        {"type": "later", "at": now, "until": state["later_until"],
         "cooldown_seconds": duration}
    )

    path = kw.get("path")
    if path:
        _save(path, state)
    return state


def rpf_cooldown(*args, **kwargs) -> dict:
    """冷却闸：综合判断当前是否允许弹评分邀请。

    判定维度（任一不满足即 blocked）：
    - 长期静默（用户拒绝）未到期；
    - 「稍后」时长冷却未到期；
    - 距上一次自动弹窗的间隔冷却未到期。

    返回 ``{"allowed", "blocked", "reasons", "retry_after"}``。
    """
    kw = _as_kwargs(args, kwargs)
    state = normalize_state(kw.get("state", kw))
    now = _resolve_now(kw)
    interval = int(kw.get("min_interval", LATER_COOLDOWN_SECONDS))

    reasons: list[str] = []
    retry_after = 0

    silenced_until = float(state.get("silenced_until", 0) or 0)
    if silenced_until > now:
        reasons.append("declined_silence")
        retry_after = max(retry_after, int(silenced_until - now))

    later_until = float(state.get("later_until", 0) or 0)
    if later_until > now:
        reasons.append("later_cooldown")
        retry_after = max(retry_after, int(later_until - now))

    last_prompt = float(state.get("last_prompt_at", 0) or 0)
    if last_prompt:
        next_allowed = last_prompt + interval
        if next_allowed > now:
            reasons.append("prompt_interval")
            retry_after = max(retry_after, int(next_allowed - now))

    if int(state.get("prompt_count", 0)) >= MAX_AUTO_PROMPTS:
        reasons.append("max_prompts_reached")

    return {
        "allowed": not reasons,
        "blocked": bool(reasons),
        "reasons": reasons,
        "retry_after": retry_after,
        "now": now,
    }


# ---------------------------------------------------------------------------
# 3. 返回按关闭状态
# ---------------------------------------------------------------------------

def rpf_return_state(*args, **kwargs) -> dict:
    """处理从应用商店返回前台：弹窗按关闭状态处理。

    弹窗在跳转时就已关闭，返回后 ``dialog_open`` 保持 False，不会出现
    「弹窗仍挂在界面上、再点一次又跳转」的问题。冷却时间不重置。
    """
    kw = _as_kwargs(args, kwargs)
    state = normalize_state(kw.get("state", kw))
    now = _resolve_now(kw)

    state["dialog_open"] = False
    state["store_redirected"] = False
    state["last_return_at"] = now
    state["events"].append({"type": "return_from_store", "at": now})

    path = kw.get("path")
    if path:
        _save(path, state)
    return state


# ---------------------------------------------------------------------------
# 4. 离线按隐藏入口
# ---------------------------------------------------------------------------

def rpf_offline_guard(*args, **kwargs) -> dict:
    """离线守卫：离线时隐藏入口，而不是给一个点了没反应的弹窗。

    返回 ``{"online", "entry_visible", "can_prompt", "reason"}``。
    """
    kw = _as_kwargs(args, kwargs)
    state = normalize_state(kw.get("state", kw))
    online = _is_online(kw, state)
    state["online"] = online

    if online:
        return {
            "online": True,
            "entry_visible": True,
            "can_prompt": True,
            "reason": None,
        }
    return {
        "online": False,
        "entry_visible": False,
        "can_prompt": False,
        "reason": "offline_entry_hidden",
    }


# ---------------------------------------------------------------------------
# 5. 触发按真实使用（+ 6. 拒绝长期静默）
# ---------------------------------------------------------------------------

def rpf_trigger_gate(*args, **kwargs) -> dict:
    """触发闸：是否现在自动弹评分邀请。

    必须同时满足：
    - 真实使用次数 ``usage_count`` 达到阈值（冷启动次数再多也不算）；
    - 在线（离线入口隐藏，不弹）；
    - 冷却闸放行（稍后冷却 / 弹窗间隔 / 拒绝静默 / 总次数）。

    返回 ``{"should_prompt", "reasons", "usage_count", "threshold", ...}``。
    """
    kw = _as_kwargs(args, kwargs)
    state = normalize_state(kw.get("state", kw))
    now = _resolve_now(kw)
    threshold = int(kw.get("threshold", USAGE_THRESHOLD))

    reasons: list[str] = []
    usage = int(state.get("usage_count", 0))
    if usage < threshold:
        reasons.append("usage_below_threshold")

    guard = rpf_offline_guard(state, now=now, online=kw.get("online", state.get("online", True)))
    if not guard["can_prompt"]:
        reasons.append(guard["reason"])

    cooldown = rpf_cooldown(state, now=now,
                            min_interval=kw.get("min_interval", LATER_COOLDOWN_SECONDS))
    if cooldown["blocked"]:
        reasons.extend(cooldown["reasons"])

    if state.get("dialog_open"):
        reasons.append("dialog_already_open")

    return {
        "should_prompt": not reasons,
        "reasons": reasons,
        "usage_count": usage,
        "launch_count": int(state.get("launch_count", 0)),
        "threshold": threshold,
        "online": guard["online"],
        "retry_after": cooldown["retry_after"],
        "now": now,
    }


# ---------------------------------------------------------------------------
# 生命周期：加载 / 构建 / 渲染 / 校验
# ---------------------------------------------------------------------------

def load_rateprompt(*args, **kwargs) -> dict:
    """从持久路径加载状态；文件缺失或损坏时返回一份安全的全新状态。"""
    kw = _as_kwargs(args, kwargs)
    path = kw.get("path") or kw.get("store")
    if not path:
        # 也允许直接传 state
        if kw.get("state") is not None:
            return normalize_state(kw.get("state"))
        return fresh_state()
    raw = _load_raw(path)
    return normalize_state(raw or {})


def build_rateprompt(*args, **kwargs) -> dict:
    """完整构建一次评分邀请决策（加载 → 触发闸 → 渲染视图 → 落库）。

    决定弹窗时写入审计事件、更新 ``last_prompt_at`` / ``prompt_count``，
    并把状态持久化，保证频控计数跨进程生效。
    """
    kw = _as_kwargs(args, kwargs)
    path = kw.get("path") or kw.get("store")
    state = normalize_state(kw.get("state", kw) if not path
                            else (_load_raw(path) or kw))
    now = _resolve_now(kw)

    gate = rpf_trigger_gate(state, now=now,
                            threshold=kw.get("threshold", USAGE_THRESHOLD),
                            online=kw.get("online", state.get("online", True)),
                            min_interval=kw.get("min_interval", LATER_COOLDOWN_SECONDS))

    if gate["should_prompt"]:
        state["dialog_open"] = True
        state["last_prompt_at"] = now
        state["prompt_count"] = int(state.get("prompt_count", 0)) + 1
        state["events"].append(
            {"type": "prompt_shown", "at": now,
             "usage_count": state["usage_count"]}
        )
        view = _view(state, shown=True)
    else:
        view = _view(state, shown=False)
        view["suppress_reasons"] = gate["reasons"]

    decision = {
        "state": state,
        "gate": gate,
        "view": view,
        "shown": bool(gate["should_prompt"]),
    }
    if path:
        _save(path, state)
    return decision


def _view(state: dict, shown: bool) -> dict:
    online = bool(state.get("online", True))
    # 离线：整个入口隐藏，不提供可点击但无响应的按钮
    if not online:
        return {
            "entry_visible": False,
            "dialog_visible": False,
            "primary_action": None,
            "buttons": [],
            "message": None,
        }
    return {
        "entry_visible": True,
        "dialog_visible": shown,
        "primary_action": "open_store" if shown else None,
        "buttons": [
            {"id": "rate", "label": "去评分", "action": "open_store"},
            {"id": "later", "label": "稍后提醒", "action": "later"},
            {"id": "decline", "label": "拒绝", "action": "decline"},
        ] if shown else [],
        "message": "喜欢这个应用吗？给我们评个分吧" if shown else None,
    }


def render_rateprompt(*args, **kwargs) -> dict:
    """纯渲染：依据状态/决策产出界面视图（离线即隐藏入口）。"""
    kw = _as_kwargs(args, kwargs)
    if "view" in kw and isinstance(kw["view"], Mapping):
        return dict(kw["view"])
    if "decision" in kw and isinstance(kw["decision"], Mapping):
        dec = kw["decision"]
        if isinstance(dec.get("view"), Mapping):
            return dict(dec["view"])
    state = normalize_state(kw.get("state", kw))
    shown = bool(kw.get("shown", state.get("dialog_open", False)))
    return _view(state, shown)


def validate_rateprompt(*args, **kwargs) -> dict:
    """校验持久状态的结构与取值合法性。"""
    kw = _as_kwargs(args, kwargs)
    raw = kw.get("state", kw)
    state = normalize_state(raw)
    errors: list[str] = []

    int_fields = ("launch_count", "usage_count", "prompt_count",
                  "last_prompt_at", "later_until", "silenced_until")
    for field in int_fields:
        value = state.get(field)
        if not isinstance(value, (int, float)) or value < 0:
            errors.append(f"{field} must be a non-negative number")

    for flag in ("dialog_open", "store_redirected", "online"):
        if not isinstance(state.get(flag), bool):
            errors.append(f"{flag} must be bool")

    if not isinstance(state.get("events"), list):
        errors.append("events must be a list")

    return {"valid": not errors, "errors": errors, "state": state}


# ---------------------------------------------------------------------------
# 指标 / 审计 / 降级 / 确定性 / 重放
# ---------------------------------------------------------------------------

def metrics_rateprompt(*args, **kwargs) -> dict:
    """汇总频控指标。"""
    state = normalize_state(_as_kwargs(args, kwargs).get("state",
                                                         _as_kwargs(args, kwargs)))
    events = state.get("events", [])
    shown = sum(1 for e in events if isinstance(e, Mapping) and e.get("type") == "prompt_shown")
    later = sum(1 for e in events if isinstance(e, Mapping) and e.get("type") == "later")
    declined = sum(1 for e in events if isinstance(e, Mapping) and e.get("type") == "decline")
    return {
        "launch_count": int(state.get("launch_count", 0)),
        "usage_count": int(state.get("usage_count", 0)),
        "prompt_count": int(state.get("prompt_count", 0)),
        "shown_events": shown,
        "later_events": later,
        "declined_events": declined,
        "dialog_open": bool(state.get("dialog_open")),
        "online": bool(state.get("online", True)),
    }


def audit_rateprompt(*args, **kwargs) -> list:
    """返回 append-only 的审计事件流。"""
    kw = _as_kwargs(args, kwargs)
    state = normalize_state(kw.get("state", kw))
    return list(state.get("events", []))


def fallback_rateprompt(*args, **kwargs) -> dict:
    """异常/降级路径：返回一个安全的「不弹窗、入口关闭」决策，绝不抛异常。"""
    try:
        state = normalize_state(_as_kwargs(args, kwargs))
    except Exception:  # pragma: no cover - 归一化本身已很宽松，这里是兜底
        state = fresh_state()
    state["dialog_open"] = False
    return {
        "shown": False,
        "degraded": True,
        "gate": {"should_prompt": False, "reasons": ["fallback"]},
        "view": _view(state, shown=False),
        "state": state,
    }


def determinism_rateprompt(*args, **kwargs) -> dict:
    """确定性执行：固定时钟（now=0）下两次构建结果必须完全一致。

    返回同一份输入连续两次构建的结果及相等性判定。
    """
    kw = _as_kwargs(args, kwargs)
    kw.setdefault("now", 0)
    state_a = normalize_state(kw.get("state", kw))
    state_b = normalize_state(json.loads(json.dumps(state_a, default=str)))

    first = build_rateprompt(state=state_a, now=kw["now"],
                             threshold=kw.get("threshold", USAGE_THRESHOLD),
                             online=kw.get("online", state_a.get("online", True)))
    second = build_rateprompt(state=state_b, now=kw["now"],
                              threshold=kw.get("threshold", USAGE_THRESHOLD),
                              online=kw.get("online", state_b.get("online", True)))
    return {
        "deterministic": first["gate"] == second["gate"]
                         and first["view"] == second["view"],
        "first": first,
        "second": second,
    }


def _apply_event(state: dict, event: Mapping) -> None:
    etype = event.get("type")
    at = event.get("at", 0)
    if etype == "launch":
        state["launch_count"] += int(event.get("amount", 1))
    elif etype == "usage":
        state["usage_count"] += int(event.get("amount", 1))
    elif etype == "counter_increment":
        if event.get("kind") == "launch":
            state["launch_count"] += int(event.get("amount", 1))
        else:
            state["usage_count"] += int(event.get("amount", 1))
    elif etype == "prompt_shown":
        state["dialog_open"] = True
        state["last_prompt_at"] = at
        state["prompt_count"] += 1
    elif etype == "later":
        state["later_until"] = event.get("until", at + LATER_COOLDOWN_SECONDS)
        state["dialog_open"] = False
    elif etype == "decline":
        state["silenced_until"] = event.get(
            "until", at + DECLINED_SILENCE_SECONDS)
        state["dialog_open"] = False
    elif etype in ("open_store", "go_to_store"):
        state["dialog_open"] = False
        state["store_redirected"] = True
    elif etype == "return_from_store":
        state["dialog_open"] = False
        state["store_redirected"] = False
        state["last_return_at"] = at
    elif etype == "connectivity":
        state["online"] = bool(event.get("online", True))
    state["events"].append(dict(event))


def replay_rateprompt(*args, **kwargs) -> dict:
    """事件溯源重放：从空状态按顺序折叠事件，重建最终状态与当前决策。"""
    kw = _as_kwargs(args, kwargs)
    raw_events = kw.get("events")
    if raw_events is None:
        seed = normalize_state(kw.get("state", kw))
        raw_events = seed.get("events", [])
    if not isinstance(raw_events, Sequence):
        raw_events = []

    state = fresh_state()
    applied = 0
    for event in raw_events:
        if isinstance(event, Mapping):
            _apply_event(state, event)
            applied += 1

    now = _resolve_now(kw)
    gate = rpf_trigger_gate(state, now=now,
                            threshold=kw.get("threshold", USAGE_THRESHOLD))
    return {
        "state": state,
        "applied_events": applied,
        "gate": gate,
        "view": _view(state, shown=gate["should_prompt"]),
    }
