"""国服四档的历史上侧参考。结果仅表示回顾检验中的保护报价，不承诺未来覆盖。"""

from bisect import bisect_right
from math import exp, isfinite, log, sqrt
from statistics import median
from typing import NamedTuple

TIERS = (500, 1000, 1500, 2000)
ERA = "voice500_1500"
HOUR = 3_600_000
DAY = 24 * HOUR


class Curve(NamedTuple):
    time: tuple
    value: tuple
    published: tuple

    def at(self, cutoff):
        i = bisect_right(self.time, cutoff) - 1
        while i >= 0 and self.published[i] > cutoff:
            i -= 1
        return i


class Past(NamedTuple):
    start: int
    end: int
    kind: str
    series: tuple
    terminal: tuple
    available: int
    released: tuple = ()

    @property
    def duration(self):
        return self.end - self.start


def timeline(points, start, *, issued=None, cutoff=None):
    times, scores, seen = [], [], []
    for point in points:
        if point.get("isFinal"):
            if issued is not None:
                raise ValueError("预测输入不得包含终线")
            continue
        stamp = point["time"]
        release = point.get("available_at", stamp)
        score = point["ep"]
        if not (
            type(stamp) is int
            and type(release) is int
            and start <= stamp <= release
            and type(score) in (int, float)
            and isfinite(score)
            and score >= (scores[-1] if scores else 0)
            and (not times or stamp > times[-1])
        ):
            raise ValueError("分数、发布时间或顺序异常")
        if issued is not None and (release > issued or stamp > cutoff):
            raise ValueError("读取到起报时尚不可见的分数")
        times.append(stamp)
        scores.append(score)
        seen.append(release)
    if issued is not None and (len(times) < 2 or issued - times[-1] > 3 * HOUR or scores[-1] <= 0):
        raise ValueError("历史点不足或最新分数已过期")
    return Curve(tuple(times), tuple(scores), tuple(seen))


def completed(event):
    start, end = event["start_at"], event["end_at"]
    if event["server"] != "cn" or event["era"] != ERA or not start < end:
        raise ValueError("服务器、奖励规则或先例赛程不符")
    series, terminal, seen = [], [], []
    for tier in TIERS:
        data = event["tiers"][str(tier)]
        label = data["label"]
        stamp = label["time"]
        release = label.get("available_at", stamp)
        if not (
            type(stamp) is int
            and type(release) is int
            and end <= stamp <= release
            and label.get("isFinal", True) is True
            and type(label["ep"]) in (int, float)
            and isfinite(label["ep"])
            and label["ep"] > 0
        ):
            raise ValueError("历史终线无效")
        curve = timeline(data["points"], start)
        # 旧活动的普通观测也必须在赛程内，归档后补齐的记录不能早于其真实发布时间使用。
        if len(curve.time) < 2 or curve.time[-1] >= end:
            raise ValueError("历史档线至少需要两次结算前的观测")
        if curve.value[-1] > label["ep"]:
            raise ValueError("历史终线低于已观测分数")
        series.append(curve)
        terminal.append(label["ep"])
        seen.append(max(release, max(curve.published, default=release)))
    return Past(
        start, end, event["event_type"], tuple(series), tuple(terminal), max(seen), tuple(seen)
    )


def visible(panel):
    tasks = panel["tasks"]
    by = {t["tier"]: t for t in tasks}
    if len(tasks) != 4 or set(by) != set(TIERS) or len({t["case_id"] for t in tasks}) != 4:
        raise ValueError("档位不全或预测编号重复")
    first = by[2000]
    start, end, at = first["start_at"], first["end_at"], first["issued_at"]
    horizon = panel["horizon_hours"]
    if not (start < at < end and isfinite(horizon) and round(horizon * HOUR) == end - at):
        raise ValueError("起报时刻与剩余时长不符")
    fields = ("start_at", "end_at", "issued_at", "history_event_ids", "event_type")
    curves = []
    for t in (by[tier] for tier in TIERS):
        if (
            "label" in t
            or t["server"] != "cn"
            or t["era"] != ERA
            or t["event_id"] != panel["event_id"]
            or t["horizon_hours"] != horizon
            or any(t[k] != first[k] for k in fields)
        ):
            raise ValueError("预测面板不一致或包含终线")
        cut = t["input_cutoff_at"]
        if cut is None or not start <= cut <= at:
            raise ValueError("输入截止时刻无效")
        curves.append(timeline(t["history"], start, issued=at, cutoff=cut))
    return by, tuple(curves)


