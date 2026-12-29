"""按开赛顺序构建站内校正。每场的预测全部结束后才汇总该场残差。"""

from dataclasses import dataclass, field
from statistics import median

from .calibration import Memory
from .curves import HOUR, completed
from .inputs import SOURCES, Unavailable, panel_at, schedule
from .protection import Forecaster
from .stages import percentile, predict

# 最初十场仅提供曲线先例，以后每一场结算后再增加一份偏差摘要。
WARMUP = 10


@dataclass
class History:
    source: str
    events: dict = field(default_factory=dict)
    profiles: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.source not in SOURCES:
            raise ValueError("不支持的档线来源")

    def check_target(self, event):
        schedule(event)
        if event.get("source", self.source) != self.source:
            raise ValueError("活动与校正历史来自不同站点")
        if event["event_id"] in self.events:
            raise ValueError("目标活动已在校正历史中")
        start = event["start_at"]
        if any(p.end >= start or p.available > start for p in self.events.values()):
            raise ValueError("历史场次交叠或在本期开赛时仍未全部发布")

    def parameters(self):
        votes = [p["medians"] for p in self.profiles.values() if p["medians"]]
        typical = [max(0.0, median(col)) for col in zip(*votes)] if votes else [0.0, 0.0]
        memory = Memory(len(self.events) if self.profiles else 0, *typical)
        choices = {key: value["stages"] for key, value in self.profiles.items()}
        return memory, choices

    def append(self, event, now_ms, cached=None):
        self.check_target(event)
        past = completed(event)
        if past.available > now_ms:
            raise ValueError("历史曲线或结算尚未发布")
        key = event["event_id"]
        if len(self.events) >= WARMUP:
            # 拟合时看不到本场终线。即使校正失败也不将这场加入后续历史。
            summary = cached if cached is not None else summarize(self, event, past)
            self.profiles[key] = summary
        self.events[key] = past


def stage(age, left):
    # 收尾阶段优先，避免较短活动在同一时刻进入两组。
    if left <= 72:
        return 7 if left <= 6 else 6 if left <= 24 else 5 if left <= 48 else 4
    return 0 if age <= 8 else 1 if age <= 24 else 2 if age <= 48 else 3


def replay(history, event):
    """按前 2000 的每个实际发布时间回放一次，前千的更新频率不决定抽样间隔。"""
    worker = Forecaster(history.events)
    memory, choices = history.parameters()
    rows = event["tiers"]
    stamps = sorted(
        {p.get("available_at", p["time"]) for p in rows["2000"]["points"] if not p.get("isFinal")}
    )
    # 无迟报时同一时刻的旧前缀是唯一的。补发数据可改变过去的曲线，此时逐报清空。
    direct = all(
        p["time"] == p.get("available_at", p["time"])
        for tier in rows.values()
        for p in tier["points"]
    )
    for at in stamps:
        if at >= event["end_at"] or at < event["start_at"] + 3 * HOUR:
            continue
        try:
            panel = panel_at(event, at, history.events)
        except Unavailable:
            yield at, None
            continue
        if not direct:
            worker.cache.clear()
        yield at, predict(worker, panel, memory, choices)


def summarize(history, event, past):
    samples, missing = [], 0
    for at, report in replay(history, event):
        if report is None:
            missing += 1
            continue
        k = stage((at - past.start) / HOUR, (past.end - at) / HOUR)
        samples.append(
            (
                k,
                report["observed"],
                report["reference"]["ordered"],
                report["confirmed"]["ordered"],
                report["guarded"]["ordered"][2],
            )
        )
    # 同一期内的多条观测先合成一票，缺少收尾读数的场次不参与收尾统计。
    y = past.terminal
    late = [sample for sample in samples if sample[0] >= 4]
    typical = [median(row[2][j] - y[j] for row in late) for j in (1, 2)] if late else None
    stages = {}
    for j, tier, count, q in ((1, "1000", 4, 0.5), (2, "1500", 8, 0.25)):
        buckets = [[] for _ in range(count)]
        for k, seen, _, prices, _ in samples:
            if k < count:
                diff = prices[j] - y[j]
                if k >= 4:
                    diff /= max(1.0, prices[j] - seen[j])
                buckets[k].append(diff)
        stages[tier] = [percentile(bucket, q) if len(bucket) >= 3 else None for bucket in buckets]
    q75 = percentile([row[-1] - y[2] for row in late], 0.75) if len(late) >= 3 else None
    stages["closing"] = dict(kind=past.kind, n=len(late), q75_1500=q75)
    return dict(medians=typical, stages=stages, samples=len(samples), missing=missing)
