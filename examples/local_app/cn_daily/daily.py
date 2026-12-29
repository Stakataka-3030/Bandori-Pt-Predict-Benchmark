"""CN Daily 在最后一天合并同站、同场的连续三份原始估计。"""

from math import ceil, isfinite
from statistics import median

from .curves import DAY, HOUR, TIERS, restore_order
from .history import WARMUP
from .inputs import Unavailable, event_from_panel, panel_at
from .protection import Forecaster
from .stages import predict


def history_gap(events, start, end):
    spans = [(p.start, p.end) for p in events.values()] + [(start, end)]
    shortest = min(b - a for a, b in spans)
    return any(c - b >= shortest for (_, b), (c, _) in zip(spans, spans[1:]))


def adjust(prices, observed, gap):
    """每档各自取三报价中位数。历史疑似缺场时不向上修正。"""
    values = list(prices[-1])
    for j in (1, 2):
        center = median(p[j] for p in prices)
        room = max(0.0, values[j] - observed[j]) * 0.1
        lower = min(10000.0, room)
        upper = 0.0 if gap else min(5000.0, room)
        values[j] += max(-lower, min(upper, center - values[j]))
    return values


def forecast(history, event, issued):
    """从相同的观测流按真实发布时间分别截断。不重复使用已修正的估计。"""
    if len(history.events) < WARMUP:
        raise ValueError(f"CN Daily 至少需要 {WARMUP} 场同站历史")
    history.check_target(event)
    memory, choices = history.parameters()
    start, end = event["start_at"], event["end_at"]
    gap = history_gap(history.events, start, end)

    def one(at):
        panel = panel_at(event, at, history.events)
        return predict(Forecaster(history.events), panel, memory, choices)

    now = one(issued)
    baseline = now["baseline"]["ordered"]
    observed = now["observed"]
    raw = list(baseline)
    earlier = []
    status = "outside_window"
    message = "当前使用单次估计。连续三报修正只适用于距结算 18 至 30 小时。"
    if 18 * HOUR <= end - issued <= 30 * HOUR:
        try:
            for at in (issued - 2 * DAY, issued - DAY):
                if at <= start:
                    raise Unavailable("前两报未全部落在赛程内")
                earlier.append(one(at)["baseline"]["ordered"])
        except Unavailable as exc:
            status = "missing_history"
            message = f"沿用单次估计。前两报不完整，{exc}。"
        else:
            raw = adjust([*earlier, baseline], observed, gap)
            status = "three_reports"
            message = "已按连续三天的同一时刻修正前千和前 1500。"
            if gap:
                message += "历史可能缺场，本次不做上调。"

    ordered = restore_order(raw)
    if (
        not all(isfinite(v) and v >= x for v, x in zip(ordered, observed))
        or ordered[3] != baseline[3]
        or any(not -10000.000001 <= ordered[j] - baseline[j] <= 5000.000001 for j in (1, 2))
    ):
        raise ValueError("CN Daily 报价超出校正范围")
    return dict(
        event_id=event["event_id"],
        issued_at=issued,
        source=history.source,
        tiers=list(TIERS),
        observed=observed,
        sampled_at=now["sampled_at"],
        baseline=baseline,
        raw=raw,
        ordered=ordered,
        display=list(map(ceil, ordered)),
        history_count=len(history.events),
        profile_count=len(history.profiles),
        status=status,
        message=message,
        history_gap=gap,
    )


def snapshot(panel, history):
    event, issue = event_from_panel(panel)
    data = forecast(history, event, issue)
    end = event["end_at"]
    current = dict(zip(TIERS, data["observed"]))
    values = dict(zip(TIERS, data["display"]))
    return {
        "event_id": event["event_id"],
        "issued_at": issue,
        "end_at": end,
        "horizon_hours": (end - issue) / HOUR,
        "current": current,
        "control": values,
        "control_paths": {str(t): [[issue, current[t]], [end, values[t]]] for t in TIERS},
        "members": [],
        "member_p10": {},
        "member_median": {},
        "member_p90": {},
        "forecast_mode": "cn_daily_point",
        "cn_daily": data,
        "path_interpretation": "straight display connector, not a fitted trajectory",
        "uncertainty": "point_forecast_only",
    }
