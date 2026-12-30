"""以往期分阶段残差校正预测，抑制同一速度信号带来的重复下调。"""

from math import ceil, floor, isfinite, sqrt
from statistics import median

from .alignment import authorized
from .calibration import UNIT, present, unit
from .curves import HOUR, channels
from .protection import Stable, enough_samples
from .trend import confirmed


def percentile(values, fraction):
    ordered = sorted(values)
    pos = (len(ordered) - 1) * fraction
    left, right = floor(pos), ceil(pos)
    return ordered[left] + (ordered[right] - ordered[left]) * (pos - left)


def controls(choices, j):
    tier = "1000" if j == 1 else "1500"
    levels = []
    for k in range(4 if j == 1 else 8):
        points = []
        for entry in choices.values():
            if tier not in entry or k >= len(entry[tier]):
                continue
            value = entry[tier][k]
            if value is not None:
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not isfinite(value)
                ):
                    raise ValueError("先例的阶段摘要无效")
                points.append(value)
        n = len(points)
        if n < 2:
            change = 0.0
        elif j == 1:
            change = min(points)
        elif k < 4:
            change = median(points) / 4.0
        else:
            spread = percentile(points, 0.75) - percentile(points, 0.25)
            change = median(points) - spread / sqrt(n)
        levels.append(max(0.0, change))
    return levels


def linear(values, grid, time):
    out = values[0]
    for x, y, old, new in zip(grid, grid[1:], values, values[1:]):
        out += (new - old) * unit((time - x) / (y - x))
    return max(0.0, out)


def schedule(j, levels, age, left, gain):
    # 按实际可见的最新测量过渡，避免在发布整点跳变。
    share = unit((96.0 - left) / 23.0)
    early = linear(levels[:4], (5.0, 16.0, 36.0, 72.0), age)
    late = 0.0
    if j == 2:
        late = linear(levels[4:], (60.0, 36.0, 15.0, 3.0), left) * gain
    return (1.0 - share) * early, share * late


def comparable(engine, series, j, age, left, gain):
    if not engine.regular or age >= 96.0 or left <= 72.0 or gain <= 0.0:
        return 0.0
    now = [s.value[-1] if k in (0, j, 3) else None for k, s in enumerate(series)]
    if min(now[k] for k in (0, j, 3)) <= 0:
        return 0.0
    elapsed = series[j].time[-1] - engine.start
    changes = []
    # 前 1500 只比较相同星期和钟点开赛的普通先例。其全部输入来自本档、前 500 及前 2000。
    period = (24 if j == 1 else 168) * HOUR
    for past in engine.peers:
        if (engine.start - past.start) % period:
            continue
        clock = past.start + elapsed
        values = {}
        remain = 0.0
        for k in (0, j, 3):
            curve = past.series[k]
            ix = curve.at(clock + 60000)
            if ix < 0 or abs(curve.time[ix] - clock) > 60000 or curve.value[ix] <= 0:
                break
            values[k] = curve.value[ix]
            if k == j:
                remain = past.end - curve.time[ix]
        if len(values) != 3 or remain < 24 * HOUR:
            continue
        amount = now[j] * max(0.0, past.terminal[j] / values[j] - 1.0) * (left * HOUR / remain)
        if j == 1:
            factor = max(1.0, (now[0] / now[3]) / (values[0] / values[3]))
        else:
            factor = sqrt((now[0] / now[j]) / (values[0] / values[j]))
        changes.append(amount * factor)
    if len(changes) < 2:
        return 0.0
    typical = median(changes) if j == 1 else percentile(changes, 0.75)
    reduction = max(0.0, gain - typical) / (3.0 if j == 1 else 1.0)
    weight = unit((left - 72.0) / 24.0) * unit((96.0 - age) / 24.0)
    return weight * min(gain / 5.0, reduction)


