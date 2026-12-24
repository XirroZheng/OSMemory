# L5 · 运行记忆只读接口

L5 提供进程内的 `MemoryInterface.call(request)` 和模型工具适配器 `Tools`。宿主绑定目标、权限和读取器，L5 负责授权、分派和交付证据。网络调用、提问和会话预算放在独立的 [模型客户端](../client/README.md)。仅使用 L5 时无需模型配置。

[tuning.render_history](tuning.py) 按菜单顺序展示 L4 选中的记录，依据每个源的 `winner` 标记冠军。调用方提供负载描述和指标格式。格式函数接收该项的指标，非冠军项还会收到同源冠军的指标作为参照。重排记录不会改变冠军身份。函数返回模型可见的文本和留在本地的试验、快照引用，不新增可远程调用的工具。

[tuning.render_trials](tuning.py) 按调用方给定的顺序展示本轮已验证的观测，拒绝相同配置重复入选。在线实验宿主从共享起点和本组私有的 L3 归档取记录，交给 L5 呈现。试验与快照编号只写入审计记录。模型输出受限的菜单标签，写入 cgroup 由实验宿主核验后执行，L5 保持只读。

## 能力清单与依赖

| 调用方需要什么 | 已有支撑 | 当前边界 |
| --- | --- | --- |
| 发现可用字段、按需读取 | L2 `discover`、`read` | 按宿主允许的来源、实例和参数读取 |
| 列出版本、精确读取、查询序列 | L3 `list_snapshots`、`get_frame`、`iter_frames` | 按快照完成时间筛选，保留缺测 |
| 还原时刻、比较两端 | L3 `context_at`、`compare_observations` | 可追溯旧值和年龄，比较同一实例的观测 |
| 查找相近历史及变化 | L4 `Query`、`Change`、`search_report` | 原样保留筛选统计、命中顺序和引用 |
| 约束访问和返回量 | L5 `MemoryInterface`、`Limits` | 绑定授权范围、分页、整值省略与结构化错误 |
| 让模型发现和调用工具 | L5 `Tools.definitions`、`Tools.invoke` | 只公布可用操作，每次调用仍经过统一入口 |
| 与外部模型进行多轮交互 | [client](../client/README.md) | 宿主按 Model 接口调用模型，限制轮次、次数、时间和字节。内置适配器采用 Responses 函数调用 |
| 记录一次问答的开销和证据 ID | 客户端返回值 | 只返回本次统计，不保存会话。提供方未上报的用量记为 null |
| 自动执行调参、判断优化因果、跨硬件迁移 | 现有下层缺少受控执行、实验对照或跨环境匹配能力 | 暂不提供这些工具 |

```text
调用方 → L5 校验请求与访问范围 → L2 collection            当前事实
                             → L3 MemoryReader          已知快照或时刻
                             → L4 search_report → L3    相关历史
       ← L5 按允许字段返回结果、状态和引用
```

## 从当前状态到历史证据

在项目根目录使用下例。它从 L2 动态发现当前 cgroup 的字段，以一项实际读数确定实例。前两个操作无需历史归档。最后一步使用默认的本地归档，实验名应与已有快照一致。归档目录不存在时返回 `index_unavailable`。索引缺失时从已提交快照在内存中补齐，读取端不写文件。

```python
import collection
from interface import MemoryInterface
from memory import MemoryReader

sources = ("cgroup",)
quota = "linux.cgroup.cpu.max"
catalog = collection.discover(sources=sources)["parameters"]
allowed = [k for k, v in catalog.items() if v["scope"] == "cgroup"]
sample = collection.read(quota, sources=sources)
target = next(r["target"] for r in sample["records"] if r["parameter_id"] == quota)
api = MemoryInterface(
    MemoryReader(), experiment="trial", host_id=target["host_id"],
    scope=target["scope"], instance_id=target["instance_id"],
    parameter_ids=allowed, sources=sources,
)

print(api.call({"operation": "discover_parameters", "arguments": {"prefix": "linux.cgroup.cpu."}}))
print(api.call({"operation": "observe", "arguments": {"parameter_ids": [quota]}}))

report = api.call({"operation": "retrieve", "arguments": {
    "parameter_ids": [quota], "reference": {"kind": "current"}, "top_k": 3,
}})
if report["status"] == "error":
    print(report["error"])
else:
    print(report["data"]["stats"])
    for hit in report["data"]["hits"]:
        print(api.call({"operation": "get_snapshot", "arguments": {
            "snapshot_id": hit["frame"]["snapshot_id"], "parameter_ids": [quota],
        }}))
```

