"""在同档的旧时点上重放参考值，区分临近结算的回升与开场短时加速。"""

from bisect import bisect_left, bisect_right
from math import isfinite, sqrt
from statistics import median

from .alignment import authorized, matched_tier
from .calibration import UNIT, at_measurement, history_clock, present, unit
from .curves import HOUR, Curve, channels, field, one_tier
from .progress import adjustment as balance
from .progress import by_density, early_price, measurements, phase, reference
from .protection import (
    Stable,
    adjustment,
    coverage_guard,
    enough_samples,
    estimate,
    initial,
    refine_opening,
    settle,
    visible_opening,
)
from .window import adjust, prior_readings, replay_at


def aligned_slice(history, seq, tier_index, stamp):
    parts = [None] * 4
    if any(x.available > stamp for x in history):
        return None
    for k in channels(tier_index):
        item = seq[k]
        size = bisect_right(item.time, stamp)
        if size < 2 or item.time[size - 1] != stamp or item.value[size - 1] <= 0:
            return None
        times = item.time[:size]
        # 上游先验证本次起报收到的全部记录。这里只构造历史测量曲线，不把截面视作曾经发过的预测。
        parts[k] = Curve(times, item.value[:size], times)
    return tuple(parts)


def tail_price(engine, task, seq):
    j = 3
    upper = matched_tier(engine, engine.past, task, seq, j)
    price = adjustment(engine, seq, j, upper)
    prior = (
        one_tier(seq, j, task, engine.past, field(engine.past, seq, task))
        if engine.missing
        else price
    )
    base = estimate(engine, j, seq, upper, price, prior)
    current = visible_opening(engine, seq, j, base)
    steady = settle(engine, seq, j, current, upper, 0.0)
    local = coverage_guard(engine, seq, j, base, initial(engine, seq, j, steady))
    return refine_opening(engine, seq, j, local)


def replay_price(history, spec, series, j, memory, clocks, timing, cache):
    # 保留每一步的后向名次约束。计算前 1500 时前千通道可为空，不依赖相应记录是否齐全。
    now = series[j].time[-1]
    key = ("priced", now, j)
    if key in cache:
        return cache[key]
    task = {k: spec[k] for k in ("start_at", "end_at", "event_type")}
    task.update(issued_at=now, input_cutoff_at=now, horizon_hours=(spec["end_at"] - now) / HOUR)
    engine = Stable(history, task)
    if now - engine.start < 24 * HOUR or engine.missing >= 2 or clocks.noise:
        raise ValueError("不能在缺乏支持的截面上推算参考")
    if j == 3:
        result = (tail_price(engine, task, series),) * 5
    else:
        lower = replay_price(history, task, series, j + 1, memory, clocks, timing, cache)
        first = replay_at(history, task, series, j, memory, clocks, cache)
        values = list(prior_readings(history, task, series, j, memory, clocks, cache))
        sequence = [r.price for r in values]
        bounds = (min(sequence), max(sequence)) if j == 1 and len(sequence) >= 2 else ()
        adj, _ = adjust(j, engine.start, engine.end, first, values)
        state = at_measurement(engine, series, j)
        if state is None:
            raise ValueError("参考点无共同观测")
        one = max(lower[0], first.price)
        two = max(lower[1], adj)
        current = two
        if engine.regular and state.ordinary >= 8:
            current = early_price(two, first.level, state.width, state.age, state.left, state.count)
        current = max(lower[2], current)
        move = balance(
            j, current, one, first.original, state, engine.missing, bounds, True, False, 0.0
        )
        # 先恢复档位顺序，再应用分时修正。此时开赛已满一天。
        base = max(lower[3], current + move)
        step, _ = phase(
            j,
            base,
            two,
            state,
            engine.missing,
            timing[0],
            timing[1],
            series,
            engine.start,
            engine.end,
            sequence,
        )
        last = max(lower[4], base + step)
        result = (one, two, current, base, last)
    if not all(isfinite(v) and v >= series[j].value[-1] for v in result):
        raise ValueError("参考报价异常")
    cache[key] = result
    return result


def at_mark(history, spec, series, j, memory, clocks, timing, cache, distance):
    own = series[j]
    wanted = own.time[-1] - distance * HOUR
    i = bisect_right(own.time, wanted) - 1
    if i < 1 or wanted - own.time[i] > 0.75 * HOUR or own.time[i] - spec["start_at"] < 24 * HOUR:
        return None
    when = own.time[i]
    subset = aligned_slice(history, series, j, when)
    if subset is None:
        return None
    price = replay_price(history, spec, subset, j, memory, clocks, timing, cache)[-1]
    return when, price, own.value[i]


def adjusted(state, price, old, spec, now):
    if not old or old[1] <= state.observed:
        return price, 0
    when, earlier, level = old
    # 已涨分超过按旧价均摊的部分时，逐渐减小旧低位的约束。
    expected = (earlier - level) * (now - when) / max(1.0, spec["end_at"] - when)
    share = unit((state.observed - level - expected) / max(1.0, expected))
    return earlier + max(0.0, price - earlier) * share, 1


