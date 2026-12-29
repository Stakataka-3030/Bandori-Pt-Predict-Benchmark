"""在模型边界核对国服活动身份，只传入起报时已发布的读数。"""

from .curves import ERA, HOUR, TIERS

SOURCES = ("bestdori", "hhwx")
FIELDS = ("server", "era", "event_id", "event_type", "start_at", "end_at")


class Unavailable(ValueError):
    """某个时点覆盖不足。不得把数据格式错误也当作缺报。"""


def schedule(event):
    if (
        event["server"] != "cn"
        or event["era"] != ERA
        or type(event["event_id"]) is not int
        or event["event_id"] <= 0
        or not isinstance(event["event_type"], str)
        or not event["event_type"]
        or type(event["start_at"]) is not int
        or type(event["end_at"]) is not int
        or not 0 < event["start_at"] < event["end_at"]
    ):
        raise ValueError("需要国服新奖励制活动及有效赛程")
    return {key: event[key] for key in FIELDS}


def panel_at(event, issued, ids):
    meta = schedule(event)
    start, end = meta["start_at"], meta["end_at"]
    if type(issued) is not int or not start < issued < end:
        raise ValueError("起报时间须为赛程内的整数毫秒")
    if issued - start < 3 * HOUR:
        raise Unavailable("活动开场未满 3 小时")
    tasks = []
    horizon = (end - issued) / HOUR
    for tier in TIERS:
        records = event["tiers"][str(tier)]["points"]
        points = []
        for p in records:
            stamp = p["time"]
            release = p.get("available_at", stamp)
            if type(stamp) is not int or type(release) is not int or release < stamp:
                raise ValueError("采样或发布时间异常")
            if p.get("isFinal") or release > issued:
                continue
            # 只复制预测所需的字段。原始档案里的终线和任何其他附加字段不进入模型。
            points.append(dict(time=stamp, ep=p["ep"], available_at=release))
        if len(points) < 2 or issued - points[-1]["time"] > 3 * HOUR:
            raise Unavailable(f"T{tier} 缺两次可见测量或末次测量已超过 3 小时")
        tasks.append(
            dict(
                **meta,
                tier=tier,
                case_id=f"cn:{meta['event_id']}:{tier}:{issued}",
                history_event_ids=list(ids),
                issued_at=issued,
                horizon_hours=horizon,
                input_cutoff_at=points[-1]["time"],
                history=points,
            )
        )
    return dict(event_id=meta["event_id"], tasks=tasks, issued_at=issued, horizon_hours=horizon)


def event_from_panel(panel):
    """适配本地应用的四档输入。遵守各档的截断时间，不复用附带的未来点。"""
    tasks = panel["tasks"]
    if len(tasks) != len(TIERS) or {t["tier"] for t in tasks} != set(TIERS):
        raise ValueError("需要不重复的四档数据")
    event = schedule(tasks[0])
    issued = tasks[0]["issued_at"]
    if panel["event_id"] != event["event_id"] or panel.get("issued_at", issued) != issued:
        raise ValueError("面板活动或起报时间不符")
    tiers = {}
    for task in tasks:
        if schedule(task) != event or task["issued_at"] != issued:
            raise ValueError("四档必须属于同一活动和起报时间")
        cutoff = task.get("input_cutoff_at", issued)
        if type(cutoff) is not int or not event["start_at"] <= cutoff <= issued:
            raise ValueError("档位截断时间异常")
        tiers[str(task["tier"])] = {"points": [p for p in task["history"] if p["time"] <= cutoff]}
    return dict(**event, tiers=tiers), issued