每次 `observe` 和以当前状态为参考的检索都独立读取一次。后者的采样窗口在 `meta.reference` 中。如果希望多次查询使用完全相同的参考，指定已归档的快照 ID。上述示例只允许宿主本次发现的 cgroup 字段，若需要查询已消失的参数，宿主可以显式授权其历史 ID。

## 宿主配置

- 一个接口实例绑定一个访问主体和一个目标。构造参数 `experiment, host_id, scope, instance_id, parameter_ids` 必填，`boot_id` 可选。请求可省略目标字段，传入时必须和绑定一致。宿主未限定启动周期时，请求可以进一步指定 `boot_id`。`get_context_at` 在指定的启动周期内选取锚点。未指定时按主机上最新可见的快照确定启动周期。
- `parameter_ids` 是宿主授权的正式 ID 集合。请求中的 `parameter_ids` 必须是非空列表。检索条件自动加入的 ID 也要通过授权和数量检查。L5 不保存参数分类或语义表。
- `sources` 默认为空，关闭当前观测和发现。启用时由宿主指定允许的 L2 来源，可通过 `selectors` 固定设备、cgroup、网卡或标签。可注入实现 `discover` 和 `read` 的 `collector`。发现结果只代表可见的候选字段，真实身份在读取时核对。L2 别名不能用来替换授权 ID。
- `operations` 默认为下表全部操作，可用操作名集合缩小。当前参考还需要 `observe` 权限。历史访问只需要 `MemoryReader`。不要把对象本身、文件路径或 Python 执行能力交给模型，仅向外暴露请求入口。
- `since` 和 `until` 限定历史快照的完成时间，使用带时区的 ISO 8601 字符串，包含起点、排除终点。默认不限制，建议为每个实验绑定实际起止时间。请求可以缩小候选窗口。指定参考快照和还原出的旧证据都要满足宿主授权窗口。参数观测时间单独返回，可能早于快照完成时间。实时读取由来源和操作授权控制。
- `limits=Limits(max_parameters=32, max_records=50, max_top_k=10, max_bytes=65536)` 为默认上限。分别约束单次选取的不同字段数、每页条数、检索 K 和整个响应的紧凑 UTF-8 JSON 字节数。检索 K 同时受记录数限制。分页和输出预算不能替代历史时间范围限制。

## 请求与响应

只接受 `operation` 和可选的 `arguments` 对象，未知字段会被拒绝。下表中的字段指 `parameter_ids`。

| 操作 | 参数 | 返回的 `data` |
| --- | --- | --- |
| `discover_parameters` | 可选 `prefix` | `items` 中列出参数 ID、作用域、读取器、已有单位，另有发现问题数 |
| `observe` | 字段 | `started_at, finished_at, fields, issue_count` |
| `list_snapshots` | 可选 `since, until` | 当前实验、主机和授权启动周期的快照 ID、完成时间、启动 ID 和轮次状态 |
| `get_snapshot` | 字段、`snapshot_id` | 同一实例在该轮的字段读数和缺测状态 |
| `get_history` | 字段，可选 `since, until` | 按完成时间和快照 ID 排序的逐轮 `items`，保留空缺 |
| `get_context_at` | 字段、`at`，可选 `anchor_id` | 锚点、各字段覆盖、最近尝试、最近成功、后续失败和年龄。越界的旧证据返回 null |
| `compare` | 字段、两个快照 ID `before, after` | 两端读数和每个字段的 L3 比较结果，包括不可比的情况 |
| `retrieve` | 字段、可选的参考和筛选条件 | L4 的排序证据、快照引用、缺测、筛选和截断统计 |

