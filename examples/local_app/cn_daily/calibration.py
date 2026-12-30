"""利用同一可见前缀和同站历史误差，分别校正两档的保护分。"""

from math import exp, isfinite, sqrt
from statistics import median
from typing import NamedTuple

from .alignment import authorized, measurement_view
from .competition import snapshot
from .curves import HOUR, TIERS, restore_order
from .protection import Stable

UNIT = 10000.0


class Memory(NamedTuple):
    # 两档分别保留同站往期的典型偏差。场次数来自最近一份已完成档案。
    previous: int = 0
    typical1000: float = 0.0
    typical1500: float = 0.0


class State(NamedTuple):
    count: int
    ordinary: int
    known: bool
    regular: bool
    jump: bool
    age: float
    left: float
    observed: float
    width: float
    rate24: float
    rate48: float
    span: float
    skew: float


class Clocks(NamedTuple):
    hours: float = 0.0
    share: float = 0.0
    noise: float = 0.0


def unit(x):
    return min(1.0, max(0.0, x))


def risk(lag, step, spread, usable, coverage, same):
    # 只在多数历史确实出现同向偏离时加回余量。放慢或稀疏的更新不能当成稳定的半小时采样。
    dense = 0.0 < step <= 1.0
    credible = dense and usable >= 4 and coverage >= 0.5 and same >= 0.75 and spread <= step / 4
    period = max(step, 1 / 60)
    hours = min(period, max(0.0, lag - 1 / 60)) if credible else 0.0
    shift = hours / period
    noise = max(0.0, abs(lag) + spread - 1 / 120)
    partial = min(0.5, noise / (noise + 1 / 60))
    return Clocks(hours, shift, max(2 * shift - shift * shift, partial))


def history_clock(history):
    # 只看前 2000 的时间，不借用其他档位的分数、终线或发布时间。
    offsets, steps = [], []
    for past in history:
        times = past.series[3].time
        if len(times) < 8:
            continue
        stride = median(b - a for a, b in zip(times, times[1:]))
        lag = past.end - times[-1]
        if 0 < stride and 0 < lag <= stride * 2:
            offsets.append((lag - stride / 2) / HOUR)
            steps.append(stride / HOUR)
    if not offsets:
        return Clocks()
    loc = median(offsets)
    spread = median(abs(t - loc) for t in offsets)
    agreement = sum(t > 1 / 60 for t in offsets) / len(offsets)
    return risk(loc, median(steps), spread, len(steps), len(steps) / len(history), agreement)


def at_measurement(engine, series, j):
    stamp, seq = measurement_view(series, j)
    if stamp is None:
        return None
    snap = snapshot(seq, j, engine.start, engine.end, stamp)
    if snap is None:
        return None
    own = seq[j]
    when = own.time[-1]
    now = own.value[-1]

    def recent(hours):
        before = when - hours * HOUR
        k = own.at(before)
        if k < 0 or before - own.time[k] > 3 * HOUR or own.value[k] >= now:
            return 1.0
        return (now - own.value[k]) / (when - own.time[k]) * (when - engine.start) / now

    marks = [s.time[-1] for s in seq if s is not None]
    overlap = min(s.time[-1] - s.time[0] for s in seq if s is not None)
    return State(
        engine.count,
        len(engine.peers),
        engine.known,
        engine.regular,
        engine.jump,
        snap.age / HOUR,
        snap.left / HOUR,
        snap.level,
        exp(snap.width),
        recent(24),
        recent(48),
        overlap / HOUR,
        (max(marks) - min(marks)) / HOUR,
    )


def late(j, s, age, gain, width, normal):
    # 只有过去一天、两天的涨速都弱于全程均速，才确认持续放慢。
    day = unit(s.left / 72)
    far = unit((s.left - 24) / 48) ** 2
    quiet = min(0.4, max(0.0, 1.0 - max(s.rate24, s.rate48)))
    persistent = gain * min(0.05, quiet**2 * sqrt(age) / 4)
    typical = UNIT if j == 1 else normal * 0.5
    prior = typical + (min(typical, gain / age) if s.jump else 0.0)
    stable = s.regular and s.known
    if j == 1:
        if not stable:
            return prior
        excess = gain * max(0.0, quiet - 1 / s.count)
        return (
            prior + (excess + persistent) * 0.5 * far * width + UNIT * width**2 * sqrt(day) * 0.25
        )

    # 前 1500 的历史中位数与当前可见的增长速度独立于前千。
    centered = 0.5 * prior + UNIT if stable else prior
    discount = centered * (0.5 + 0.75 * day)
    if stable:
        competitive = UNIT * width**2 * unit(1 - quiet * sqrt(age))
        hourly = min(s.observed / age, gain / age)
        discount += competitive + persistent * 0.5 * far + hourly * far
    return max(prior, discount)


