"""以可见前缀估计国服四档的剩余涨分。所有持续时间均按各档自己的实测时刻计算。"""

from math import exp, isfinite, log, pi, sin, sqrt
from statistics import median
from typing import NamedTuple

from .curves import DAY, HOUR, channels


class Snapshot(NamedTuple):
    level: float
    age: float
    left: float
    daily: float
    mixed: float
    gap: float
    width: float


def speed(series, start, i):
    stamp = series.time[i]
    day = series.value[i] * DAY / (stamp - start)

    def recent(length):
        cutoff = stamp - length
        k = series.at(cutoff)
        if k < 0 or cutoff - series.time[k] > 3 * HOUR or series.value[i] <= series.value[k]:
            return day
        return (series.value[i] - series.value[k]) * DAY / (stamp - series.time[k])

    return day, day**0.5 * (recent(DAY) * recent(2 * DAY)) ** 0.25


def snapshot(series, j, start, end, at):
    # 末两档只引用本档及两翼的实测速度。不能把前千的迟报时间带入样本选择。
    data = {}
    for i in dict.fromkeys((j, 0, 3)):
        s = series[i]
        k = s.at(at)
        if k < 1 or s.value[k] <= 0 or s.time[k] <= start or at - s.time[k] > 3 * HOUR:
            return None
        data[i] = (s.time[k], s.value[k], *speed(s, start, k))
    stamp, level, day, mixed = data[j]
    return Snapshot(
        level,
        stamp - start,
        end - stamp,
        day,
        mixed,
        data[0][3] / mixed,
        log(data[0][1] / data[3][1]),
    )


def charge(p):
    s = p.series[3]
    k = s.at(p.end - DAY)
    if k < 1 or s.value[k] <= 0 or p.end - DAY - s.time[k] > 3 * HOUR:
        return None
    return (p.terminal[3] / s.value[k] - 1) * sqrt((s.time[k] - p.start) / (p.end - s.time[k]))


def quantile(items, q):
    seq = sorted(items)
    x = q * (len(seq) - 1)
    i = int(x)
    return seq[i] + (seq[min(i + 1, len(seq) - 1)] - seq[i]) * (x - i)


def weighted(items):
    return sum(v * w for v, w in items) / sum(w for _, w in items)


def unit(a, h, j):
    return sqrt((h + 1) / (a * (1 + h / 24 if j in (1, 3) else 1.0)))


def competitive_gap(c):
    return max(0.125, c.gap - 1) * c.mixed


def allowance(a, h, j, known, jump):
    # 玩法特性不明或可蓄积资源时，早段不能照搬普通末段的涨幅上限。
    if known and not jump:
        if j in (1, 3):
            return unit(a, h, j) * (1 / sqrt(2.0) if j == 1 else 1.0)
        return sqrt((h + 1) / a) * (1.5 + 1 / sqrt(a))
    return max(h / a, sqrt((h + 1) / a) * (1.5 + 1 / sqrt(a)))


