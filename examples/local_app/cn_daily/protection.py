"""国服四档历史保护分。所有修正只基于已发布记录，历史无低估不能替代未来验收。"""

from bisect import bisect_right
from math import exp, isfinite, log, sqrt
from statistics import mean, median, stdev

from .alignment import authorized, matched_tier, measurement_view
from .competition import Race, competitive_gap, quantile, snapshot, unit
from .curves import HOUR, TIERS, Curve, channels, field, one_tier


class Supported(Race):
    def __init__(self, history, task):
        super().__init__(history, task)
        self.outside = [False] * len(TIERS)
        self.first = [True] * len(TIERS)

    def adjust(self, j, snapshot, estimate, width, rate):
        # 当宽度与本档日均速都超出整个先例范围，按两项相对超幅中较小的一项放宽。
        wide = snapshot.width > width
        fast = snapshot.daily > rate
        if self.first[j]:
            self.outside[j] = wide and fast
            self.first[j] = False
        if wide and fast:
            return estimate * min(exp(snapshot.width - width), snapshot.daily / rate)
        return estimate


def profile(curves, j, start, cut):
    values = []
    for channel in (0, j, 3):
        row = curves[channel]
        k = row.at(cut)
        if k < 1 or row.time[k] <= start or row.value[k] <= 0 or cut - row.time[k] > 3 * HOUR:
            return None
        values.append((row.value[k], row.time[k], k))
    level, when, index = values[1]
    seq = curves[j]
    elapsed = when - start

    def rate(t):
        x = seq.at(t)
        if x < 0 or x >= index or t - seq.time[x] > 3 * HOUR or seq.value[x] >= level:
            return 1.0
        return ((level - seq.value[x]) / (when - seq.time[x])) / (level / elapsed)

    mid = start + elapsed // 2
    return elapsed, level, values[0][0] / values[2][0], rate(mid), rate(max(mid, when - 24 * HOUR))


def enough_samples(history, j):
    spans = [item.series[j].time for item in history if len(item.series[j].time) >= 2]
    # 先例大面积缺报时，不把少数测量当作充分覆盖的同龄数据。
    return bool(spans) and sum(row[-1] - row[0] for row in spans) <= HOUR * sum(
        len(row) - 1 for row in spans
    )


def peers_upper(race, j, obs):
    if len(race.peers) < 8:
        return float("inf")
    elapsed, level, width, mid, recent = obs
    a = elapsed / HOUR
    if not race.regular or a > 72 or race.outside[j] or not enough_samples(race.past, j):
        return float("inf")
    ratios = []
    for p in race.peers:
        if p.duration <= elapsed:
            continue
        ref = profile(p.series, j, p.start, p.start + elapsed)
        if not ref or ref[0] < elapsed * 0.75:
            continue
        age, score, before, first, last = ref
        factor = p.terminal[j] / score * (age / HOUR) / (p.duration / HOUR)
        if j == 0:
            factor *= (mid / first * (recent / last)) ** 0.25
        elif j == 2:
            factor *= sqrt(width / before)
        ratios.append(factor)
    count = len(ratios)
    if count < 8:
        return float("inf")
    if j == 0:
        samples = [log(max(0.0001, x)) for x in ratios]
        upper = exp(mean(samples) + 1.5 * stdev(samples))
    else:
        upper = quantile(ratios, 0.9)
    return max(level, level * (race.span / HOUR) / a * upper * (1 + 1 / sqrt(a * count)))


