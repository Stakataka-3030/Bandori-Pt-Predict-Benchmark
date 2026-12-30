# 国服点预测 CN Daily

CN Daily 是本地应用的可选实验模式，重点观察前千和前 1500。默认模式仍为 Mashiro。命令行只用 Python 3.11 及以上版本的标准库，所有命令均在仓库根目录运行。

## 用合成数据试跑

不需要联网、下载档线或导出应用种子。将以下 Python 代码在仓库根目录运行一次。它使用[测试里的合成曲线](../tests/test_cn_daily.py)创建一个新目录，目录已存在时会停止。

```python
import json
import sys
from pathlib import Path

sys.path.insert(0, "tests")
from test_cn_daily import HOUR, synthetic

root = Path("private/cn_daily-example")
root.mkdir(parents=True, exist_ok=False)
data = {"source": "hhwx", "reference_events": [synthetic(i) for i in range(11)]}
event = synthetic(11)
issued = event["end_at"] - 24 * HOUR
for series in event["tiers"].values():
    del series["label"]
    series["points"] = [p for p in series["points"] if p["time"] <= issued]
current = {"source": "hhwx", "issued_at": issued, "event": event}
(root / "hhwx.json").write_text(json.dumps(data), encoding="utf-8")
(root / "current.json").write_text(json.dumps(current), encoding="utf-8")
```

```sh
python -m examples.local_app.cn_daily prepare --directory private/cn_daily-example --source hhwx
python -m examples.local_app.cn_daily predict --directory private/cn_daily-example --source hhwx --input private/cn_daily-example/current.json
python examples/local_app/compare_cn_daily.py --directory private/cn_daily-example --source hhwx
```

预期得到 11 场历史、1 份校正摘要。预测状态为 `three_reports`。对比命令从原始历史重新拟合，按前 10 场预热，在第 11 场得到 6 笔合成结果。下文的历史回测使用另行准备的开发数据。

## 准备自己的数据

在另一个私有目录下按来源保存 `hhwx.json` 或 `bestdori.json`，推荐使用已被 Git 忽略的 `private/cn_daily/`。每份文件有 `source` 和 `reference_events` 两个字段。前者是小写来源名，后者是至少 10 场同站已结算活动的数组。当前输入单独保存，结构如上例的 `current`。时间均为 Unix 毫秒整数。

| 活动字段 | 要求 |
|---|---|
| `server`、`era` | 国服 `cn`，新奖励制 `voice500_1500` |
| `event_id`、`event_type` | 唯一的正整数编号、原始活动类型字符串 |
| `start_at`、`end_at` | 实际开场和结算时间。按开场排序，赛程不可重叠 |
| `tiers` | 对象，包含 `"500"`、`"1000"`、`"1500"`、`"2000"` 四档 |
| 每档的 `points` | 按时间严格递增的赛程内观测数组。每条有 `time` 和非递减的 `ep`，每档至少两点 |
| 历史每档的 `label` | 经核实的终线，有不早于结算的 `time` 和正数 `ep`。如带 `isFinal`，须为 `true`。不以末次普通观测推算终线 |

观测和终线有单独发布时间时请提供 `available_at`，否则代码按测量时间已公开处理。缺少发布时间的档案无法还原实际网络延迟。当前预测不读取本期 `label`，也排除标有 `isFinal` 的点。所有历史资料必须在目标场开赛时已公开。请使用获准使用的本地资料，不要提交原始数据、结算标签、校正摘要或生成的报表。

`prepare` 按开赛顺序构建同站校正，生成 `<来源>.profiles.json`。前十场只提供参考曲线，后续每场在整场回放结束后才形成自己的误差摘要。回放以各个 T2000 读数的发布时间为准，覆盖不足的时点单独计数。新增已结算场次后重新执行 `prepare`，可复用未变化的历史前缀。旧历史被修订、截短或摘要校验失败时，请先查明原因，再在新目录重建。读取时仍需要原来的历史文件。

### 接入本地页面

先在真实数据目录完成 `prepare`。保留原有应用种子和 Matplotlib 环境，启动时额外传入历史目录。

```sh
python examples/local_app/app.py --seed private/tsukushi-state.json --cn-daily private/cn_daily
```

只有配置了相应历史和摘要的来源才能选 CN Daily。页面取当前档线仍需要联网。此模式与应用原有种子和[自动学习账本](LOCAL_STATE_UPDATES.md)分开维护，不加入原有文本报文。去掉 `--cn-daily` 后重启即可隐藏入口。

## 怎样读结果