def opening(j, s, age, gain, width, normal, separation):
    if s.jump:
        return gain / s.count**2 * min(1.0, age / 48) * 0.75
    progress = unit((age - 24) / 48)
    coverage = (0.5 + 0.5 * unit(s.span / 6)) * width
    trust = 1.0 if s.known or normal > 0.0 else 0.5
    if j == 1:
        # 前千预测与前 1500 变得接近时，只收回较小的余量。
        amount = gain / sqrt(s.count * min(age, 24.0))
        amount *= width * separation * sqrt(min(1.0, 36 / age)) * (0.75 + 0.5 * progress)
    else:
        amount = sqrt(UNIT * gain) * (1 + 0.25 * progress)
    return amount * coverage * trust


def reduction(j, s, gain, normal, previous, clocks, separation=1.0):
    if s is None:
        # 四档资料够单独起报，但本档没有两条可比的共同观测。此时不猜速率。
        return 0.0
    age = max(1.0, s.age)
    hours = max(0.01, s.left)
    weight = unit((s.left - 72) / 48)
    width = 2 / max(2.0, s.width)
    if s.ordinary >= 8 and (s.jump or s.regular):
        early = opening(j, s, age, gain, width, normal, separation)
        closing = late(j, s, age, gain, width, normal)
        amount = early * weight + closing * (1 - weight)
    else:
        amount = unit((96 - s.left) / 24) * (UNIT if j == 1 else normal * 0.5)

    # 先例被截短、各档不同步时放慢回收。对同一次资料缺失只取较大的风险。
    history = max(0, previous - s.count)
    lagged = max(0.0, s.skew - 1 / 60) / 0.25
    amount /= 1 + max(history, lagged)
    hours_off, fraction, noise = clocks
    amount *= 1 - weight * noise - (1 - weight) * fraction**2 * 0.25

    # 早期预测会影响后续多个时点。收尾则单独考虑最后一次更新。
    if not s.jump:
        pressure = unit((s.width - 1.0) / 2)
        sensitivity = max(1 / age, 1 / sqrt(3 * age))
        amount -= (
            gain
            * hours_off
            * weight
            * pressure**2
            * sensitivity
            * min(1.0, (4 * fraction / 3) ** 2)
        )
    amount -= gain * min(1.0, hours_off / hours) * max(0.0, 1 - hours / 3) * fraction
    return amount


def corrected(raw, levels, states, memory, clocks):
    if (
        len(raw) != 4
        or len(levels) != 4
        or len(states) != 2
        or not all(isfinite(a) and isfinite(b) and a >= b >= 0 for a, b in zip(raw, levels))
        or memory.previous < 0
        or not all(isfinite(z) and z >= 0 for z in memory[1:])
    ):
        raise ValueError("原始报价、实测或校正档案无效")
    estimates = list(raw)
    spacing = unit((raw[1] - raw[2]) / max(1.0, levels[1] - levels[2]))
    for j in (1, 2):
        change = reduction(
            j,
            states[j - 1],
            raw[j] - levels[j],
            memory[j],
            memory.previous,
            clocks,
            spacing if j == 1 else 1.0,
        )
        if not isfinite(change):
            raise ValueError("校正量溢出")
        estimates[j] = max(levels[j], raw[j] - change)
    return estimates


def present(quote):
    ordered = restore_order(quote)
    return dict(raw=list(quote), ordered=ordered)


def estimate(worker, panel, memory):
    history, by, series = authorized(worker, panel)
    task = by[2000]
    engine = Stable(history, task)
    raw = worker.raw_panel(panel)
    levels = [s.value[-1] for s in series]
    states = [at_measurement(engine, series, j) for j in (1, 2)]
    clocks = history_clock(history)
    after = corrected(raw, levels, states, memory, clocks)
    return dict(
        event=panel["event_id"],
        issued_at=task["issued_at"],
        tiers=list(TIERS),
        observed=levels,
        sampled_at=[s.time[-1] for s in series],
        clocks=clocks._asdict(),
        reference=present(raw),
        corrected=present(after),
    )


def bounded(value, base, observed, supported, deficit):
    if not (
        all(isfinite(v) for v in (value, base, observed)) and min(value, base) >= observed >= 0
    ):
        raise ValueError("异常时钟补分需要合法的原始预测与观测值")
    if value <= base:
        return value
    if not supported:
        return base
    # 避免在很早的时段，把历史时钟误差按全场涨幅直接放大。缺失历史时进一步缩小新增量。
    ceiling = sqrt(UNIT * (base - observed))
    return base + min(value - base, ceiling) / (1 + max(0, deficit)) ** 2


def bounded_estimate(worker, panel, memory):
    report = estimate(worker, panel, memory)
    initial = report["reference"]["raw"]
    after = report["corrected"]["raw"]
    prices = list(after)
    if any(after[j] > initial[j] for j in (1, 2)):
        history, by, _ = authorized(worker, panel)
        engine = Stable(history, by[2000])
        supported = len(engine.peers) >= 8 and (engine.regular or engine.jump)
        deficit = max(engine.missing, memory.previous - engine.count, 0)
        for j in (1, 2):
            prices[j] = bounded(after[j], initial[j], report["observed"][j], supported, deficit)
    report["bounded"] = present(prices)
    return report