def adjustment(race, series, j, upper):
    cut, common = measurement_view(series, j)
    if cut is None or not (race.regular or race.jump):
        return upper
    obs = profile(common, j, race.start, cut)
    elapsed, level, width, _, _ = obs
    age = elapsed / HOUR
    left = race.span / HOUR - age
    n = race.count
    span = min(c.time[-1] - c.time[0] for c in common if c is not None)
    effective = n + span // (3 * HOUR)
    score = series[j].value[-1]
    premium = max(0.0, upper - level * (race.span / HOUR) / age)
    scale = sqrt((left + 1) / (age * (1 + left / 24 if j in (1, 3) else 1.0)))
    uncertainty = level * scale / sqrt(n * age)
    ratio = max(1.0, width)
    reduction = uncertainty / sqrt(ratio)
    if j in (1, 2):
        # 按各档剩余涨幅的归一化单位折算，冲刺机制和普通机制分别估计。
        time = sqrt(left / (left + 24))
        intensity = min(1.0, 2 / ratio)
        quarter = premium / (2 * sqrt(effective))
        direct = uncertainty * (time if j == 1 else intensity)
        if not race.known:
            extra = (
                min(premium / sqrt(effective), (upper - level) / effective)
                if j == 1
                else quarter * intensity
            )
        elif race.jump:
            extra = (
                premium / sqrt(n * age) * time
                if j == 1
                else premium / sqrt(n * effective) / sqrt(ratio)
            )
        else:
            extra = (quarter if j == 1 else uncertainty) * intensity
        reduction = max(direct, extra)
    # 两个上界都从当前原价出发，不在同一预测上连扣两次。
    result = max(score, min(upper - reduction, peers_upper(race, j, obs)))
    if not isfinite(result) or result > upper:
        raise ValueError("保护分调整异常")
    return result


def absence(spans, start, end):
    # 一段空白足以再容纳一场时才计数。无短间隔可参考时不臆造停服期。
    lengths = [b - a for a, b in spans] + [end - start]
    idle = [a - b for (_, b), (a, _) in zip(spans, spans[1:] + [(start, end)])]
    if min(lengths) <= 0 or min(idle) <= 0:
        raise ValueError("时序无效")
    shortest = min(lengths)
    normal = [g for g in idle if g < shortest]
    rest = median(normal) if normal else 0
    cycle = median(lengths) + rest
    return sum(max(1, round((g - rest) / cycle)) for g in idle if g >= shortest)


def compensate(price, prior, level, count, missing):
    if not missing or prior <= price:
        return price
    risk = missing / (count + missing)
    room = min(prior - price, max(0.0, price - level))
    # 空缺越多越保守，但不把原来整段高估直接叠加回来。
    increment = min(sqrt(risk) * room, risk * sqrt(price * room))
    value = min(prior, price + increment)
    if not isfinite(value) or value < price:
        raise ValueError("缺失先例修正无效")
    return value


class Evidence(Supported):
    def __init__(self, history, task):
        super().__init__(history, task)
        self.missing = absence([(p.start, p.end) for p in history], self.start, self.end)

    def tail_terms(self, s, powers, heat):
        count = len(powers)
        if count <= 1:
            return super().tail_terms(s, powers, heat)
        pressure = competitive_gap(s) / median(heat)
        # 当前竞争强于历史中位水平且上四分之一不足三例时，按少一例估计。
        slots = max(self.missing, int(pressure > 1 and (count + 1) / 4 < 3))
        q = min(1.0, 0.75 * (count - 1 + slots) / (count - 1))
        return quantile(powers, q), max(1.0, pressure)


def estimate(engine, j, series, upper, price, prior):
    m = engine.missing
    n = engine.count
    level = series[j].value[-1]
    if j == 1:
        # 玩法缺少先例且可比活动稀少时，不再减去上界内的预留。
        return upper if not engine.known and len(engine.peers) < 8 else price
    if not m:
        return price
    if j != 2:
        return compensate(price, prior, level, n, m)
    room = max(0.0, min(prior - price, price - level)) * (m / (m + n))
    if len(engine.peers) < 8:
        return price + room
    # 有足够同龄记录时只减小原来的下调，不把两种缓冲相加。
    extra = (upper - price) * m / (1 + m)
    return price + min(extra, room)


