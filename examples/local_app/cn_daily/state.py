"""只保存站内校正摘要和输入指纹。预测时从用户自己的本地文件读取历史曲线。"""

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

from .history import WARMUP, History
from .inputs import SOURCES

SCHEMA = "tsukushi-cn-daily-v1"


def fingerprint(value):
    encoded = json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def paths(directory, source):
    if source not in SOURCES:
        raise ValueError("未知的档线来源")
    root = Path(directory)
    return root / f"{source}.json", root / f"{source}.profiles.json"


def available_sources(directory):
    if directory is None:
        return []
    return [source for source in SOURCES if all(p.is_file() for p in paths(directory, source))]


def read_json(path):
    def invalid(number):
        raise ValueError(f"不能使用非有限数值 {number}")

    with path.open(encoding="utf-8-sig") as stream:
        obj = json.load(stream, parse_constant=invalid)
    if not isinstance(obj, dict):
        raise ValueError("需要 JSON 对象")
    return obj


def read_events(path, source):
    bundle = read_json(path)
    if bundle.get("source") != source:
        raise ValueError("历史数据与指定站点不符")
    rows = bundle["reference_events"]
    if not isinstance(rows, list) or len(rows) < WARMUP:
        raise ValueError(f"至少需要 {WARMUP} 场已结束的同站历史")
    if any(row.get("source", source) != source for row in rows):
        raise ValueError("历史数据不能混用不同站点")
    return sorted(rows, key=lambda e: e["start_at"])


def read_cache(path, source):
    cached = read_json(path)
    checksum = cached.pop("sha256", None)
    if (
        cached.get("schema") != SCHEMA
        or cached.get("source") != source
        or fingerprint(cached) != checksum
        or not isinstance(cached.get("records"), list)
    ):
        raise ValueError("CN Daily 校正摘要校验失败，未修改原文件")
    return cached["records"]


def save_cache(target, data):
    # 写完并刷新临时文件后再替换。计算、序列化或落盘失败时保留先前的有效档案。
    output = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=target.parent, delete=False
    )
    tmp = Path(output.name)
    try:
        with output as stream:
            json.dump(data, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def load(directory, source, *, prepare=False, now_ms=None):
    """追加完整场次时复用相同的历史前缀，不接受改写或缩短的旧清单。"""
    raw, target = paths(directory, source)
    if not raw.is_file() or not (prepare or target.is_file()):
        raise ValueError("请先为所选来源准备 CN Daily 本地历史和校正摘要")
    if now_ms is None:
        now_ms = time.time_ns() // 1_000_000
    try:
        rows = read_events(raw, source)
        previous = read_cache(target, source) if target.exists() else []
        if len(previous) > len(rows) or (not prepare and len(previous) != len(rows)):
            raise ValueError("历史清单长度变化，需先核实并重新准备校正摘要")
        history = History(source)
        records = []
        for i, event in enumerate(rows):
            digest = fingerprint(event)
            profile = None
            if i < len(previous):
                record = previous[i]
                if record["input_sha256"] != digest or record["event_id"] != event["event_id"]:
                    raise ValueError("历史前缀已更改，请在新目录重建校正摘要")
                profile = record["profile"]
                if (i >= WARMUP) != isinstance(profile, dict):
                    raise ValueError("校正摘要与历史场次不符")
            history.append(event, now_ms, profile)
            key = event["event_id"]
            records.append(
                dict(event_id=key, input_sha256=digest, profile=history.profiles.get(key))
            )
        data = dict(schema=SCHEMA, source=source, records=records)
        digest = fingerprint(data)
        if prepare and len(records) > len(previous):
            save_cache(target, dict(**data, sha256=digest))
        return history, digest
    except (KeyError, IndexError, AttributeError, TypeError, ArithmeticError) as exc:
        raise ValueError("CN Daily 历史或校正文件格式无效") from exc
