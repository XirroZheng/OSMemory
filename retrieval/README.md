# L4 · 历史运行证据检索

`search(reader, query)` 返回完整历史片段列表。`search_report(reader, query)` 返回轻量命中和筛选统计。两者共用同一轮次读取、匹配和排序逻辑，最多返回 `top_k` 条，支持空结果。所有参数使用 L2 读数里的正式 ID。L4 只使用 L3 的 `MemoryReader` 和共享的数据模型，不自行采集、存储或解释参数含义。

## 按负载筛选调优历史

[tuning.py](tuning.py) 直接处理 `MemoryReader.trials` 返回的实测记录。调用方定义配置标识、应有的重复编号、性能排序规则和源负载的优先顺序。

- `aggregate` 要求同一配置编号在各负载上对应同一份参数。按负载和配置聚合，每项指标取中位数，保留原始试验引用。缺失或重复的测量会报错。
- `select` 要求从输入中排除目标负载。每个源返回一个 `SourceSelection`，其中 `winner` 是本源冠军配置键，`rows` 按配置键保存所选证据。默认按各源排名选取最多 `limit` 条。设 `strategy="cross"` 时先保留各源第一名，再按给定顺序查找其他源第一名在当前源的成绩。跳过重复和未测配置，空位按当前源排名补足。不会用一个源的数值填充另一个源。
- `strategy="common"` 取所有源均测过、在所有源上均非第一的配置，按最差名次、名次和、配置编号升序排列。保留各源冠军，剩余位置在各源展示相同配置的本源成绩。符合条件的配置数不足时抛出异常，避免改变对照含义。
- [Redis 实验](../experiment/redis/README.md)固定每源两行检验筛选策略。初始参照、相似度、约束和菜单由实验程序提供，L4 不读取目标网格。

## 与上下层的约定

| 调用方向 | 传入 | 返回或责任 |
| --- | --- | --- |
| 上层调用 L4 | 只读的 `MemoryReader` 和结构化 `Query` | 有序候选列表，包含原始证据、快照引用、覆盖情况和排序依据 |
| L4 调用 L3 | 正式参数 ID、目标、时间范围、入选快照 ID | L3 读取并校验归档，报告缺测，执行读数比较，按需还原历史上下文 |
| L5 和外部模型使用检索结果 | 调用方的问题和候选证据 | L5 负责工具协议、请求转换、授权及受控操作。由外部模型解释证据、提出诊断与建议 |

已知快照 ID 或查询时刻时，上层可直接调用 L3。L4 不提供协议服务，不持久化派生结论，也不保存对话或行动记录。

## 调用关系

```text
search_report(reader, query) / search(reader, query)
  ├─ MemoryReader.get_frame          可选的历史参考轮
  ├─ MemoryReader.iter_frames        按时间分批读取一个目标的观测与缺测
  ├─ episode.episodes                组织单轮状态或相邻成功观测对
  │    └─ MemoryReader.compare_observations
  ├─ ranking.top_k                   筛选并保留排序靠前的 K 条
  ├─ report.evidence                 轻量报告仅保留命中引用与排序依据
  └─ MemoryReader.contexts_for_frames  完整检索按需批量还原入选端点
```

`query.py` 定义请求，`engine.py` 串联流程。检索过程中只保留当前批次、组装片段所需的前一轮成功证据和 Top-K 候选。两种检索都逐轮校验所选读数。轻量报告降低的是返回量和候选占用的内存，增大查询窗口仍会增加读取成本。

## 检索状态

下面的 `root` 是现有归档根目录，`current` 是调用方已有的 `model.Context`。示例从这份 Context 读取目标身份。请将实验名换成归档中的实验。

```python
from memory import MemoryReader
from retrieval import Change, Query, search

reader = MemoryReader(root)
quota = "linux.cgroup.cpu.max"
stats = "linux.cgroup.cpu.stat"
target = next(r["target"] for r in current["records"] if r["parameter_id"] == quota)
stream = dict(experiment="trial", host_id=target["host_id"], boot_id=target["boot_id"],
              scope=target["scope"], instance_id=target["instance_id"])

states = search(reader, Query(
    **stream, parameter_ids=(quota, stats), reference=current, top_k=5,
))
for hit in states:
    print(hit["frame"]["snapshot_id"], hit["ranking"])
```

每个结果的 `frame.fields` 只包含本轮请求的字段。每个字段保留状态、原始 `observation` 和归档引用 `provenance`。L4 不把历史旧值当作该轮成功观测。

## 检索变化

```python
hits = search(reader, Query(
    **stream, parameter_ids=(quota, stats),
    change=Change(quota, before_value="200000 100000", after_value="100000 100000"),
    allow_gaps=True, max_gap_seconds=600, include_context=True, top_k=5,
))
for hit in hits:
    print(hit["before"]["snapshot_id"], hit["after"]["snapshot_id"],
          hit["elapsed_seconds"], hit["gap_statuses"])
```

