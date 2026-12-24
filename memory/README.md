# Memory · 跨轮历史与保留策略

[Snapshot](../snapshot/README.md) 负责每轮的原始事实、物理提交、校验与回收。Memory 负责定位已提交轮次、重建历史状态和决定保留范围。L4 继续通过 `MemoryReader` 读取证据，相关性、匹配和排序由 L4 处理。

## 读写同一个根目录

```python
from memory import MemoryReader
from memory.manager import record

sid, manifest = record(context, root=root, experiment="trial")
reader = MemoryReader(root)
saved = reader.get_snapshot(sid)
```

默认根目录为 `snapshot/runs/`。在项目根目录执行以下命令，按实际环境设置变量。

```bash
ROOT=snapshot/runs
python3 -B -m memory --store "$ROOT" list --experiment trial
python3 -B -m memory --store "$ROOT" show "$SID"
python3 -B -m memory --store "$ROOT" versions --experiment trial --host-id "$HOST"
python3 -B -m memory --store "$ROOT" history linux.cgroup.cpu.max --experiment trial --scope cgroup --instance-id "$INSTANCE"
python3 -B -m memory --store "$ROOT" context-at linux.cgroup.cpu.max --experiment trial --host-id "$HOST" --scope cgroup --instance-id "$INSTANCE" --at "$AT"
python3 -B -m memory --store "$ROOT" changes "$BEFORE" "$AFTER" linux.cgroup.cpu.max
```

## 调优试验归档

[trials.py](trials.py) 的 `Trial` 记录试验 ID、负载、目标、重复编号、负载特征、实际配置和数值指标。调用方负责核对配置、计算业务指标并定义目标。L3 不判断哪条记录更优。

```python
from memory.trials import record_trial

pre, post = record_trial(before, after, trial, root=root, experiment="redis")
samples = MemoryReader(root).trials(
    experiment="redis", workloads=["R1", "R2"], objective=trial.objective
)
```

两次采样须来自同一主机与启动周期，前一次完成时间早于后一次开始时间。结束帧保存结果和起始快照 ID。仅读到起始帧不会产生一条成绩。结果按负载和目标过滤，缺失端点、配对错误和返回集合中的重复试验 ID 都会报错。两帧在同一把写锁下依次提交，避免裁剪在中途删除起点。

[在线调优](../experiment/tuning/ONLINE.md)为每个任务的起点、各探索组和盲测分别指定独立归档根目录。每次试验提交后，宿主通过 `MemoryReader.trials` 读回本组已试记录。运行期间即使最新索引段还没落盘也可读取。模型终选和实际执行顺序留在宿主审计日志，盲测归档不作为模型输入。

## 索引和恢复

`index.py` 按段建立带校验的压缩 `.idx`。每帧保存时间、ID、偏移、长度、摘要及统计。试验结束帧另存起始快照 ID、负载和优化目标，成绩只在快照中保存。试验查询先筛选实验内的索引行，再读取命中的两端并核对记录。索引缺失或未覆盖的帧仍需扫描。每块最多 16 帧，合并记录覆盖过的参数、作用域和实例。原始观测只存一份。查询先按流和时间范围选段，明确指定实例的历史查询还可跳过无匹配的块。需要报告缺口时仍检查相应轮次。

`record` 每累计 16 帧或换段时刷新索引。独立发布、提交后进程退出、索引缺失或损坏都允许读者在内存中扫描补齐，不触发写入。可用下列命令持久化补齐结果或完整检查原始数据。

```bash
python3 -B -m memory --store "$ROOT" sync
python3 -B -m memory --store "$ROOT" rebuild
```

`sync` 处理未提交尾部、过期段和索引缺口。`rebuild` 逐帧验证全部已提交日志并替换各段索引。两者均不调用采集器。若已提交帧损坏，应从备份恢复受损数据。

## 查询约定

- 列表、版本、`iter_frames` 按完成时间和 ID 排序。区间使用带时区时间，左闭右开。`history` 按观测时间筛选，缺口用完成时间。它可以返回多个实例，指定作用域或实例后只保留匹配的事件。
- `get_frame` 和 `iter_frames` 提供指定目标的逐轮事实，保留缺口及其选择范围，不借用旧值。`provenance` 以快照 ID 和从 1 开始的记录序号或清单字段定位，段回收后引用仍然有效。
- 区分 `ok`、`read_error`、`skipped`、`not_requested`、`not_discovered`、`discovery_incomplete`、`other_scope`、`other_instance`、`unbound` 和 `after_cutoff`。迭代时冻结提交范围，时间重叠的段一起排序。分批读取后释放锁再返回给 L4，遇到回收导致的历史变更会在下一批报错。
- `context_at` 可用 `boot_id` 先限定启动周期，再选取 T 时已完成的最新快照。未指定时按实验和主机选最新快照确定启动周期，按实例区分本轮覆盖、最近尝试、最近成功和成功后的最近一次失败。观测时间也不得晚于 T。可指定完成时间恰等于 T 的 `anchor_id`。单点查询从近到远找证据，确认更早记录不可能改变结果后停止。`contexts_for_frames` 按启动周期批量还原多个端点。大量相同时间戳、时间区间高度重叠或长期缺测时，单点查询仍可能扫描全部相关帧。
- `changes` 和 `compare_observations` 共用 Snapshot 的比较规则。跨实例或启动周期的记录不判定为值变化。

## 保留与回收

```bash
python3 -B -m memory --store "$ROOT" retention --experiment trial --before "$CUTOFF" --keep-last 1
python3 -B -m memory --store "$ROOT" retention --experiment trial --max-bytes 1073741824 --protect "$SID"
```

默认只预览。指定 `--apply` 才回收。选择完成时间截止点或整个实验的压缩帧字节预算。容量策略从最近的完整时间组向前保留，索引和文件系统开销另计。预览返回候选与保留字节数。混合段回收需要临时空间。

每台主机默认保留最新一轮和截止点锚点。锚点所属的启动周期以及保留窗口内出现的各启动周期分别保留还原参数实例所需的尝试、成功和失败证据。若同一启动周期在截止点有多轮同时完成，按快照 ID 升序保护第一轮还原所需的证据。若快照在截止点之前完成，原始观测时间却落在截止点或其后，默认保留该快照，防止按观测时间查询时丢失记录。

`--keep-last 0` 允许严格裁剪并放弃边界证据。`--protect` 可重复指定本次必须保留的快照。保留试验结束帧时自动保留其引用的起始帧，新增的保留原因为 `trial_start`。即使使用 `--keep-last 0`，这些依赖也优先于容量预算。没有自动后台淘汰。显式执行 `delete-experiment` 会删除该实验的全部快照。