class Race:
    def __init__(self, history, task):
        self.start, self.end = task["start_at"], task["end_at"]
        self.span = self.end - self.start
        self.kind = task["event_type"]
        self.past = history
        self.count = len(history)
        self.peers = []
        self.finals = []
        scores = []
        for p in history:
            f = charge(p)
            if f is None:
                continue
            if p.kind == self.kind:
                scores.append(f)
                if f > 1:
                    self.finals.append(p)
            if f <= 1:
                self.peers.append(p)
        self.known = bool(scores)
        self.jump = self.known and median(scores) > 1
        self.regular = not self.jump and (
            self.known or self.span < min(p.duration for p in history)
        )

    def adjust(self, j, snapshot, estimate, width, rate):
        # 保持原复算结果。需要判断同龄覆盖的新模型只覆写这个步骤。
        return estimate

    def tail_terms(self, s, powers, heat):
        upper = quantile(powers, 0.75) if powers else 0.0
        force = max(1.0, competitive_gap(s) / median(heat)) if heat else 1.0
        return upper, force

    def ordinary(self, s, j, drift, out):
        a, h = s.age / HOUR, s.left / HOUR
        n = self.count
        pressure = exp(s.width)
        # 当期两翼差距较小时，赛程前段的尾段竞逐预留随竞争强弱变化，临近结算逐步收回修正。
        spread = min(1.0, max(0.25, pressure - 1.0)) ** (
            1.5 + 0.5 * h / (a + h) if j in (1, 2) else 1.5
        )
        surge = abs(sin(pi * h / 24))
        lack = 0.0 if self.known else 1 / max(1, n - 1)
        u = 1 / sqrt(n * a)
        phase = max(0.0, (h - 2 * a / 3) / (a + h))
        fee = u + max(lack, phase / 2)
        extra = max(0.0, 1 - h / 12)
        half = 0.5 / max(0.5, h)
        base = (0.5 + surge / sqrt(24)) * spread
        if j != 0:
            initial = 0.75 + max(0.0, a - 8) / 32
            pct = sqrt(pressure / 2) if j == 2 else 1.0
            reach = s.level * (a + h) / a * min(initial, 1 + sqrt(a / 24) / 6) * pct
            out = min(out, max(s.level, reach + (reach - s.level) * drift))
        # 早段比较相同已经过时长。临近冲刺比较相同实际余时。
        opened = []
        widths, speeds = [], []
        residual = []
        powers = []
        heat = []
        for p in self.peers:
            if j != 0 and a <= 72 and p.duration > s.age:
                old = snapshot(p.series, j, p.start, p.end, p.start + s.age)
                if old and old.age >= s.age * 0.75:
                    price = p.terminal[j] * (s.daily / old.daily) * self.span / p.duration
                    dist = (
                        (old.width - s.width) ** 2
                        + (log(s.daily / old.daily) / 3) ** 2
                        + (log(self.span / p.duration) / 2) ** 2
                        + (0.0 if p.kind == self.kind else 0.04)
                    )
                    widths.append(old.width)
                    speeds.append(old.daily)
                    opened.append((price, (0.04 + dist) ** -2))
            if j == 1 or p.duration <= s.left:
                continue
            prev = snapshot(p.series, j, p.start, p.end, p.end - s.left)
            if not prev or prev.age < DAY:
                continue
            age, remain = prev.age / HOUR, prev.left / HOUR
            k = (p.terminal[j] / prev.level - 1 - remain / age) / unit(age, remain, j)
            residual.append(k)
            if j == 2:
                heat.append(competitive_gap(prev))
                powers.append(k * sqrt(competitive_gap(s) / heat[-1]))
        if len(opened) >= 2:
            early = weighted(opened) * min(1.0, pressure / 2) * (1 + 1 / sqrt(2 * a) + 1 / n)
            early = self.adjust(j, s, early, max(widths), max(speeds))
            out = min(out, max(s.level, early))
        count = len(residual)
        cold = max(0.0, 8 - count) / 8
        if j == 0:
            if count < 8:
                return out
            k = quantile(residual, 0.875) + 1 / sqrt(n) + u
        elif j == 1:
            k = base + u + lack
        elif j == 2:
            upper, force = self.tail_terms(s, powers, heat)
            head = min(1.0, sqrt(2 / max(s.gap, 1.0)))
            k = (
                upper * spread * head / force**0.125
                + fee
                + half
                + u * surge
                + extra / 4
                + sqrt(cold)
            )
        else:
            k = base + fee + half + cold
        return min(out, s.level * (1 + (h / a + max(0.0, k) * unit(a, h, j)) * (1 + drift)))

    def accelerated(self, s, j, drift, out):
        a, h = s.age / HOUR, s.left / HOUR
        n = self.count
        values, adjusted = [], []
        clock, elastic, rescaled, ratios = [], [], [], []
        for p in self.finals:
            series = p.series[j]
            # 涨分密集的最后两天从额外赛程的均速外推中移除。
            tail = 2 * DAY if j in (1, 2) else DAY
            k = series.at(p.end - tail)
            ratio = self.span / p.duration
            weight = 1 / (0.01 + log(ratio) ** 2)
            if (
                k >= 1
                and p.end - tail - series.time[k] <= 3 * HOUR
                and series.time[k] > p.start
                and series.value[k] > 0
                and self.span > p.end - series.time[k]
            ):
                before = series.time[k] - p.start
                daily = series.value[k] * DAY / before
                # 收尾形成的涨幅只保留一次，多出的时长按前段均速计算。
                goal = p.terminal[j] + (self.span - p.duration) * series.value[k] / before
                values.append((goal, weight))
                adjusted.append((goal * max(1.0, sqrt(s.daily / daily)), weight))
            if p.duration <= s.left or a < 48:
                continue
            old = snapshot(p.series, j, p.start, p.end, p.end - s.left)
            if old is None or old.age < DAY:
                continue
            q = s.left / (s.left + DAY)
            gain = max(0.0, p.terminal[j] - old.level) * (s.left / old.left) ** q
            ratios.append(ratio)
            clock.append((gain, weight))
            elastic.append((gain * max(1.0, ratio) ** (0.25 * q), weight))
            rescaled.append((gain * sqrt(s.daily / old.daily), weight))
        if not values:
            return out
        mass = max(weighted(values), weighted(adjusted) / sqrt(1.5))
        fee = 1 / sqrt(n) if j == 0 else max(1 / (2 * n), 1 / sqrt(n * a))
        if j in (1, 2):
            fee = max(1 / (n * n), 1 / sqrt(n * a))
        out = min(out, max(s.level, mass * (1 + fee)))
        if not ratios or max(ratios) < 0.75:
            return out
        gain = weighted(elastic)
        if j == 2:
            direct = weighted(clock)
            if max(ratios) <= 1:
                gain = weighted(rescaled) ** 2 / max(1.0, direct)
            else:
                gain = direct ** (1 / 3) * gain ** (2 / 3)
        rate = 1 / sqrt(n) if j == 0 else (1 + abs(sin(pi * h / 24))) / sqrt(a * n) + 0.25 / h
        return min(out, s.level + gain * (1 + rate + drift) * (1 + max(0.0, 1 - h / 12) / 2))

    def amount(self, curves, j, at):
        marks = []
        for i in channels(j):
            seq = curves[i]
            k = seq.at(at)
            if k < 1 or seq.value[k] <= 0 or at - seq.time[k] > 3 * HOUR:
                return None
            marks.append(seq.time[k])
        s = snapshot(curves, j, self.start, self.end, at)
        if not s:
            return None
        a, h = s.age / HOUR, s.left / HOUR
        drift = (max(marks) - min(marks)) / (s.left + DAY / 2)
        maximum = allowance(a, h, j, self.known, self.jump)
        out = s.level * (1 + (h / a + maximum) * (1 + drift))
        if self.regular:
            out = self.ordinary(s, j, drift, out)
        elif self.jump:
            out = self.accelerated(s, j, drift, out)
        return out, s.level, self.end - s.left