def at_age(series, j, start, at, *, ended):
    minute = HOUR // 60
    points = []
    for k in (0, j, 3):
        row = series[k]
        i = row.at(at + (minute if ended else 0))
        limit = HOUR // 2 + minute if ended else 3 * HOUR
        if i < 0 or row.value[i] <= 0 or row.time[i] <= start or at - row.time[i] > limit:
            return None
        points.append((row, i))
    (head, a), (own, b), (bottom, c) = points
    elapsed = own.time[b] - start
    if ended and elapsed < (at - start) * 0.75:
        return None
    level = own.value[b]
    middle = start + elapsed // 2
    old = own.at(middle)
    rate = 1.0
    if 0 <= old < b and middle - own.time[old] <= 3 * HOUR and own.value[old] < level:
        rate = ((level - own.value[old]) / (own.time[b] - own.time[old])) / (level / elapsed)
    return elapsed, level, head.value[a] / bottom.value[c], level / bottom.value[c], rate


def opening(engine, series, j, price):
    if j not in (1, 2) or not engine.regular or len(engine.peers) < 8:
        return price
    cut, common = measurement_view(series, j)
    if cut is None:
        return price
    now = at_age(common, j, engine.start, cut, ended=False)
    if not now:
        return price
    elapsed, level, width, share, pace = now
    age = elapsed / HOUR
    if age > (24 if j == 2 else 72):
        return price
    plain, spread, momentum = [], [], []
    max_width, max_speed = 0.0, 0.0
    for p in engine.peers:
        if p.duration <= elapsed + HOUR // 60:
            continue
        # 仅允许先例的时刻落在参考年龄之后一分钟内。当前活动不享受这一窗口。
        obs = at_age(p.series, j, p.start, p.start + elapsed, ended=True)
        if not obs:
            continue
        delay, value, previous_width, previous_share, previous_pace = obs
        progress = p.terminal[j] / value * (delay / HOUR) / (p.duration / HOUR)
        relative = width / previous_width / (share / previous_share)
        plain.append(progress)
        spread.append(progress * sqrt(relative))
        momentum.append(
            progress
            * ((width / previous_width) * (pace / previous_pace) / (share / previous_share)) ** 0.25
        )
        max_width = max(max_width, previous_width)
        max_speed = max(max_speed, value * 24 / (delay / HOUR))
    samples = len(plain)
    if samples < 8 or (width > max_width and level * 24 / age > max_speed):
        return price
    if j == 1:
        factor = min(quantile(plain, 0.9), quantile(spread, 0.9))
        if engine.known and age <= 48:
            factor = min(factor, quantile(momentum, 0.75))
    else:
        factor = quantile(spread, 0.75)
    projected = level * (engine.span / HOUR) / age * factor * (1 + 1 / sqrt(samples * age))
    return max(series[j].value[-1], min(price, projected))


class Stable(Evidence):
    def tail_terms(self, s, powers, heat):
        q, force = super().tail_terms(s, powers, heat)
        # 先例上四分之一不足三例时，压力中位数容易因一场进出而突变。
        if 1 < len(powers) and len(self.peers) < 12 and force > 1:
            force = sqrt(force)
        return q, force


def interval(engine, j):
    # 按已结束同玩法活动实际更新频率计，不假定站点总是半小时一报。
    steps = []
    for past in engine.finals:
        times = past.series[j].time
        if len(times) > 1:
            steps.append(median([b - a for a, b in zip(times, times[1:])]))
    return median(steps) / HOUR if steps else 0.0


def visible_opening(engine, series, j, base):
    if j not in (1, 2) or (j == 1 and not engine.known):
        return base
    at, seq = measurement_view(series, j)
    if at is None:
        return base
    clocks = [p.time[-1] for p in seq if p is not None]
    covered = min(p.time[-1] - p.time[0] for p in seq if p is not None)
    # 共同截面中各档的错位超过最短实测区间时，开场水平不可直接类比。
    if max(clocks) - min(clocks) > covered:
        return base
    return opening(engine, series, j, base)


