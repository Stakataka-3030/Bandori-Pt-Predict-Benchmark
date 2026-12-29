"""按活动开始后的累积进度、涨速、采样密度与发布延迟调整估计。"""

from math import isfinite, sqrt
from statistics import median

from .alignment import authorized
from .calibration import UNIT, at_measurement, present, unit
from .competition import snapshot
from .curves import HOUR, channels
from .protection import Stable, enough_samples, usable
from .window import adjust_window


def early_price(value, observed, width, age, left, count):
    if age >= 48.0 or left <= 72.0 or age <= 0.0 or observed <= 0.0:
        return value
    # 当开场均速已经明显超过预计全程均速时，部分收回早期预留。上限取三分之一。
    excess = min(1.0 / 3.0, max(0.0, 1.0 - value * age / (observed * (age + left))))
    confidence = unit(3.0 - width) * unit((48.0 - age) / 24.0) * unit((left - 72.0) / 24.0)
    deduction = (value - observed) * excess * confidence / sqrt(max(1.0, age) * max(1, count))
    return max(observed, value - deduction)


def apply_early(old, worker, panel):
    history, by, series = authorized(worker, panel)
    task = by[2000]
    engine = Stable(history, task)
    estimates = list(old["window"]["ordered"])
    before = list(estimates)
    if engine.regular and len(engine.peers) >= 8 and not old["sensitivity"]["shift_ms"]:
        for j in (1, 2):
            if not usable(series, j):
                continue
            stamp = series[j].time[-1]
            age = (stamp - engine.start) / HOUR
            left = (engine.end - stamp) / HOUR
            width = series[0].value[-1] / series[3].value[-1]
            estimates[j] = early_price(
                before[j], series[j].value[-1], width, age, left, engine.count
            )
    output = present(estimates)
    # 一律重新检查名次顺序。不把前千降幅带给前 1500。
    if any(p < t or p > b for p, t, b in zip(output["ordered"], old["observed"], before)):
        raise ValueError("早段校正越界")
    return output


def early(worker, panel, memory, bounds, archive):
    result = adjust_window(worker, panel, memory, bounds, archive)
    result["early_price"] = apply_early(result, worker, panel)
    return result


def adjustment(j, current, base, original, s, missing, bounds, synchronized, aligned, noise):
    if s is None:
        return 0.0
    # 历史时钟不稳且实际观测不足六小时时，只收回时钟补偿后的一部分下调。
    protection = max(0.0, base - current) * noise * unit(1.0 - s.span / 6.0)
    if (
        not synchronized
        or not s.regular
        or s.ordinary < 8
        or missing >= 2
        or aligned
        or noise > 0.0
        or s.skew > 0.0
    ):
        return protection
    weight = (
        unit(s.span / 24.0)
        * unit((120.0 - s.left) / 48.0)
        * unit((s.age - 24.0) / 24.0)
        / (1.0 + missing)
    )
    gain = max(0.0, current - s.observed)
    if weight <= 0.0 or gain <= 0.0:
        return protection
    if j == 1:
        if len(bounds) != 2:
            return protection
        low, high = bounds
        # 双日和单日均速都放慢后，仍受过去十二小时的实际报价幅度约束。
        slow = unit(1.0 - max(s.rate24, s.rate48))
        planned = min(
            sqrt(UNIT * gain) / 4.0, gain * slow / (2.0 * sqrt(s.count)), (high - low) / 2.0
        )
        amount = max(0.0, planned - max(0.0, low - current) / 2.0)
    else:
        # 两翼越宽，越少释放已有预留。前千的观测、历史报价与校正值不参与本档计算。
        amount = min(
            gain / sqrt(s.count * max(1.0, s.age)),
            sqrt(UNIT * gain) / 2.0,
            max(0.0, original - current) / 2.0,
        )
        amount *= unit(3.0 - s.width) ** 2 * unit((s.left + 24.0) / 72.0)
    return protection - min(gain, weight * amount)


