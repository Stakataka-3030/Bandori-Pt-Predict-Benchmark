"""检查历史活动的采样时间，仅对已完成先例的临时副本做敏感性比较。"""

from statistics import median

from .curves import HOUR, Curve
from .protection import Forecaster

MINUTE = HOUR // 60


def displacement(past):
    times = past.series[3].time
    if len(times) < 24:
        return 0
    step = median(v - u for u, v in zip(times, times[1:]))
    if not 29 * MINUTE <= step <= 31 * MINUTE:
        return 0

    def centered(delta):
        return (delta + 15 * MINUTE) % (30 * MINUTE) - 15 * MINUTE

    # 采用前 2000 的时刻在半小时周期内取中位数。需要八成以上的点支持同一个偏移。
    phase = [centered(t - past.start - 15 * MINUTE) for t in times]
    origin = phase[len(phase) // 2]
    anchor = centered(origin + median(centered(t - origin) for t in phase))
    if sum(abs(centered(t - anchor)) < MINUTE for t in phase) < 0.8 * len(phase):
        return 0
    # 无法区分漏掉最后一次采样与整整错开一档。相位仍正常时不作修正。
    lag = past.end - times[-1]
    if not 0 < lag <= 46 * MINUTE or abs(anchor) < MINUTE:
        return 0
    periods = round((lag + anchor - 15 * MINUTE) / (30 * MINUTE))
    if abs(lag + anchor - (15 + periods * 30) * MINUTE) > MINUTE:
        return 0
    change = round(anchor - periods * 30 * MINUTE)
    return int(change) if MINUTE <= abs(change) <= 31 * MINUTE else 0


def alternate(curve, drift, start, end):
    times, values, pubs = [], [], []
    for when, value, received in zip(*curve):
        stamp = when - drift
        published = max(stamp, received)
        if start < stamp <= published < end:
            times.append(stamp)
            values.append(value)
            pubs.append(published)
    # 各档独立决定可用性。前千的缺报不影响后两档采用哪条曲线。
    if len(times) < 2:
        return curve
    return Curve(tuple(times), tuple(values), tuple(pubs))


def comparison(worker, prior_ids):
    changed = {}
    offsets = {}
    for key in prior_ids:
        event = worker.events[key]
        delta = displacement(event)
        if not delta:
            continue
        series = tuple(alternate(c, delta, event.start, event.end) for c in event.series)
        changed[key] = event._replace(series=series)
        offsets[key] = delta
    if not changed:
        return None, {}
    substitute = Forecaster({**worker.events, **changed})
    return substitute, offsets


def combine(current, alternate_value):
    # 误差来源无法凭时间戳唯一确认。向另一估计移动一半，单次变动最多十万分。
    return current + max(-100000.0, min(100000.0, (alternate_value - current) * 0.5))