def slowdown(seq, start, hours):
    t, value = seq.time[-1], seq.value[-1]
    when = t - hours * HOUR
    k = seq.at(when)
    if k < 0 or when - seq.time[k] > 3 * HOUR or seq.value[k] >= value:
        return 0.0
    rate = (value - seq.value[k]) / (t - seq.time[k]) * (t - start) / value
    return max(0.0, 1 - rate)


def recent_rate(curve, start, hours):
    now, value = curve.time[-1], curve.value[-1]
    before = now - hours * HOUR
    k = curve.at(before)
    if k < 0 or before - curve.time[k] > 3 * HOUR or curve.value[k] >= value:
        return 1.0
    return (value - curve.value[k]) / (now - curve.time[k]) * (now - start) / value


def late_fee(s, curve, j, start, count, known, jump, base):
    # 两种尺度都从同一笔上界估计可释放的预留，不能先后叠扣。
    a, h = s.age / HOUR, s.left / HOUR
    w = max(1.0, exp(s.width))
    u = s.level / a
    g = max(0.0, base - s.level)
    p = max(0.0, g - u * h)
    d = recent_rate(curve, start, 24)
    strength = min(1.0, max(0.0, d - 1.0))
    mid = min(1.0, max(0.0, 2 - s.gap))
    late = min(1.0, max(0.0, 1 - h / 72))
    if jump:
        if j == 1:
            pressure = g * strength / sqrt(a * count) * mid
            block = g / (count + a / 3) * min(1.0, max(0.0, (h - 48) / 48))
            return max(pressure, block)
        return max(p / sqrt(count * a) * late, g / a * (h / (h + a)))
    drift = max(0.0, 1 - s.mixed / s.daily)
    width = min(1.0, max(0.0, 3 - w))
    if not known:
        return g / (count + a / 3) * late if j == 1 else p * drift * width
    if j == 1:
        quiet = min(1 - d, 1 - recent_rate(curve, start, 48))
        change = g * max(0.0, quiet - 1 / sqrt(a)) * min(1.0, 2 / w)
        return max(u * strength, change)
    drop = g * max(0.0, drift - 1 / sqrt(count * a)) * width / 2
    return max(drop, g / a * mid)


def settle(engine, series, j, base, upper, cadence):
    if j not in (1, 2):
        return base
    at, seq = measurement_view(series, j)
    if at is None:
        return base
    s = snapshot(seq, j, engine.start, engine.end, at)
    a, h = s.age / HOUR, s.left / HOUR
    if a <= (72 if j == 1 else 24):
        return base
    width = max(1.0, exp(s.width))
    crowded = min(1.0, max(0.0, width - 1.0))
    n = engine.count
    hourly = s.level / a
    risk = s.level * unit(a, h, j) / sqrt(n * a)
    enough = not engine.missing and len(engine.peers) >= 8
    if j == 2 and a > 72 and engine.regular and engine.missing >= 2 and len(engine.peers) >= 8:
        # 先例缺失两期以上会移动涨幅的上四分位，恢复共同时间上界内的预留。
        return max(base, upper)
    if a > 72 and enough and (engine.regular or engine.jump):
        extra = 0.0
        if engine.jump:
            extra = min(
                max(0.0, upper - base), max(0.0, base - s.level) * min(1.0, cadence / (2 * h))
            )
        total = base + extra
        cut = late_fee(s, seq[j], j, engine.start, n, engine.known, engine.jump, total)
        return max(series[j].value[-1], total - cut)
    if engine.jump:
        # 先例的最后一次可比采样可能正好跨过一次更新，按半次采样窗口补偿。
        per_hour = max(0.0, base - s.level) / h
        pad = min(max(0.0, upper - base), per_hour * min(h, cadence / 2))
        cut = (
            (risk / width * (h / (h + 24)) if j == 1 else hourly / sqrt(n) * crowded)
            if enough
            else 0.0
        )
        cut -= pad
    elif not engine.regular or not enough:
        return base
    elif engine.known:
        cut = risk / sqrt(n) * crowded if j == 1 else hourly / 2 / max(1.0, s.gap) / sqrt(width)
    elif j == 1:
        cut = hourly / 2 * min(1.0, 2 / width)
    else:
        loss = min(slowdown(seq[j], engine.start, z) for z in (24, 48))
        cut = loss * max(0.0, base - s.level) / sqrt(n) / width
    return max(series[j].value[-1], base - cut)


