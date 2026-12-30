"""国服共同观测时刻保护报价。历史回放研究版，不承诺未来活动不低估。"""

from bisect import bisect_right
from math import isfinite

from .competition import previous_clocks
from .curves import HOUR, TIERS, Curve, channels, field, one_tier, visible


def measurement_view(series, j):
    # 前千即使晚到也不改变后两档的共同时间。输入先由 visible 核实已全部发布。
    active = channels(j)
    limit = min(series[i].time[-1] for i in active)
    matched = [None] * len(TIERS)
    for k in active:
        s = series[k]
        n = bisect_right(s.time, limit)
        if n < 2 or s.time[n - 1] < limit - 3 * HOUR or s.value[n - 1] <= 0:
            return None, None
        # 只在本次起报的曲线上按采样时刻求速度。延迟到达的记录不能用于补签以前的报价。
        stamp = s.time[:n]
        matched[k] = Curve(stamp, s.value[:n], stamp)
    return limit, tuple(matched)


def matched_tier(race, history, task, series, j):
    at, aligned = measurement_view(series, j)
    if aligned is None:
        # 各档单独信息足够，但开赛初期未必有共同的两笔实测，保留原来的宽估计。
        return one_tier(series, j, task, history, field(history, series, task))

    current = dict(task, issued_at=at)
    cap = one_tier(aligned, j, current, history, field(history, aligned, current))
    estimate, value, t = race.amount(aligned, j, at)
    left = race.end - t
    for past, level, when in previous_clocks(race, aligned, j, t):
        moving = value + (value - level) * left / (t - when)
        estimate = min(estimate, max(past, moving, value))

    used = [aligned[k] for k in channels(j)]
    clocks = [s.time[-1] for s in used]
    skew = (max(clocks) - min(clocks)) / HOUR
    length = min(s.time[-1] - s.time[0] for s in used)
    blocks = int(length // (3 * HOUR))
    age = (t - race.start) / HOUR
    padding = skew * (1 / max(6.0, age) + 1 / (left / HOUR + 12.0)) + 0.5 / (race.count + blocks)
    upper = min(cap, estimate + (estimate - value) * padding)
    result = max(series[j].value[-1], upper)
    if not isfinite(result):
        raise ValueError("保护分无效")
    return result


def authorized(model, panel):
    by, series = visible(panel)
    task = by[2000]
    keys = task["history_event_ids"]
    if (
        not keys
        or len(set(keys)) != len(keys)
        or panel["event_id"] in model.events
        or any(key not in model.events for key in keys)
    ):
        raise ValueError("当前活动重叠或引用未授权的历史")
    history = [model.events[key] for key in keys]
    if any(p.end >= task["start_at"] or p.available > task["start_at"] for p in history):
        raise ValueError("历史活动或结算在当前时点不可用")
    if any(p.end >= q.start for p, q in zip(history, history[1:])):
        raise ValueError("历史活动交叠或逆序")
    return history, by, series