def balance_prices(report, worker, panel, bounds):
    history, by, series = authorized(worker, panel)
    engine = Stable(history, by[2000])
    before = report["early_price"]["ordered"]
    values = list(before)
    noise = report["clocks"]["noise"]
    changed = bool(report["sensitivity"]["shift_ms"])
    for j in (1, 2):
        if report["sensitivity"]["tiers"][j - 1]["mode"] == "asynchronous":
            continue
        state = at_measurement(engine, series, j)
        sync = all(series[k].time[-1] == series[j].time[-1] for k in channels(j))
        values[j] += adjustment(
            j,
            before[j],
            report["bounded"]["ordered"][j],
            report["reference"]["raw"][j],
            state,
            engine.missing,
            bounds if j == 1 else (),
            sync,
            changed,
            noise,
        )
    answer = present(values)
    if not all(isfinite(x) and x >= y for x, y in zip(answer["ordered"], report["observed"])):
        raise ValueError("分档报价异常")
    return answer


def rebalance(worker, panel, memory, archive):
    bounds = []
    report = early(worker, panel, memory, bounds, archive)
    report["balanced"] = balance_prices(report, worker, panel, bounds)
    return report


def reference(history):
    # 仅以前 2000 的采集和发布时间估计站点习惯。前千缺报不会影响前 1500 的时点选择。
    delayed = 0
    typical = []
    for past in history:
        curve = past.series[3]
        t = curve.time
        delayed += curve.published != t
        if len(t) >= 2 and t[0] > past.start and t[1] - t[0] <= HOUR:
            typical.append((t[0] - past.start, t[1] - t[0]))
    share = delayed / max(1, len(history))
    if len(typical) < 4:
        return share, None
    return share, tuple(map(median, zip(*typical)))


def opening(seq, start, j, rhythm):
    if rhythm is None:
        return None
    common = set(seq[0].time).intersection(seq[j].time, seq[3].time)
    if len(common) < 2:
        return None
    first, second = sorted(common)[:2]
    expected, step = rhythm
    if (
        first <= start
        or second > start + 6 * HOUR
        or second - first > HOUR
        or abs(first - start - expected) > 0.5 * step
        or abs(second - first - step) > 0.25 * step
    ):
        return None
    rates = []
    for k in (0, j, 3):
        curve = seq[k]
        a, b = curve.value[curve.at(first)], curve.value[curve.at(second)]
        if not 0 < a <= b:
            return None
        rates.append((1.0 - a / b) * (second - start) / (second - first))
    return rates


def early_weight(j, s, gap, rates):
    front, own, _ = rates
    if j == 1:
        return unit(2.0 - front) * unit(2.0 - gap) * unit((12.0 - s.age) / 6.0)
    return unit(2.0 - 0.5 * (front + own)) * unit(3.0 - s.width) * unit((24.0 - s.age) / 12.0)


def close_cut(current, gain, span, left, missing, earlier):
    if not earlier or left >= 24.0 or span <= 0.0:
        return 0.0
    # 本档最近低位与中位各给一半。涨幅再大也保留当前剩余涨分的一半。
    gap = 0.5 * (max(0.0, current - min(earlier)) + max(0.0, current - median(earlier)))
    factor = unit((24.0 - left) / 12.0) * unit(span / 6.0) / (1.0 + missing)
    return min(0.5 * gain, gap * factor)


