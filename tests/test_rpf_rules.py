"""六条修复规则的行为验证（不依赖私有实现细节，只走公开 API）。"""

import mobile.rateprompt as mod

T0 = 1_000_000_000
DAY = 24 * 60 * 60


def _usable_state(**overrides):
    state = mod.fresh_state()
    state["usage_count"] = mod.USAGE_THRESHOLD  # 默认具备触发资格
    state.update(overrides)
    return state


# 1. 频控按持久计数：落盘后重新加载（模拟进程重启），计数继续累加
def test_persist_counter_survives_process_restart(tmp_path):
    path = str(tmp_path / "state.json")
    assert mod.rpf_persist_counter(path=path, kind="usage") == 1
    assert mod.rpf_persist_counter(path=path, kind="usage") == 2

    reloaded = mod.load_rateprompt(path=path)
    assert reloaded["usage_count"] == 2  # 内存清零的老实现这里会是 0/1

    mod.rpf_persist_counter(path=path, kind="usage")
    assert mod.load_rateprompt(path=path)["usage_count"] == 3


# 2. 窗口按冷却时长：「稍后」是相对 3 天的时长，不按自然日零点重置
def test_later_window_uses_duration_not_midnight():
    evening = T0  # 当天 23:00 左右点的稍后
    state = mod.rpf_later_window(_usable_state(), now=evening)
    assert state["later_until"] == evening + 3 * DAY

    next_morning = evening + 2 * 60 * 60  # 次日凌晨 01:00
    gate = mod.rpf_trigger_gate(state, now=next_morning)
    assert gate["should_prompt"] is False
    assert "later_cooldown" in gate["reasons"]

    # 满 3 个完整自然日之后才放行
    gate_after = mod.rpf_trigger_gate(state, now=evening + 3 * DAY + 1)
    assert "later_cooldown" not in gate_after["reasons"]


# 3. 返回按关闭状态：商店返回后弹窗不挂在界面上，不会二次跳转
def test_return_from_store_keeps_dialog_closed():
    state = _usable_state(dialog_open=True)
    # 用户点「去评分」：跳转时弹窗即关闭
    state["dialog_open"] = False
    state["store_redirected"] = True

    returned = mod.rpf_return_state(state, now=T0 + 60)
    assert returned["dialog_open"] is False
    assert returned["store_redirected"] is False
    view = mod.render_rateprompt(returned)
    assert view["dialog_visible"] is False
    assert view["primary_action"] is None


# 4. 离线按隐藏入口：离线不弹窗、入口隐藏，不存在点了没反应的按钮
def test_offline_hides_entry_instead_of_dead_dialog():
    guard = mod.rpf_offline_guard(_usable_state(), online=False)
    assert guard["entry_visible"] is False
    assert guard["can_prompt"] is False

    decision = mod.build_rateprompt(
        state=_usable_state(online=False), now=T0, online=False
    )
    assert decision["shown"] is False
    assert "offline_entry_hidden" in decision["gate"]["reasons"]
    assert decision["view"]["entry_visible"] is False
    assert decision["view"]["buttons"] == []

    # 恢复在线后入口恢复
    assert mod.rpf_offline_guard(_usable_state(), online=True)["entry_visible"] is True


# 5. 触发按真实使用：冷启动次数再多也不触发，真实使用达标才触发
def test_trigger_uses_real_usage_not_launches():
    cold_starts_only = mod.fresh_state()
    cold_starts_only["launch_count"] = 100
    gate = mod.rpf_trigger_gate(cold_starts_only, now=T0)
    assert gate["should_prompt"] is False
    assert "usage_below_threshold" in gate["reasons"]

    ready = _usable_state()
    assert mod.rpf_trigger_gate(ready, now=T0)["should_prompt"] is True


# 6. 拒绝按长期静默：拒绝后长期不再自动弹
def test_decline_means_long_term_silence():
    events = [
        {"type": "usage", "at": T0, "amount": mod.USAGE_THRESHOLD},
        {"type": "prompt_shown", "at": T0},
        {"type": "decline", "at": T0 + 1},
    ]
    replayed = mod.replay_rateprompt(events=events, now=T0 + 100 * DAY)
    assert replayed["gate"]["should_prompt"] is False
    assert "declined_silence" in replayed["gate"]["reasons"]

    cooldown = mod.rpf_cooldown(replayed["state"], now=T0 + 100 * DAY)
    assert cooldown["blocked"] is True


# 冷启动当天四次的原始事故场景不应再发生
def test_no_four_prompts_in_one_day():
    path_events = [
        {"type": "usage", "at": T0 + h, "amount": 1}
        for h in range(4)  # 一天内四次使用/启动
    ]
    replayed = mod.replay_rateprompt(events=path_events, now=T0 + DAY)
    # 使用次数未达阈值，一次都不该弹
    assert replayed["gate"]["should_prompt"] is False
    assert replayed["state"]["prompt_count"] == 0


def test_determinism_and_metrics():
    state = _usable_state()
    result = mod.determinism_rateprompt(state=state, now=T0)
    assert result["deterministic"] is True

    metrics = mod.metrics_rateprompt(state)
    assert metrics["usage_count"] == mod.USAGE_THRESHOLD
    assert mod.validate_rateprompt(state)["valid"] is True
    assert mod.fallback_rateprompt(state)["shown"] is False
    assert mod.audit_rateprompt(mod.fresh_state()) == []