def release(
    ordinary, known, regular, jump, missing, count, age, left, seen, level, coverage, skew, j, base
):
    if j not in (1, 2) or ordinary < 8 or age >= 72 or left <= 72 or skew > min(0.5, coverage):
        return base
    gain = max(0.0, base - seen)
    strength = 1 / (1 + missing) ** 2
    limit = 72
    if jump:
        change = gain / (1 + sqrt(age * ordinary))
    elif not regular:
        return base
    elif not known:
        change = seen / age / 2 if j == 1 else min(gain / count, 2 * seen / age)
    elif j == 1:
        if missing:
            return base
        change = gain / (count * sqrt(count))
    else:
        limit = 24
        change = gain * sqrt(left / (left + age)) / sqrt(24 * count)
    # 在作用期的末端连续收敛，避免过了某个钟点突然补回整段余量。
    taper = sqrt(max(0.0, 1 - age / limit) * min(1.0, (left - 72) / 24))
    return max(level, base - change * (taper * strength))


def initial(engine, series, j, base):
    if j not in (1, 2):
        return base
    at, seq = measurement_view(series, j)
    if at is None:
        return base
    clocks = [p.time[-1] for p in seq if p is not None]
    covered = min(p.time[-1] - p.time[0] for p in seq if p is not None)
    stamp = seq[j].time[-1]
    return release(
        len(engine.peers),
        engine.known,
        engine.regular,
        engine.jump,
        engine.missing,
        engine.count,
        (stamp - engine.start) / HOUR,
        (engine.end - stamp) / HOUR,
        seq[j].value[-1],
        series[j].value[-1],
        covered / HOUR,
        (max(clocks) - min(clocks)) / HOUR,
        j,
        base,
    )


def coverage_guard(engine, series, j, reference, candidate):
    if j not in (1, 2) or candidate >= reference:
        return candidate
    at, seq = measurement_view(series, j)
    if at is None or seq[j].time[-1] - engine.start > 72 * HOUR:
        return candidate
    stamps = [p.time[-1] for p in seq if p is not None]
    seen = min(p.time[-1] - p.time[0] for p in seq if p is not None)
    # 当前各档错开的时长和先例缺口都可能让开场高估被过度收回，只取较大的风险。
    offset = min(1.0, (max(stamps) - min(stamps)) / max(1.0, seen))
    risk = sqrt(engine.missing / (engine.count + engine.missing))
    return candidate + max(offset, risk) * (reference - candidate)


def opening_cut(
    j,
    known,
    regular,
    jump,
    missing,
    count,
    ordinary,
    age,
    left,
    score,
    latest,
    width,
    share,
    pressure,
    first,
    coverage,
    skew,
    rate3,
    rate6,
    value,
):
    if j not in (1, 2) or age >= 48 or left <= 72 or ordinary < 8 or skew > min(0.5, coverage):
        return value
    gain = max(0.0, value - score)
    depth = count + missing
    width = max(width, 1.0)
    band = min(1.0, max(0.0, 3 - width))

    def taper(hours):
        return max(0.0, 1 - age / hours) * min(1.0, (left - 72) / 24)

    if jump:
        if j == 1:
            amount = gain * max(0.0, 1 - rate3) / depth / max(1.0, pressure)
            cut = min(value - latest, amount * taper(48)) / 2
        else:
            cut = gain / sqrt(depth * (age + left)) * taper(48)
    elif not regular:
        return value
    elif not known:
        cut = gain * first / age / sqrt(depth) * taper(12 if j == 1 else 6)
    elif j == 1:
        # 从前 500 和前 2000 按对数名次插值得到参照线，使用本档高出参照的程度。
        convex = max(0.0, log(share) - log(width) / 2)
        cut = gain * convex * band * taper(24)
    else:
        # 前 1500 自己的六小时涨速和两翼宽度即可判断，不使用前千信息。
        curve = max(0.0, 1 - max(0.25, rate6))
        plunge = gain * curve / sqrt(depth) * band * taper(48)
        head = gain / sqrt(depth * age) * band * taper(12) if not missing else 0.0
        cut = min(value - latest, max(plunge, head)) / 2
    return value - min(value - latest, cut) / (1 + missing) ** 2