`retrieve` 允许 `since, until, top_k, values, required_ids, min_matches, min_coverage, change, allow_gaps, max_gap_seconds`，含义见 [L4 检索](../retrieval/README.md)。省略 `reference` 使用无参考查询。参考只接受 `{"kind":"current"}` 或 `{"kind":"snapshot","snapshot_id":"..."}`。参考检索仅考虑同一启动周期、参考轮之前的候选。L5 不接受外部提交的任意 Context。

```json
{
  "operation": "retrieve",
  "arguments": {
    "parameter_ids": ["linux.cgroup.cpu.max", "linux.cgroup.cpu.stat"],
    "change": {
      "parameter_id": "linux.cgroup.cpu.max",
      "before_value": "200000 100000",
      "after_value": "100000 100000"
    },
    "max_gap_seconds": 600,
    "top_k": 3
  }
}
```

变化命中包含 `before`、`after` 两个端点，使用它们的快照 ID 进行 `compare` 或 `get_snapshot`。缺测时可按端点完成时间及锚点 ID 调用 `get_context_at` 核对旧值。历史观测的变化无法单独证明某次操作产生了性能收益。

## 状态、分页和证据限制

统一响应为 `status, operation, data, meta, error`。

- `ok` 表示请求成功，允许空结果。`partial` 表示存在缺测、来源问题、不可比较、越界旧值或输出裁剪。读取失败保留状态，原始异常、底层位置、归档路径和完整选择器不外发。获准参数的原始值本身可能含有敏感信息，宿主应按用途授权。
- `error` 时 `data` 为 null。错误码包括 `invalid_request`、`invalid_cursor`、`unavailable`、`limit_exceeded`、`collection_failed`、`index_unavailable`、`evidence_invalid`、`history_changed` 和 `response_too_large`。无权限的目标和不存在的引用统一返回 `unavailable`。
- 目录、列表和历史返回的 `meta.next_cursor` 可作为下一次请求的 `arguments.cursor`，其他参数保持不变。游标绑定原接口实例、操作和条件。没有游标表示当前分页结束。每页独立查询，期间新增、补录或淘汰的记录可能改变后续页面。
- `meta.truncated` 表示接口进行了裁剪。单个值超限时保留状态和 `value_omitted=true`，不会截断原文。连必要元数据也放不下时返回 `response_too_large`。可缩小字段集或调整宿主预算。
- `retrieve` 不分页。`stats.has_more` 表示 L4 的合格候选超过 K，`stats.returned` 为 L4 入选数，L5 实际交付条数为 `len(data["hits"])`。L5 只会从排序末尾裁剪，不会重排候选。

本阶段不发布快照、同步索引、管理保留策略、执行控制或生成诊断。采集归档仍由 [L2 采集入口](../collection/README.md) 与 [L3 记忆管理](../memory/README.md) 负责。

## 将会话交给工具调用方

```python
from interface import Tools

tools = Tools(api)
definitions = tools.definitions()
result = tools.invoke("observe", {"parameter_ids": [quota]})
```

`definitions()` 返回函数名称、用途和按已绑定方法生成的参数 JSON Schema。未启用实时来源时只显示历史操作。当前参考还要求 `observe` 权限。授权字段较少时会把 ID 列在工具描述中，较多时可先使用 `discover_parameters`。只读历史且未提供发现权限时，宿主应在问题中给出需要的正式 ID。

`invoke(name, arguments)` 接受 JSON 对象或对象字符串，拒绝未知操作、重复 JSON 键和工具未公布的顶层参数。模型不能传入绑定身份、路径、来源或选择器。结果去掉目标元数据中的主机、实例和实验名，启动 ID 映射为本工具会话内的代号。原始值不改写，可能含有机器信息。宿主应单独为外发场景选择最小的授权字段和操作范围。时间、快照 ID、授权字段名及读数均可能发往模型端。