1. 单次估计从同站历史中比较剩余时长、活动进度、各档分差和涨速，再用已结束场次在相应阶段的误差校正。前 1500 不使用前千分数作上限。若档位倒序，只抬高排在前面的档位。
2. 距结算 18 至 30 小时（含边界）时，分别按当前、24 小时前、48 小时前可见的数据重算三份单次估计。前千和前 1500 各自向本档三报中位数调整。下调最多 10,000 PT，上调最多 5,000 PT，两者也受各档预估剩余增量 10% 的限制。历史相邻赛程间隔达到最短活动时长时，视为可能缺场，关闭上调。
3. 四档在起报时均需有两次可见测量，末次测量距起报不超过 3 小时，开场须满 3 小时。当前资料不足时拒绝预测。早先两报缺失时沿用单次估计（`missing_history`），窗口外同样使用单次估计（`outside_window`）。输入损坏时直接报错。
4. `baseline` 为单次估计，`raw` 为三报处理后、排序前的值，`ordered` 为排序后数值，`display` 向上取整供页面使用。数组顺序为 T500、T1000、T1500、T2000。图中连线仅连接当前分数和预测终值，不表示未来轨迹或概率区间。一小时投影另列。

## 与原版同场比较

**以下为已参与规则探索的开发数据回测。** 这些场次没有独立留出。数据源之间有重叠。结果仅描述两个档位、三个固定时刻，不能推断未来准确率或零低估。T1500 为辅助档位，这里的误差也不计入官方 PointScore。

原版取 [v0.3.20 的本地应用](https://github.com/Stakataka-3030/Bandori-Pt-Predict-Benchmark/tree/631ae380e77df373324407191974c844975bac9c/examples/local_app)。在 HHWX 国服 CN314–323 预热后，按实际开赛时间逐场重建历史和模型状态。CN324–332 共 9 场，各取结算前 72、48、24 小时的前千与前 1500，共 54 笔。各模式使用相同的站点、过往活动和起报截点，每场全部预测完成后才取终线评分。这里重跑的是算法，历史上实际发布的预测或其他用户的种子可能不同。

下面按每笔等权统计。MAE 是平均绝对误差，单位为 PT。MAPE 是每笔绝对误差除以该笔实际终线后取平均。原版取应用对外主报线，CN Daily 取 `ordered`，单次估计取 `baseline`。汇总后再四舍五入。低估按预测严格小于终线计。

| 模式 | 前千 MAE | 前 1500 MAE | 合计 MAE | MAPE | 误差 ≤ 1 万 | 低估 | 最大低估 |
|---|---:|---:|---:|---:|---:|---:|---:|
| Mashiro（原版默认） | 168,523 | 329,845 | 249,184 | 6.211% | 3/54 | 32/54 | 979,278 |
| Rui | 219,620 | 267,727 | 243,673 | 5.547% | 3/54 | 26/54 | 1,104,576 |
| Nanami | 199,173 | 339,235 | 269,204 | 6.504% | 2/54 | 24/54 | 1,008,922 |
| CN Daily 单次估计 | 8,495 | 9,907 | 9,201 | 0.336% | 32/54 | 15/54 | 13,335 |
| **CN Daily** | **7,907** | **9,317** | **8,612** | **0.308%** | **35/54** | **14/54** | **11,928** |

- 相比 Mashiro，前千、前 1500、两档合计 MAE 分别降低 **95.31%、97.18%、96.54%**。54 笔中 51 笔更接近终线，3 笔更远。
- 单独看三报修正，合计 MAE 再降 6.40%。在这里它只影响距结算 24 小时的 18 笔，MAE 从 9,009 降到 7,242 PT。11 笔改善，4 笔变差，3 笔相同。
- 前千 8/27 笔低估，低估时平均少 3,253 PT，最多少 7,469 PT。前 1500 有 6/27 笔低估，平均少 5,566 PT，最多少 11,928 PT。仅统计高估时，两档分别平均多 9,866 和 10,389 PT。

Bestdori 的本地材料中，CN327 缺少可核实终线，未纳入历史。CN328 缺 48 小时时点，CN331 缺 48 和 24 小时时点。其余 CN324、325、326、329、330、332 共 6 场 36 笔，Mashiro → CN Daily 的 MAE 为 253,869 → 21,498 PT，降低 **91.53%**。MAPE 为 5.789% → 0.592%，低估 23 → 2 笔。该站前 1500 的 MAE 达到 33,075 PT，高于 HHWX 同六场的 11,026 PT。换站时需要重新准备自己的同站历史。

### 复算与核对

```sh
python examples/local_app/compare_cn_daily.py --directory private/cn_daily --source hhwx
python examples/local_app/compare_cn_daily.py --directory private/cn_daily --source bestdori
python -m unittest discover -s tests -p test_cn_daily.py -v
```

对比命令只读本地历史文件，独立重建各模式，不读取缓存摘要。三个时点任一缺测时，整场对所有模式统一排除，原因见 `skipped_events`。已有可信结算的缺报场次仍可作为后续历史。模型报错会中断运行。输出分整体、档位、提前量汇总，不输出逐场真实终线。若历史覆盖、采样时刻或终线确认方式不同，数值也会变化。
