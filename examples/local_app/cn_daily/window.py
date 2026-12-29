"""用同场已发布的前缀重算旧报价。每次只使用同档及其允许参考的档位。"""

from bisect import bisect_right
from math import isfinite, sqrt
from typing import NamedTuple

from .alignment import authorized, matched_tier, measurement_view
from .calibration import (
    at_measurement,
    bounded,
    bounded_estimate,
    history_clock,
    present,
    reduction,
    unit,
)
from .clock import combine, comparison
from .competition import upper_at
from .curves import HOUR, Curve, channels, field, one_tier
from .protection import (
    Stable,
    adjustment,
    coverage_guard,
    estimate,
    initial,
    interval,
    refine_opening,
    reserve_pair,
    settle,
    usable,
    visible_opening,
    with_history,
)


class Reading(NamedTuple):
    time: int
    level: float
    original: float
    price: float


def prior_raw(history, task, seq, engine, j, prefix):
    # 只为本档求原始值。前 1500 的旧值可以在前千尚未发布时单独重算。
    upper = matched_tier(engine, history, task, seq, j)
    price = adjustment(engine, seq, j, upper)
    prior = price
    if engine.missing and j == 2:
        prior = one_tier(seq, j, task, history, field(history, seq, task))
    base = estimate(engine, j, seq, upper, price, prior)
    step = interval(engine, j) if engine.jump else 0.0
    current = visible_opening(engine, seq, j, base)
    steady = settle(engine, seq, j, current, upper, step)
    local = coverage_guard(engine, seq, j, base, initial(engine, seq, j, steady))
    result = with_history(
        engine, task, seq, j, local, refine_opening(engine, seq, j, local), prefix
    )
    if not isfinite(result) or not seq[j].value[-1] <= result <= local:
        raise ValueError("回看时原始价格超出允许范围")
    if j == 2 and engine.missing >= 2:
        # 单独计算后两档，避免把未参与的前两档空值交给四档检查。
        result, _ = reserve_pair(engine, seq, result, seq[3].value[-1])
    return result


def replay_at(history, spec, seq, j, memory, clocks, cache):
    stamp = seq[j].time[-1]
    if (stamp, j) in cache:
        return cache[stamp, j]
    task = {k: spec[k] for k in ("start_at", "end_at", "event_type")}
    task.update(
        issued_at=stamp, input_cutoff_at=stamp, horizon_hours=(spec["end_at"] - stamp) / HOUR
    )
    engine = Stable(history, task)
    base = prior_raw(history, task, seq, engine, j, cache.setdefault("prefix", {}))
    seen = seq[j].value[-1]
    state = at_measurement(engine, seq, j)
    spacing = 1.0
    if j == 1:
        lower = replay_at(history, spec, seq, 2, memory, clocks, cache)
        spacing = unit((base - lower.original) / max(1.0, seen - lower.level))
    cut = reduction(j, state, base - seen, memory[j], memory.previous, clocks, spacing)
    supported = len(engine.peers) >= 8 and (engine.jump or engine.regular)
    deficit = max(0, engine.missing, memory.previous - engine.count)
    price = bounded(max(seen, base - cut), base, seen, supported, deficit)
    result = Reading(stamp, seen, base, price)
    cache[stamp, j] = result
    return result


def prior_readings(history, spec, series, j, memory, clocks, cache):
    # 不拿后来一次性收到的批量记录回填早先的报价。错开及迟报时沿用单次预测。
    if not usable(series, j):
        return
    own = series[j]
    now = own.time[-1]
    last = now
    width = 12 if j == 1 else 24
    for n, stamp in enumerate(reversed(own.time[:-1]), 1):
        if n > width * 2 or now - stamp > (width + 0.25) * HOUR or last - stamp >= 1.25 * HOUR:
            return
        cut = [None] * 4
        for k in channels(j):
            curve = series[k]
            size = bisect_right(curve.time, stamp)
            if size < 2 or curve.time[size - 1] != stamp or curve.value[size - 1] <= 0:
                return
            cut[k] = Curve(curve.time[:size], curve.value[:size], curve.published[:size])
        if any(p.available > stamp for p in history):
            return
        yield replay_at(history, spec, tuple(cut), j, memory, clocks, cache)
        last = stamp


