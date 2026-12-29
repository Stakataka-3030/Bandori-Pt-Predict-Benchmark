"""在仓库根目录运行 python -m examples.local_app.cn_daily --help。"""

import argparse
import json
from pathlib import Path

from .daily import forecast
from .inputs import SOURCES
from .state import load, read_json


def main():
    parser = argparse.ArgumentParser(description="准备国服同站历史，在本机预测当前档线")
    parser.add_argument("action", choices=("prepare", "predict"))
    parser.add_argument("--directory", required=True, type=Path, help="存放同站参考活动的本地目录")
    parser.add_argument("--source", required=True, choices=SOURCES)
    parser.add_argument("--input", type=Path, help="正在进行的活动和起报毫秒时间")
    args = parser.parse_args()
    if (args.action == "predict") != bool(args.input):
        parser.error("仅 predict 需要 --input")
    try:
        history, digest = load(args.directory, args.source, prepare=args.action == "prepare")
        if args.action == "prepare":
            result = dict(
                source=args.source,
                history_count=len(history.events),
                profiles=len(history.profiles),
                samples=sum(p["samples"] for p in history.profiles.values()),
                missing=sum(p["missing"] for p in history.profiles.values()),
            )
        else:
            payload = read_json(args.input)
            if payload["source"] != args.source:
                raise ValueError("目标站点与历史来源不一致")
            result = forecast(history, payload["event"], payload["issued_at"])
        print(json.dumps(dict(result, state_sha256=digest), ensure_ascii=False, allow_nan=False))
    except (
        OSError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        ArithmeticError,
    ) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