def refine_opening(engine, series, j, value):
    if j not in (1, 2) or len(engine.peers) < 8:
        return value
    at, seq = measurement_view(series, j)
    if at is None:
        return value
    start = engine.start
    curve = seq[j]
    age = (curve.time[-1] - start) / HOUR
    left = (engine.end - curve.time[-1]) / HOUR
    if age >= 48 or left <= 72:
        return value
    s = snapshot(seq, j, start, engine.end, at)
    stamps = [p.time[-1] for p in seq if p is not None]
    cover = min(p.time[-1] - p.time[0] for p in seq if p is not None)
    first = max(p.time[0] - start for p in seq if p is not None)
    return opening_cut(
        j,
        engine.known,
        engine.regular,
        engine.jump,
        engine.missing,
        engine.count,
        len(engine.peers),
        age,
        left,
        s.level,
        series[j].value[-1],
        exp(s.width),
        s.level / seq[3].value[-1],
        s.gap,
        first / HOUR,
        cover / HOUR,
        (max(stamps) - min(stamps)) / HOUR,
        recent_rate(curve, start, 3),
        recent_rate(curve, start, 6),
        value,
    )


# 近六小时每半小时取一笔，更早的时点逐步拉开。
STEPS = tuple(i / 2 for i in range(1, 13)) + (9, 12, 18, 24, 36, 48, 72)


def usable(curves, j):
    when = curves[j].time[-1]
    return all(
        curves[k].time[-1] == when and curves[k].published == curves[k].time for k in channels(j)
    )