def phase(j, current, baseline, s, missing, delayed, rhythm, seq, start, end, earlier):
    if s is None or s.ordinary < 8 or s.skew or missing >= 2:
        return 0.0, "insufficient"
    if delayed:
        # 历史观测迟发会改变开局涨速的解释，只恢复部分回看窗口内的降幅。
        recovery = max(0.0, baseline - current) * delayed * unit(1.0 - s.age / 24.0)
        return recovery, "publication"
    gain = max(0.0, current - s.observed)
    if s.left < 24.0:
        return -close_cut(current, gain, s.span, s.left, missing, earlier), "closing"
    if s.age >= 24.0 or not s.regular or s.left <= 72.0:
        return 0.0, "middle"
    rates = opening(seq, start, j, rhythm)
    if not rates:
        return 0.0, "cadence"
    seen = snapshot(seq, j, start, end, seq[j].time[-1])
    if seen is None:
        return 0.0, "insufficient"
    cap = gain / sqrt(max(1.0, s.age * s.count)) / (1.0 + missing)
    return -min(gain, cap * early_weight(j, s, seen.gap, rates)), "opening"


def phase_prices(report, worker, panel, archive):
    history, by, series = authorized(worker, panel)
    engine = Stable(history, by[2000])
    delayed, rhythm = reference(history)
    values = list(report["balanced"]["ordered"])
    notes = []
    for j in (1, 2):
        if (
            not usable(series, j)
            or report["clocks"]["noise"]
            or report["sensitivity"]["shift_ms"]
            or report["sensitivity"]["tiers"][j - 1]["mode"] in ("clock", "asynchronous")
        ):
            diff, why = 0.0, "timing"
        else:
            state = at_measurement(engine, series, j)
            diff, why = phase(
                j,
                values[j],
                report["window"]["ordered"][j],
                state,
                engine.missing,
                delayed,
                rhythm,
                series,
                engine.start,
                engine.end,
                archive.get(j, ()),
            )
        notes.append(dict(tier=report["tiers"][j], phase=why, change=diff))
        values[j] += diff
    result = present(values)
    if not all(isfinite(x) and x >= y for x, y in zip(result["ordered"], report["observed"])):
        raise ValueError("分时估计无效")
    return result, notes


def by_phase(worker, panel, memory):
    archive = {}
    result = rebalance(worker, panel, memory, archive)
    result["phased"], result["phases"] = phase_prices(result, worker, panel, archive)
    return result


def eligibility(report, engine, series, j):
    if (
        report["clocks"]["noise"]
        or report["sensitivity"]["shift_ms"]
        or len(engine.peers) < 8
        or engine.missing >= 2
    ):
        return "unsupported"
    relevant = [series[k] for k in channels(j)]
    if len({c.time[-1] for c in relevant}) != 1:
        return "asynchronous"
    if all(c.time == c.published for c in relevant):
        return "direct"
    return "trajectory"


def measurements(panel, curves):
    # 仅在原始发布时间、起报时点和当时可见前缀已核验后构造价格曲线。
    # 其横轴是采样时刻。没有历史签发含义，不改原始记录和本次起报时刻。
    index = {t["tier"]: t for t in panel["tasks"]}
    tasks = []
    for tier, curve in zip(sorted(index), curves):
        task = index[tier]
        if max(curve.published) > task["issued_at"]:
            raise ValueError("轨迹中包含起报后才收到的记录")
        sample = [dict(time=t, ep=v) for t, v in zip(curve.time, curve.value)]
        tasks.append(dict(task, history=sample))
    return dict(panel, tasks=tasks)


def by_arrival(worker, panel, memory):
    # 先用原始发布时间严格核验整份输入。保留按真实接收时间估算的分数。
    report = by_phase(worker, panel, memory)
    history, by, series = authorized(worker, panel)
    engine = Stable(history, by[2000])
    mode = {j: eligibility(report, engine, series, j) for j in (1, 2)}
    prices = list(report["phased"]["ordered"])
    alt = None
    if "trajectory" in mode.values():
        alt = by_phase(worker, measurements(panel, series), memory)
        if any(alt[k] != report[k] for k in ("event", "issued_at", "observed", "sampled_at")):
            raise ValueError("接收记录和轨迹的当前观测不符")
    for j in (1, 2):
        if mode[j] == "trajectory":
            prices[j] = alt["phased"]["ordered"][j]
    value = present(prices)
    if not all(isfinite(x) and x >= y for x, y in zip(value["ordered"], report["observed"])):
        raise ValueError("现时报价不符合约束")
    report["measured"] = value
    report["receipt"] = mode
    return report, alt