def restore_order(values):
    """只能向前抬高。前千的任何估计均不能改变后两档。"""
    result = list(values)
    for i in (2, 1, 0):
        result[i] = max(result[i], result[i + 1])
    return result


def channels(j):
    # 前千的记录时间、涨速和历史分数同样不能影响后两档。
    return (0, 1, 2, 3) if j < 2 else (0, 2, 3)


def snapshot(series, j, start, cut):
    levels, speeds = [], []
    for channel in channels(j):
        seq = series[channel]
        i = seq.at(cut)
        if i < 1 or seq.value[i] <= 0 or cut - seq.time[i] > 3 * HOUR:
            return None
        levels.append(log(seq.value[i]))
        k = max(0, seq.at(min(cut, seq.time[i] - DAY)))
        rate = 1.0
        if k < i and seq.published[k] <= cut:
            rate = (
                (1 - seq.value[k] / seq.value[i])
                * (seq.time[i] - start)
                / (seq.time[i] - seq.time[k])
            )
        speeds.append(rate)
    gaps = [a - b for a, b in zip(levels, levels[1:])]
    return gaps, speeds, speeds[channels(j).index(j)]


def growth(peer, j, elapsed, left):
    """优先同余时。遇到赛程差异过大时，改在相同进度上估计。"""
    series = peer.series[j]
    same = peer.end - left
    stage = peer.start + int(peer.duration * elapsed / (elapsed + left))
    matched = left <= DAY or elapsed / 2 <= peer.duration - left <= elapsed * 2
    cuts = [same, stage] if matched else [stage, same]
    if elapsed < DAY:
        cuts.append(peer.start + elapsed)
    for cut in cuts:
        if not peer.start < cut < peer.end:
            continue
        k = series.at(cut)
        if (
            k < 1
            or cut - series.time[k] > 3 * HOUR
            or series.value[k - 1] <= 0
            or series.published[k - 1] > cut
        ):
            continue
        before = series.time[k] - peer.start
        after = peer.end - series.time[k]
        if (
            before <= 0
            or after <= 0
            or max(before / elapsed, elapsed / before, left / after, after / left) > 4
        ):
            continue
        scale = sqrt(before / elapsed)
        if cut != same:
            scale *= sqrt(left / after)
        remaining = max(0.0, peer.terminal[j] - series.value[k])
        return remaining / series.value[k] * scale, series.time[k]
    return None