def trend_discount(j, state, price, original, values):
    low, left_middle, right_middle, _ = sorted(values)
    center = (left_middle + right_middle) / 2.0
    anchor = center if j == 1 else 0.25 * low + 0.75 * left_middle
    age, left = state.age, state.left
    window = unit((96.0 - left) / 24.0) * unit((age - 48.0) / 12.0) * unit(left / 24.0)
    gain = max(0.0, price - state.observed)
    limit = min(gain / 16.0, sqrt(gain * UNIT) / 4.0)
    release = 0.5 * unit(left / 12.0) * max(0.0, price - anchor)
    extra = 0.0
    if j == 1:
        release *= unit(3.0 - state.width)
        if state.regular:
            # 日、双日涨速都确实放慢时，再收回小部分余量。近期价格已经下行的先抵扣。
            slow = unit(1.0 - max(state.rate24, state.rate48))
            planned = min(
                0.5 * gain * max(0.0, slow - 1.0 / state.count),
                0.5 * max(0.0, original - price),
                limit,
            )
            extra = unit((left - 24.0) / 48.0) * max(0.0, planned - 0.5 * max(0.0, center - price))
    return window * min(limit, release + extra)


def trend(worker, panel, memory):
    report = by_density(worker, panel, memory)
    cache = worker.cache
    history, by, series = authorized(worker, panel)
    spec = by[2000]
    engine = Stable(history, spec)
    clocks = history_clock(history)
    timing = reference(history)
    old = report["sparse"]["ordered"]
    values = list(old)
    for j in (1, 2):
        now = series[j].time[-1]
        valid = 0
        if (
            48 * HOUR < now - engine.start
            and engine.end - now < 96 * HOUR
            and report["receipt"][j] in ("direct", "trajectory")
            and all(enough_samples(history, k) for k in channels(j))
        ):
            state = at_measurement(engine, series, j)
            if (
                state is None
                or state.skew
                or state.ordinary < 8
                or engine.missing >= 2
                or clocks.noise
            ):
                raise ValueError("后段覆盖检测不一致")
            prior = []
            for step in (6, 12, 18, 24):
                item = at_mark(history, spec, series, j, memory, clocks, timing, cache, step)
                point, use = adjusted(state, old[j], item, spec, now)
                prior.append(point)
                valid += use
            if valid >= 3:
                # 参考值已经恢复档位顺序。前 1500 的选择、锚点和最大降幅均不使用前千。
                original = report["reference"]["ordered"][j]
                if (
                    j == 1
                    and report["receipt"][1] == "trajectory"
                    and state.regular
                    and state.left > 24.0
                    and 1.0 - max(state.rate24, state.rate48) > 1.0 / state.count
                ):
                    # 限制降幅的参照价也必须基于同一次收到的曲线。
                    measured = measurements(panel, series)
                    original = present(worker.raw_panel(measured))["ordered"][1]
                values[j] -= trend_discount(j, state, old[j], original, prior)
    answer = present(values)
    if not all(
        isfinite(v) and observed <= v <= prev
        for v, observed, prev in zip(answer["ordered"], report["observed"], old)
    ):
        raise ValueError("后段辅助估计异常")
    return dict(report, trend_price=answer)


def pace(series, start, age, j, complete):
    row = series[j]
    clock = start + age
    # 先例已经结算，允许其采样时刻有一分钟偏差。本场只能向前找本次已收到的记录。
    index = row.at(clock + 60000) if complete else bisect_right(row.time, clock) - 1
    if index < 0 or clock - row.time[index] > 0.6 * HOUR or row.value[index] <= 0:
        return None
    elapsed = row.time[index] - start
    return row.value[index] * HOUR / elapsed if elapsed > 0 else None


def slowdown(engine, series, j, age, reference):
    early = reference * HOUR
    if age <= early:
        return 0.0
    now = pace(series, engine.start, age, j, False)
    before = pace(series, engine.start, early, j, False)
    if not before or not now:
        return 0.0
    other = []
    for event in engine.peers:
        if event.duration < age or (event.start - engine.start) % (24 * HOUR):
            continue
        old_now = pace(event.series, event.start, age, j, True)
        old_early = pace(event.series, event.start, early, j, True)
        if old_now and old_early:
            other.append(old_now / old_early)
    if len(other) < 4:
        return 0.0
    share = unit(1.0 - (now / before) / median(other))
    return share * unit((age - early) / early)