def sparse_cut(j, gain, age, left, count, ordinary, jump, points, skew, head_delay):
    if gain <= 0.0 or age <= 0.0 or left <= 0.0 or points >= 6:
        return 0.0
    # 上侧价格已含各档时差和先例数量的预留。按占总待涨幅的比例收回，避免按全场分数扣减。
    padding = skew * (1.0 / max(6.0, age) + 1.0 / (left + 12.0)) + 0.5 / count
    leading = max(0.0, head_delay)
    keep = leading / max(1.0, age - leading) + (0.5 / count if jump else 0.0)
    share = max(0.0, padding / (1.0 + padding) - keep)
    late = unit((72.0 - left) / 48.0) / sqrt(count * (left + 1.0))
    share += late if j == 1 else 0.5 * late
    share *= 1.0 - 0.5 * unit((8.0 - ordinary) / 4.0)
    # 过早和历史太少时不收回全部预留。前 1500 的收尾修正小一半。
    cap = 10.0 * UNIT + sqrt(UNIT * gain) * (1.0 + unit((age - 12.0) / 12.0))
    strength = unit((6.0 - points) / 4.0) * (0.5 + 0.5 * unit((age - 3.0) / 3.0))
    return min(cap, gain * min(0.5, share)) * strength


def sparse(j, report, engine, series):
    used = [series[k] for k in channels(j)]
    times = [z.time[-1] for z in used]
    own = series[j].time[-1]
    return sparse_cut(
        j,
        report["measured"]["ordered"][j] - series[j].value[-1],
        (own - engine.start) / HOUR,
        (engine.end - own) / HOUR,
        engine.count,
        len(engine.peers),
        engine.jump,
        min(len(z.time) for z in used),
        (max(times) - min(times)) / HOUR,
        (series[3].time[-1] - series[0].time[-1]) / HOUR,
    )


def retain_opening(report, j, current):
    phase = report["phases"][j - 1]
    if phase["phase"] != "opening" or phase["change"] >= 0.0:
        return current
    count = report["sensitivity"]["tiers"][j - 1]["prior_count"]
    return current + max(0.0, report["balanced"]["ordered"][j] - current) * unit(1.0 - count / 2.0)


def single_batch(panel):
    # 当先例本身稀疏时，以本次一次取齐作为单次预测的对照。只可推迟记录，不能提前。
    return dict(
        panel,
        tasks=[
            dict(t, history=[dict(p, available_at=t["issued_at"]) for p in t["history"]])
            for t in panel["tasks"]
        ],
    )


def by_density(worker, panel, memory):
    report, alternative = by_arrival(worker, panel, memory)
    history, by, series = authorized(worker, panel)
    engine = Stable(history, by[2000])
    values = list(report["measured"]["ordered"])
    single = None
    for j in (1, 2):
        before = values[j]
        mode = report["receipt"][j]
        if report["sensitivity"]["tiers"][j - 1]["mode"] == "asynchronous":
            if (
                not report["clocks"]["noise"]
                and not report["sensitivity"]["shift_ms"]
                and engine.missing < 2
            ):
                values[j] -= sparse(j, report, engine, series)
        elif mode in ("direct", "trajectory"):
            if not all(enough_samples(history, k) for k in channels(j)):
                if mode == "direct":
                    if single is None:
                        single = by_phase(worker, single_batch(panel), memory)
                    values[j] = single["phased"]["ordered"][j]
                else:
                    values[j] = report["phased"]["ordered"][j]
            else:
                selected = alternative if mode == "trajectory" else report
                values[j] = retain_opening(selected, j, before)
    result = present(values)
    if not all(isfinite(z) and z >= v for z, v in zip(result["ordered"], report["observed"])):
        raise ValueError("按采样密度校正后的数值有误")
    report["sparse"] = result
    return report