def adjust(j, start, end, now, previous):
    width = 12 if j == 1 else 24
    left = max(0.01, (end - now.time) / HOUR)
    typical = now.price / max(1.0, (end - start) / HOUR)
    # 只有旧报价与本次的差额超过全程预计一刻钟的涨分，才考虑限制本次的上调。
    margin = typical / 4
    changes = [0.0, 0.0]
    weight = 1.0
    total = 0.0
    count = 0
    last = now.time
    for prev in previous:
        elapsed = (now.time - prev.time) / HOUR
        if not 0 < elapsed <= width + 0.25 or prev.time >= last or prev.level > now.level:
            raise ValueError("回看前缀的时间或观测值无效")
        count += 1
        fade = left / (left + elapsed)
        recency = max(0.0, 1.0 - (elapsed / (width + 0.25)) ** 2)
        expected = (prev.price - prev.level) * (1.0 - fade)
        extra = unit((now.level - prev.level - expected) / max(1.0, expected))
        diff = prev.price - now.price
        changes.append(min(0.0, diff + margin) * (1.0 - extra) * fade * recency)
        total += diff * fade * recency
        weight += recency
        last = prev.time

    # 取两次下调幅度的平均值，只有一个低点时它的影响减半。
    down = sum(sorted(changes)[:2]) * 0.5
    # 价格突降时，最多收回本次相对原价降幅的一半。前千的补偿限于前段。
    up = min(0.5 * max(0.0, now.original - now.price), 0.25 * max(0.0, total / weight))
    if j == 1:
        up *= unit((left - 72) / 48)
    value = max(now.level, now.price + (down + up) * unit(left / width))
    if not isfinite(value):
        raise ValueError("回看校正溢出")
    return value, count


def async_price(engine, series, j, issued, limit):
    upper = upper_at(engine, series, j, issued, limit)
    if j == 3:
        return upper
    # 同一时刻凑不齐两笔观测，改用各档真实采样的时间和涨速。首日的减量随活动进度逐渐缩小。
    latest = max(series[k].time[-1] for k in channels(j))
    age = (latest - engine.start) / HOUR
    level = series[j].value[-1]
    return max(level, upper - 0.1 * (upper - level) / sqrt(1.0 + age / 24))


def adjust_window(worker, panel, memory, bounds, archive):
    report = bounded_estimate(worker, panel, memory)
    history, by, series = authorized(worker, panel)
    spec = by[2000]
    if any(z.available > spec["start_at"] or z.end >= spec["start_at"] for z in history):
        raise ValueError("赛前仍有不可用历史")
    engine = Stable(history, spec)
    clocks = history_clock(history)
    other, offsets = comparison(worker, spec["history_event_ids"])
    second = bounded_estimate(other, panel, memory)["bounded"] if other else None
    prices = list(report["bounded"]["raw"])
    states = []
    cache = worker.cache
    for j in (2, 1, 3):
        count = 0
        mode = "single"
        if measurement_view(series, j)[0] is None:
            prices[j] = async_price(engine, series, j, spec["issued_at"], prices[j])
            mode = "asynchronous"
        elif second:
            prices[j] = combine(report["bounded"]["ordered"][j], second["ordered"][j])
            mode = "clock"
        elif j in (1, 2):
            now = Reading(
                series[j].time[-1], report["observed"][j], report["reference"]["raw"][j], prices[j]
            )
            # 同一前缀只重算一次，后续各阶段共用这组本场旧估计。
            earlier = list(prior_readings(history, spec, series, j, memory, clocks, cache))
            archive[j] = tuple(r.price for r in earlier)
            if j == 1 and len(earlier) >= 2:
                bounds.extend((min(archive[j]), max(archive[j])))
            prices[j], count = adjust(j, spec["start_at"], spec["end_at"], now, earlier)
            if count:
                mode = "window"
        states.append(dict(tier=report["tiers"][j], mode=mode, prior_count=count))
    if not all(isfinite(x) and x >= y for x, y in zip(prices, report["observed"])):
        raise ValueError("校正结果无效")
    report["window"] = present(prices)
    report["sensitivity"] = dict(
        shift_ms={str(k): v for k, v in offsets.items()},
        tiers=sorted(states, key=lambda x: x["tier"]),
    )
    return report