def previous_panels(engine, curves, j):
    if engine.missing or len(engine.peers) < 8 or not usable(curves, j):
        return
    seq = curves[j]
    now = seq.time[-1]
    # 较早的参考时点只核对本档确实使用的先例。前千独有的发榜延迟不改变后两档的时窗。
    first = max(
        max(p.released[k] for k in channels(j)) if p.released else p.available for p in engine.past
    )
    last = now
    for lag in STEPS:
        # 一分钟只为吸收半小时采集周期的秒级抖动。之前的观测必须确实存在。
        t = now - int(lag * HOUR)
        k = bisect_right(seq.time, t + HOUR // 60) - 1
        if k < 1 or seq.time[k] < first:
            return
        stamp = seq.time[k]
        if stamp >= last or t - stamp > HOUR // 2 or stamp <= engine.start:
            continue
        last = stamp
        aligned = [None] * len(curves)
        for i in channels(j):
            s = curves[i]
            n = bisect_right(s.time, stamp)
            if n < 2 or s.time[n - 1] != stamp or s.value[n - 1] <= 0:
                break
            aligned[i] = Curve(s.time[:n], s.value[:n], s.time[:n])
        else:
            yield (now - stamp) / HOUR, tuple(aligned)


def prefix_price(history, task, series, j):
    # 先前截面单独计算，不把本次的新测量或已经平滑过的报价递归带回去。
    stamp = series[j].time[-1]
    earlier = {key: task[key] for key in ("start_at", "end_at", "event_type")}
    earlier.update(
        issued_at=stamp, input_cutoff_at=stamp, horizon_hours=(task["end_at"] - stamp) / HOUR
    )
    engine = Stable(history, earlier)
    if engine.missing:
        raise ValueError("缺失先例时不能利用之前的低价")
    upper = matched_tier(engine, history, earlier, series, j)
    basic = adjustment(engine, series, j, upper)
    step = interval(engine, j) if engine.jump else 0.0
    current = visible_opening(engine, series, j, basic)
    steady = settle(engine, series, j, current, upper, step)
    return coverage_guard(engine, series, j, basic, initial(engine, series, j, steady))


def time_limit(current, level, left, elapsed, before, seen):
    # 已追平过去的保护分时，旧判断失效。超过预期一倍的涨幅也会完全放开上限。
    if level >= before or before >= current:
        return current
    fraction = elapsed / (elapsed + left)
    expected = (before - seen) * fraction
    extra = max(0.0, level - seen - expected) / max(1.0, expected)
    weight = min(1.0, max(fraction * fraction, extra))
    return max(level, before + (current - before) * weight)


def reserve_pair(engine, series, front, tail):
    # 历史缺少两期及以上时，采样错位可能同时改变中段的可比涨幅和末次冲刺强度。
    if engine.missing < 2 or not engine.regular or len(engine.peers) < 8:
        return front, tail
    at, aligned = measurement_view(series, 2)
    if at is None:
        return front, tail
    left = (engine.end - aligned[2].time[-1]) / HOUR
    broad = min(1.0, (left / 72) ** 2) / (len(engine.peers) * sqrt(engine.count))
    # 末六小时逐渐恢复半个常用采样周期的预留，最高不超过待涨分的一半。
    closing = min(0.5, 0.25 / left) * max(0.0, 1 - left / 6)
    front += (front - aligned[2].value[-1]) * max(broad, closing)
    tail += (tail - series[3].value[-1]) * closing
    if not (isfinite(front) and isfinite(tail)):
        raise ValueError("后两档保护报价异常")
    return front, tail


def missing_reserve(engine, series, values):
    values[2], values[3] = reserve_pair(engine, series, values[2], values[3])
    if not all(isfinite(v) for v in values):
        raise ValueError("缺口保护报价异常")


def with_history(engine, task, series, j, current, fresh, prefix):
    now = series[j].time[-1]
    left = (engine.end - now) / HOUR
    for elapsed, cut in previous_panels(engine, series, j):
        # 本场内的不可变、同步前缀由档位与最后一笔测量唯一确定。
        key = (j, cut[j].time[-1])
        if key not in prefix:
            prefix[key] = prefix_price(engine.past, task, cut, j)
        before = prefix[key]
        cap = time_limit(current, series[j].value[-1], left, elapsed, before, cut[j].value[-1])
        fresh = min(fresh, cap)
    return fresh


class Forecaster:
    """只服务于同一场活动、同一份历史的可见前缀。"""

    def __init__(self, events):
        self.events = events
        self.cache = {}

    def raw_panel(self, panel):
        history, by, series = authorized(self, panel)
        task = by[2000]
        engine = Stable(history, task)
        flags = field(history, series, task) if engine.missing else None
        values = []
        for j, tier in enumerate(TIERS):
            upper = matched_tier(engine, history, by[tier], series, j)
            price = adjustment(engine, series, j, upper)
            prior = (
                one_tier(series, j, by[tier], history, flags)
                if engine.missing and j != 1
                else price
            )
            base = estimate(engine, j, series, upper, price, prior)
            step = interval(engine, j) if engine.jump and j in (1, 2) else 0.0
            current = visible_opening(engine, series, j, base)
            steady = settle(engine, series, j, current, upper, step)
            candidate = initial(engine, series, j, steady)
            local = coverage_guard(engine, series, j, base, candidate)
            limited = refine_opening(engine, series, j, local)
            if j in (1, 2):
                limited = with_history(
                    engine, by[tier], series, j, local, limited, self.cache.setdefault("prefix", {})
                )
            if not isfinite(limited) or not series[j].value[-1] <= limited <= local:
                raise ValueError("历史参考报价异常")
            values.append(limited)
        missing_reserve(engine, series, values)
        return values