`Change(quota)` 可检索任意前后值不同的片段。只比较同一启动周期、同一实例内相邻的成功读数，要求来源、单位和值类型一致，且观测时间严格递增。每次成功读取都会推进起点。历史值按 A、B、C 出现时，检索 A 到 C 不会绕过 B。

`before`、`after` 是两个端点的当轮证据。`intervening_rounds` 是端点之间当前归档中保留的轮数，`gap_statuses` 按目标参数的缺测和错误状态计数。零轮间隔也不能证明期间从未发生其他变化。观测差异无法确定具体修改时间、操作者、原因或性能收益。

## 筛选和排序

- 每次指定一个实验、主机、作用域和实例。`boot_id` 可选，不跨启动周期拼接变化。`since` 包含起点，`until` 排除终点，按快照完成时间筛选。两个变化端点都必须在窗口内。
- `parameter_ids` 选择要看的字段。`values` 是必须满足的原始值条件，应用于单轮状态或变化后的端点。例如 `values={quota: "100000 100000"}`。这些条件和变化参数的 ID 自动加入选择范围。
- `reference` 用同主机、同启动、同实例的成功读数做相关性排序。只给参考 Context 而未指定任何 ID 时，自动使用其中该目标成功读取的参数。`reference_snapshot_id` 可直接指定同实验的历史参考快照，须同时选定参数。两种参考方式互斥。参考轮完成时间和显式 `until` 取较早者作为排他上限，参考自身及之后的快照不参与排序。至少需要一个来源和类型可比的字段。数值、文本和复合内容均按原始值比较，不进行单位换算或语义推断。
- `required_ids` 指定必须成功读取的参数，在变化检索中要求两端都成功。它们自动加入所选字段。`min_matches` 限制与参考值完全相同的最少字段数，变化检索取后端点。默认值 0 仍要求至少一个参考字段可比。正数必须配合参考使用。
- `min_coverage` 为选中字段成功读取的最低比例，取值 0 至 1。没有任何成功读数的状态不会入选。变化查询取两个端点中较低的比例。`allow_gaps=False` 排除存在中间轮次的变化，`max_gap_seconds` 限制端点观测时间差。
- 排序依次优先考虑参考值相同的字段数、可比字段数、成功覆盖率、较少的中间轮次、较短的变化时间跨度、较新的端点。最后按快照 ID 打破平局。`ranking` 返回匹配字段、可比字段、覆盖率和端点身份。
- 完整检索的 `include_context=True` 将入选端点一次交给 L3 批量还原，按快照 ID 附加 `context`。L3 还原的 `last_success` 可能早于查询窗口，可查看其 `age_seconds` 和原快照引用。这些补充证据不参与筛选和排序。

## 先取报告，再展开证据

`search_report` 不展开历史 Context，即便 Query 启用了 `include_context`。它在排序前把候选压缩为引用和排序依据，不返回原始值、文件路径、来源定位符或跳过原因原文。L5 仍需对目标和字段授权并限制返回大小。

```python
from retrieval import search_report

# reader、stream、quota、stats 沿用上文。reference_id 由调用方选定。
query = Query(
    **stream, parameter_ids=(quota, stats),
    reference_snapshot_id=reference_id, required_ids=(quota,),
    min_matches=1, top_k=3,
)
report = search_report(reader, query)
for hit in report["hits"]:
    endpoint = hit["frame"]
    target = dict(report["target"], boot_id=endpoint["boot_id"])
    frame = reader.get_frame(endpoint["snapshot_id"], [quota], **target)
    print(frame["fields"][quota]["status"], hit["ranking"]["matched_ids"])
```

状态命中使用 `frame`，变化命中使用 `before` 和 `after`。每个端点都提供快照 ID、完成时间和启动 ID。重读时若归档已被淘汰或校验失败，应报告证据不可用，不能退回当前值或其他快照。

| 报告字段 | 含义 |
| --- | --- |
| `target`、`parameter_ids`、`since`、`until` | 实际查询范围，包含自动加入的字段及参考轮限定 |
| `reference_snapshot_id`、`reference_ids` | 可选历史参考 ID 及真正有成功参考值的字段 |
| `stats.rounds`、`stats.field_statuses` | 扫描的轮数，以及逐轮逐字段的读取和缺测状态计数 |
| `stats.pair_statuses` | 变化检索中相邻成功观测对的比较结果，包括时间不递增 |
| `stats.excluded` | 每个候选只计入首个未满足的条件，缺必需字段、不可比、匹配数不足等分别计数 |
| `stats.eligible`、`stats.returned`、`stats.has_more` | 通过全部筛选的数量、实际返回数量、是否有排在 Top-K 以外的候选 |

`rounds=0` 表示查询范围内没有完成的快照。`rounds>0` 时应检查读数覆盖、可比观测对和排除原因。空命中不代表系统状态始终没有发生变化。
