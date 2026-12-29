"""用受信任的已见开发历史逐场重跑本地应用。只报告汇总误差，不读取官方留出成绩。"""

import argparse
import json
import time
from pathlib import Path
from statistics import mean

from cn_daily.curves import HOUR, TIERS, completed
from cn_daily.history import WARMUP, History
from cn_daily.inputs import SOURCES, Unavailable, panel_at
from cn_daily.state import fingerprint, paths, read_events
from engine import predict
from export_state import fit_events

HORIZONS = (72, 48, 24)
TARGETS = (1000, 1500)
MODES = ("mashiro", "rui", "nanami")


def score(rows, mode):
    errors = [row[mode] - row["actual"] for row in rows]
    deficits = [-err for err in errors if err < 0]
    excesses = [err for err in errors if err > 0]
    differences = [
        abs(err) - abs(row["cn_daily"] - row["actual"]) for row, err in zip(rows, errors)
    ]
    return {
        "n": len(rows),
        "mae": mean(map(abs, errors)),
        "mape_percent": 100 * mean(abs(err) / row["actual"] for err, row in zip(errors, rows)),
        "within_10000": sum(abs(err) <= 10000 for err in errors),
        "under": len(deficits),
        "mean_under": mean(deficits) if deficits else None,
        "worst_under": max(deficits, default=0),
        "over": len(excesses),
        "mean_over": mean(excesses) if excesses else None,
        "cn_daily_closer": sum(d > 0 for d in differences),
        "cn_daily_worse": sum(d < 0 for d in differences),
    }


def compare(events, source):
    history = History(source)
    prior, rows, skipped = [], [], []
    now = time.time_ns() // 1_000_000
    for event in events:
        history.check_target(event)
        if len(prior) >= WARMUP:
            panels, missing = [], []
            for h in HORIZONS:
                try:
                    panel = panel_at(event, event["end_at"] - h * HOUR, history.events)
                except Unavailable as exc:
                    missing.append({"hours": h, "reason": str(exc)})
                    continue
                panels.append(dict(panel, source=source))
            if missing:
                # 只比较三次均有测量的整场。所有模型按相同规则排除，并保留缺报原因。
                skipped.append({"event_id": event["event_id"], "missing": missing})
            else:
                state = fit_events(prior, fingerprint(prior), with_topology=True)
                forecasts = []
                for panel in panels:
                    controls = {mode: predict(panel, state, mode)["control"] for mode in MODES}
                    daily = predict(panel, state, "cn_daily", cn_history=history)["cn_daily"]
                    if panel["horizon_hours"] == 24 and daily["status"] != "three_reports":
                        raise ValueError("完整三报未触发修正")
                    for tier in TARGETS:
                        j = TIERS.index(tier)
                        forecasts.append(
                            dict(
                                tier=tier,
                                hours=panel["horizon_hours"],
                                **{mode: values[tier] for mode, values in controls.items()},
                                baseline=daily["baseline"][j],
                                cn_daily=daily["ordered"][j],
                            )
                        )
                # 在该场所有模式和时点完成之后取终线，不能带入当期预测输入。
                past = completed(event)
                if past.available > now:
                    raise ValueError("不能对结算未发布的场次评分")
                rows.extend(
                    dict(row, actual=past.terminal[TIERS.index(row["tier"])]) for row in forecasts
                )
        # 即使本场缺报，已确认的结算仍可作为下一场的先例。
        history.append(event, now)
        prior.append(event)
    if not rows:
        raise ValueError(f"没有三报齐全的可比场次，缺报记录 {skipped}")
    groups = {
        "all": rows,
        **{f"T{t}": [r for r in rows if r["tier"] == t] for t in TARGETS},
        **{f"{h}h": [r for r in rows if r["hours"] == h] for h in HORIZONS},
    }
    return {
        "source": source,
        "warmup": WARMUP,
        "eligible_events": len(events) - WARMUP - len(skipped),
        "skipped_events": skipped,
        "scores": {
            label: {m: score(group, m) for m in (*MODES, "baseline", "cn_daily")}
            for label, group in groups.items()
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--source", choices=SOURCES, required=True)
    args = parser.parse_args()
    path, _ = paths(args.directory, args.source)
    result = compare(read_events(path, args.source), args.source)
    print(json.dumps(result, allow_nan=False, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