def earlier(engine, series, j, price):
    age = series[j].time[-1] - engine.start
    remain = (engine.span - age) / HOUR
    elapsed = age / HOUR
    if (
        not engine.regular
        or len(engine.peers) < 8
        or engine.missing >= 2
        or remain <= 72.0
        or elapsed >= 72.0
        or elapsed <= 6.0
    ):
        return 0.0
    if j == 1:
        first = slowdown(engine, series, 1, age, 8.0)
        second = slowdown(engine, series, 3, age, 8.0)
        factor = sqrt(first * second)
    else:
        first = slowdown(engine, series, 2, age, 4.0)
        second = slowdown(engine, series, 2, age, 6.0)
        factor = min(first, second)
    gain = max(0.0, price - series[j].value[-1])
    weight = unit((remain - 72.0) / 24.0) * unit((72.0 - elapsed) / 36.0) / (1.0 + engine.missing)
    limit = min(gain / 5.0, sqrt(UNIT * gain) + gain / engine.count)
    return weight * min(limit, 0.5 * gain * factor)


def by_pace(worker, panel, memory):
    report = trend(worker, panel, memory)
    history, by, series = authorized(worker, panel)
    engine = Stable(history, by[2000])
    base = report["sparse"]["ordered"]
    values = list(report["trend_price"]["ordered"])
    for j in (1, 2):
        if report["receipt"][j] in ("direct", "trajectory") and all(
            enough_samples(history, k) for k in channels(j)
        ):
            take = earlier(engine, series, j, base[j])
            # 两种效应重叠时只取一项，不重复从同一份余量扣分。
            values[j] = min(values[j], base[j] - take)
    answer = present(values)
    if not all(
        isfinite(v) and obs <= v <= old
        for v, obs, old in zip(
            answer["ordered"], report["observed"], report["trend_price"]["ordered"]
        )
    ):
        raise ValueError("开场参考估计异常")
    return dict(report, opening_price=answer)


def aligned_rates(series, start, j, rhythm):
    if rhythm is None:
        return None
    first, step = rhythm
    if not 0 < step <= HOUR:
        return None
    # 查找先例典型开场时刻附近的共同记录。有些活动更早的极小值不能直接充当相同阶段的测速起点。
    curves = [series[k] for k in (0, j, 3)]
    available = set(curves[0].time).intersection(curves[1].time, curves[2].time)
    if len(available) < 2:
        return None
    x = min(available, key=lambda v: (abs(v - start - first), v))
    y = min(available, key=lambda v: (abs(v - start - first - step), v))
    if (
        abs(x - start - first) > step / 4
        or abs(y - start - first - step) > step / 4
        or not 0 < y - x <= HOUR
    ):
        return None
    rates = []
    for item in curves:
        a = item.value[bisect_left(item.time, x)]
        b = item.value[bisect_left(item.time, y)]
        if not 0 < a <= b:
            return None
        rates.append((1.0 - a / b) * (y - start) / (y - x))
    return x, y, rates


def launch(engine, series, j, price, rhythm):
    now = series[j].time[-1]
    age = (now - engine.start) / HOUR
    if (
        age > 12.0
        or not engine.regular
        or len(engine.peers) < 8
        or engine.missing >= 2
        or engine.end - now < 72 * HOUR
    ):
        return 0.0, None
    pulse = aligned_rates(series, engine.start, j, rhythm)
    if pulse is None:
        return 0.0, None
    _, stamp, (head, own, rear) = pulse
    elapsed = (now - stamp) / HOUR
    gain = max(0.0, price - series[j].value[-1])
    if j == 1:
        multiplier = 1.5 * unit(2.5 - 0.5 * (own + rear)) * 2.0 ** (-elapsed)
    else:
        multiplier = unit(2.0 - (2.0 * head + own) / 3.0) * unit(1.0 - elapsed / 2.0)
    return min(gain / 3.0, gain / sqrt(engine.count) * multiplier), pulse


def confidence(pulse, first_pair, ordinary):
    if not pulse:
        return 0.0
    first, second, rates = pulse
    # 涨速已回落至平均速度附近，或首两次采样到达较晚时，不以开局冲刺为由下调。
    if (first, second) != tuple(first_pair) or rates[2] < 2.0:
        return 0.0
    return sqrt(unit((ordinary - 7.0) / 3.0))


def confirmed(worker, panel, memory):
    report = by_pace(worker, panel, memory)
    history, by, series = authorized(worker, panel)
    engine = Stable(history, by[2000])
    _, rhythm = reference(history)
    old = report["opening_price"]["ordered"]
    values = list(old)
    for j in (1, 2):
        if report["receipt"][j] in ("direct", "trajectory") and all(
            enough_samples(history, k) for k in channels(j)
        ):
            take, pulse = launch(engine, series, j, old[j], rhythm)
            change = (old[j] - take) - old[j]
            values[j] += change * confidence(pulse, series[3].time[:2], len(engine.peers))
    adjusted = present(values)
    if not all(
        isfinite(v) and obs <= v <= before
        for v, obs, before in zip(adjusted["ordered"], report["observed"], old)
    ):
        raise ValueError("开场脉冲校正异常")
    return dict(report, confirmed=adjusted)