def field(past, series, task):
    """同玩法最后一天的冲刺与当期后半段实际加速分别衡量。"""
    start, end = task["start_at"], task["end_at"]
    lower = series[3]
    elapsed = lower.time[-1] - start
    k = lower.at(start + elapsed // 2)
    accelerating = False
    if (
        k >= 0
        and lower.time[k] > start
        and lower.value[k] > 0
        and start + elapsed // 2 - lower.time[k] <= 3 * HOUR
    ):
        factor = (
            (lower.value[-1] / lower.value[k] - 1)
            * (lower.time[k] - start)
            / (lower.time[-1] - lower.time[k])
        )
        accelerating = factor > 1
    activity, spreads = [], []
    for peer in past:
        high, low = peer.series[0], peer.series[3]
        if peer.kind == task["event_type"]:
            i = low.at(peer.end - DAY)
            if i >= 1 and peer.end - DAY - low.time[i] <= 3 * HOUR and low.value[i] > 0:
                gain = max(0.0, peer.terminal[3] / low.value[i] - 1)
                activity.append(gain * sqrt((low.time[i] - peer.start) / (peer.end - low.time[i])))
        phase = elapsed / (end - start)
        cut = peer.start + min(int(phase * peer.duration), peer.duration - 1)
        a, b = high.at(cut), low.at(cut)
        if min(a, b) >= 1 and low.value[b] > 0 and cut - min(high.time[a], low.time[b]) <= 3 * HOUR:
            spreads.append(max(0.01, high.value[a] / low.value[b] - 1))
    spread = max(0.01, series[0].value[-1] / lower.value[-1] - 1)
    ref = median(sorted(spreads)[: max(1, len(spreads) // 2)]) if spreads else spread
    return (
        bool(activity),
        bool(activity and median(activity) > 1),
        accelerating,
        min(1.0, spread / ref),
    )


def difference(a, b):
    return sum((x - y) ** 2 for x, y in zip(a, b)) / len(a)


def similar(now, previous, duration, peer, same, j, gain):
    shape, rates, own = now
    old_shape, old_rates, old_own = previous
    distance = (
        difference(shape, old_shape)
        + difference(rates, old_rates)
        + log(peer.duration / duration) ** 2 / 4
    )
    weight = (0.01 + distance + (0.0 if same else 0.01)) ** -2
    pace = sqrt(
        max(
            0.0,
            sum(rates)
            * len(old_rates)
            / max(sum(old_rates) * len(rates), 0.01)
            * own
            / max(old_own, 0.01),
        )
    )
    pressure = exp((sum(shape) - sum(old_shape)) / 3) if j == 2 else 1.0
    adjust = sqrt(min(1.5, max(2 / 3, pace))) * pressure
    return weight, (1 + adjust) * gain / 2, distance


def beginning(series, j, task, past, price):
    """早期对齐开场时间，以真正有观测的时长补偿开场均速的不确定性。"""
    seq = series[j]
    start = task["start_at"]
    age = seq.time[-1] - start
    if age >= 3 * DAY:
        return price
    duration = task["end_at"] - start
    gap = log(series[0].value[-1] / series[3].value[-1])
    points = []
    for prior in past:
        if age >= prior.duration:
            continue
        cut = prior.start + age
        s = prior.series[j]
        i = s.at(cut)
        if (
            i < 1
            or s.value[i - 1] <= 0
            or s.published[i - 1] > cut
            or cut - s.time[i] > min(3 * HOUR, age / 4)
        ):
            continue
        high, low = prior.series[0], prior.series[3]
        a, b = high.at(cut), low.at(cut)
        if (
            min(a, b) < 1
            or min(high.value[a], low.value[b]) <= 0
            or cut - min(high.time[a], low.time[b]) > 3 * HOUR
        ):
            continue
        before = s.time[i] - prior.start
        speed = seq.value[-1] / age / (s.value[i] / before)
        forecast = prior.terminal[j] * (duration / prior.duration) * speed
        distance = (
            ((log(high.value[a] / low.value[b]) - gap) / 2) ** 2
            + (log(speed) / 3) ** 2
            + (log(prior.duration / duration) / 2) ** 2
        )
        cost = 0.01 if prior.kind != task["event_type"] else 0.0
        points.append((forecast, (0.01 + distance + cost) ** -2))
    if len(points) < 2:
        return price
    total = sum(w for _, w in points)
    center = sum(y * w for y, w in points) / total
    variance = sum((y - center) ** 2 * w for y, w in points) / total
    effective = total * total / sum(w * w for _, w in points)
    extra = max(sqrt(variance * (1 + 1 / effective)), center * (1 / sqrt(len(points) - 1)))
    early = (center + extra) * sqrt(age / (age - (seq.time[0] - start)))
    share = min(1.0, max(0.0, 3 - age / DAY))
    return max(seq.value[-1], min(price, price + share * (early - price)))


def local_gain(points, j, maximum, flags, matching, close, longest, duration):
    known, rush, moving, scale = flags
    n = len(points)
    total = sum(w for w, _, _ in points)
    effective = total * total / sum(w**2 for w, _, _ in points)
    center = sum(g * w for w, g, _ in points) / total
    deviation = sqrt(sum(w * (g - center) ** 2 for w, g, _ in points) / total)
    nearest = sqrt(min(d for _, _, d in points))
    unit = 1 / sqrt(n - 1)
    fee = deviation * sqrt(1 + 1 / effective)
    base = center + max(fee, center * unit)
    local = center + max(fee, center * (unit + nearest))
    peak = maximum * (1 + 1 / n)
    if j == 2:
        # 这一行的参考上限只来自本档先例，任何上位档的报价都不能压低它。
        if rush or moving:
            return min(peak, local)
        if not known:
            return local
        return min(peak, local) * scale
    if (rush or moving) and not close and duration <= longest:
        return maximum * (1 + max(unit, 1 / sqrt(1 + matching)))
    if duration > longest:
        return local
    if j == 3:
        return maximum * (1 + unit) if rush or moving else base
    if rush or moving:
        return max(local, peak)
    doubled = center + max(fee, center * sqrt(2) * unit)
    return max(local, doubled if j == 0 else base)


def one_tier(series, j, task, past, flags):
    start, end = task["start_at"], task["end_at"]
    duration = end - start
    level, stamp = series[j].value[-1], series[j].time[-1]
    age, left = stamp - start, end - stamp
    now = snapshot(series, j, start, task["issued_at"])
    samples, peaks = [], []
    matches = own_matches = 0
    close = False
    for p in past:
        observed = growth(p, j, age, left)
        if observed is None:
            continue
        gain, time = observed
        peaks.append(gain * level)
        same = p.kind == task["event_type"]
        own_matches += int(same)
        previous = snapshot(p.series, j, p.start, time)
        if previous is None:
            continue
        matches += int(same)
        close |= same and 0.75 * duration <= p.duration <= duration / 0.75
        samples.append(similar(now, previous, duration, p, same, j, gain))
    shortest, longest = min(p.duration for p in past), max(p.duration for p in past)
    history = max(p.terminal[j] * sqrt(duration / p.duration) for p in past)
    if peaks:
        extra = max(1 / sqrt(max(1, len(peaks) - 1)), 1 / sqrt(1 + own_matches))
        wide = max(
            history * sqrt(max(0.0, 1 - age / DAY)),
            level + max(peaks) * (1 + extra) * sqrt(max(1.0, duration / longest)),
        )
    else:
        wide = max(history, level)
    known, rush, _, _ = flags
    n = len(samples)
    sparse = n < 2 or len(past) <= 4
    outside = (not known and duration >= shortest) or (rush and not close and duration <= longest)
    start_floor = history * (1 + 1 / sqrt(len(past))) * max(0.0, min(1.0, 2 - 2 * age / DAY))
    if sparse or outside:
        price = wide
    else:
        gain = local_gain(samples, j, max(peaks) / level, flags, matches, close, longest, duration)
        # 开赛未满两天或可匹配场次很少时，局部估计逐步让位给较宽的历史参考。
        cold = max(min(1.0, max(0.0, 2 - age / DAY)), min(1.0, max(0.0, (8 - n) / 4)))
        price = min(wide, max(level, (1 - cold) * (level + gain * level) + cold * wide))
        price = beginning(series, j, task, past, price)
    if sparse or (not known and duration >= shortest) or duration > longest:
        price = max(price, start_floor)
    # 样本量与各档报时差分别影响尚未观测到的涨幅。
    price += max(0.0, price - level) * (1 / max(1, n))
    times = [series[k].time[-1] for k in channels(j)]
    skew = (max(times) - min(times)) / (left + DAY / 2)
    price += max(0.0, price - level) * skew
    if not isfinite(price) or price < level:
        raise ValueError("保护参考无效")
    return price