def previous_clocks(race, curves, j, stamp):
    # 以本档最后一笔实测时间为准。前 1500 用六小时间隔，其余用三小时间隔。
    step = 6 * HOUR if j == 2 else 3 * HOUR
    first = (race.end - stamp) // step + 1
    for mark in range(int(first), int(first) + 3 * DAY // step):
        cut = race.end - step * mark
        if cut <= race.start:
            return
        earlier = race.amount(curves, j, cut)
        if earlier and earlier[2] < stamp:
            yield earlier


def upper_at(race, curves, j, issued, limit):
    current = race.amount(curves, j, issued)
    if current is None:
        raise ValueError("缺少可用的当前前缀")
    price, level, stamp = current
    remain = race.end - stamp
    for cap, seen, before in previous_clocks(race, curves, j, stamp):
        # 按这段时间的真实追加分向前外推。若已跑在旧估计之前，旧值不再约束本次更新。
        extrapolated = level + (level - seen) * remain / (stamp - before)
        price = min(price, max(level, cap, extrapolated))
    times = [curves[k].time[-1] for k in channels(j)]
    lag = (max(times) - min(times)) / HOUR
    elapsed = (stamp - race.start) / HOUR
    left = remain / HOUR
    reserve = lag * (1 / max(6.0, elapsed) + 1 / (left + 12.0)) + 0.5 / race.count
    result = min(limit, price + (price - level) * reserve)
    if not isfinite(result) or result < level:
        raise ValueError("预测值不可用")
    return result