def apply_profiles(worker, panel, report, choices):
    history, by, series = authorized(worker, panel)
    engine = Stable(history, by[2000])
    original = report["confirmed"]["ordered"]
    values, eligible_tiers = list(original), set()
    for j in (1, 2):
        t = series[j].time[-1]
        age, left = (t - engine.start) / HOUR, (engine.end - t) / HOUR
        gain = max(0.0, original[j] - series[j].value[-1])
        eligible = report["receipt"][j] in ("direct", "trajectory") and all(
            enough_samples(history, k) for k in channels(j)
        )
        if eligible:
            eligible_tiers.add(j)
            levels = controls(choices, j)
            credit, late = schedule(j, levels, age, left, gain)
            match = comparable(engine, series, j, age, left, gain)
            # 前段同期比较和往期偏差可能描述同一项高估，因此只取较大的一项。
            values[j] -= min(gain / 5.0, max(credit, match) + late)
    final = present(values)
    if not all(
        isfinite(v) and x <= v <= y
        for x, v, y in zip(report["observed"], final["ordered"], original)
    ):
        raise ValueError("阶段调整超出报价范围")
    return dict(report, seasonal=final), eligible_tiers


def supported(age, requested, earlier):
    # 开场时，同一个速度变化可能同时反映在放缓判断和往期偏差里。
    # 逐步增加对先例的信任，从满 24 小时到满 36 小时逐步解除对重叠部分的扣除。
    confidence = unit((age - 3.0) / 5.0)
    overlap = unit((36.0 - age) / 12.0)
    return max(0.0, confidence * requested - overlap * max(0.0, earlier))


def guard_opening(report, start):
    before = report["confirmed"]["ordered"]
    trial = report["seasonal"]["ordered"]
    values = list(trial)
    for j in (1, 2):
        age = (report["sampled_at"][j] - start) / HOUR
        request = before[j] - trial[j]
        earlier = report["sparse"]["ordered"][j] - report["opening_price"]["ordered"][j]
        take = supported(age, request, earlier)
        if take < request:
            values[j] = before[j] - take
    out = present(values)
    if not all(isfinite(x) and a <= x <= y for a, x, y in zip(trial, out["ordered"], before)):
        raise ValueError("首日保护超出前后两版范围")
    return dict(report, guarded=out)


def evidence(choices, kind, j):
    # 仅接受本次开赛前已经可用的同站历史摘要。
    prior, local = 0, []
    for item in choices.values():
        row = item.get("closing")
        if not row:
            continue
        count = row["n"]
        if type(count) is not int or count < 0:
            raise ValueError("末段样本数量不合法")
        if count < 3:
            continue
        prior += 1
        if j == 2 and row["kind"] == kind:
            value = row["q75_1500"]
            if type(value) not in (int, float) or not isfinite(value):
                raise ValueError("同类先例的偏差摘要不合法")
            local.append(value)
    return prior, local


def closing_discount(j, gain, hours, span, previous_count, peers):
    # 逐步过渡到末三天，并随实时分数追上预测线而收敛。前千不借用前 1500 的残差。
    weight = unit((96.0 - hours) / 24.0) * unit((span - 12.0) / 12.0)
    if j == 1:
        points = 0.75 * min(UNIT, gain / 100.0) / (1.0 + previous_count)
    else:
        # 两个半万分的先验与每场一票的同类统计进行收缩，最多取其中一半。
        n = len(peers)
        center = (UNIT + (median(peers) * n if n else 0.0)) / (2.0 + n)
        points = 0.5 * max(0.0, min(1.5 * UNIT, center))
    return min(0.25 * gain, weight * points)


def apply_closing(worker, panel, report, choices, eligible_tiers):
    history, by, seq = authorized(worker, panel)
    engine = Stable(history, by[2000])
    current = report["guarded"]["ordered"]
    values = list(current)
    for j in (1, 2):
        own = seq[j]
        left = (engine.end - own.time[-1]) / HOUR
        span = (own.time[-1] - own.time[0]) / HOUR
        prior, peers = evidence(choices, engine.kind, j)
        take = 0.0
        if j in eligible_tiers and left < 96.0 and span > 12.0:
            take = closing_discount(j, current[j] - own.value[-1], left, span, prior, peers)
        values[j] -= take
    out = present(values)
    if not all(
        isfinite(v) and low <= v <= high
        for v, low, high in zip(out["ordered"], report["observed"], current)
    ):
        raise ValueError("末段调整超过可释放范围")
    return dict(report, baseline=out)


def predict(worker, panel, memory, choices):
    report = confirmed(worker, panel, memory)
    report, eligible = apply_profiles(worker, panel, report, choices)
    report = guard_opening(report, panel["tasks"][0]["start_at"])
    return apply_closing(worker, panel, report, choices, eligible)
