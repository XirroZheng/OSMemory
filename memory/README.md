# Memory · 参数历史

SQLite 索引版本为 7，快照格式保持 3.0.0。Memory 负责登记、查询和保留策略，所有归档文件操作交给 Snapshot。每条读数使用 parameter_id、host_id、boot_id、scope、instance_id 和观测时间检索。归档与索引都不依赖采集时的机器、可选提供方或参数清单。索引保留时间、身份、状态、计数、行号、字节范围和校验值。原始读数和完整清单只在快照中。请保留原始归档，单独备份 SQLite 无法恢复读数。

旧版索引不能直接打开。如需继续使用 3.0.0 归档，指定新的数据库路径执行 `python3 -B -m memory --db NEW_DB rebuild --store ARCHIVE_ROOT`。

```sh
python3 -B -m collection capture --id linux.cgroup.cpu.max --id linux.cgroup.cpu.stat \
  --experiment trial --memory-db memory/osmemory.sqlite3
python3 -B -m memory list --experiment trial
python3 -B -m memory history linux.cgroup.cpu.max --experiment trial
python3 -B -m memory versions --experiment trial --host-id "$HOST_ID"
python3 -B -m memory context-at linux.cgroup.cpu.max linux.cgroup.cpu.stat \
  --experiment trial --host-id "$HOST_ID" --scope cgroup --instance-id "$INSTANCE_ID" --at "$TIME"
python3 -B -m memory changes "$BEFORE_ID" "$AFTER_ID" linux.cgroup.cpu.max
```

在 Python 中用 `memory.manager.record(context, database, root=archive, experiment="trial")` 发布已有 Context 并登记，或用 `memory.store.ingest(database, [path])` 登记已经发布的快照。`show` 返回 `manifest`、完整的 `context` 和 `source_dir`。

快照列表 `list`、版本和逐轮检索按完成时间 `finished_at` 排序，同一时刻按快照 ID 排序。`started_at` 只描述采样窗口的起点。`history` 以单条参数的观测时间 `observed_at` 为准，跳过和空缺使用该轮的完成时间。一次采样跨越查询边界时，两类查询可能返回不同结果。区间包含 since 起点，排除 until 终点。

`history` 使用读数中的参数 ID，可同时查询多个参数。每个事件的 `observation` 原样保留 L2 读数，目标在 `observation.target`，读取接口和单位在 `observation.source`。归档位置在 `provenance`。没有读数时 `observation` 为 null。

| 状态 | 证据 |
| --- | --- |
| `ok` / `read_error` | 目标读取成功或失败 |
| `skipped` | 本轮有该请求的跳过记录，详情在 `skip` |
| `not_requested` | 本轮显式请求的 ID 经解析后不含该参数 |
| `not_discovered` | 在本轮动态采样的来源和筛选范围内没有发现该参数，无法据此判定它已从系统消失 |
| `discovery_incomplete` | 动态发现存在来源问题，无法确认缺失原因 |

可用 `--host-id` 和 `--boot-id` 限定主机和启动。按 `--scope` 或 `--instance-id` 筛选时，只返回能匹配该条件的事件。没有实例 ID 的跳过记录保留在参数历史中。

`context-at` 以指定实验和主机在给定时刻已完成的最新快照为锚点。时间使用带时区的 ISO 8601 字符串。同一启动和实例内，分别返回锚点覆盖状态、最近尝试、最近成功及成功之后的失败证据。各条证据的 `snapshot_finished_at` 是其所属快照的完成时间，调用方可以据此核对历史访问范围。只有明确绑定该实例的跳过记录才可成为最近尝试。锚点出现未绑定的跳过时，覆盖状态为 `unbound`，其他实例的记录为 `other_instance`。没有成功证据时返回 null，不推断观测间隔中的状态。一次请求批量查询锚点、该轮覆盖和各参数最近的证据，再按快照合并读取。

`changes` 与归档文件比较共用同一套判断。`show` 会重新打开并核验源目录。`ingest` 导入指定目录，`sync` 按归档文件的设备号、inode、大小及时间戳识别变动，复核有变化的归档并补登记新快照，`rebuild` 从归档事务性重建。可在子命令前指定 `--db PATH`。归档来源可用 `--store PATH` 指定。

## 只读查询入口

`from memory import MemoryReader` 后用 `reader = MemoryReader(database)` 绑定现有索引。只读方法包括 `list_snapshots`、`get_snapshot`、`get_frame`、`versions`、`history`、`context_at`、`contexts_for_frames` 和 `changes`。对已加载的两条观测可用 `compare_observations`，比较规则与快照比较一致。

- `reader.get_frame(snapshot_id, ids, experiment=..., host_id=..., scope=..., instance_id=..., boot_id=...)` 定位单轮的指定字段。实验和主机必须匹配，可选的启动标识也会核对。实例缺失时返回对应覆盖状态，不能借用同轮其他实例或更早的成功值。单轮查询和 `iter_frames` 共用字段定位与校验逻辑。若确实需要整份归档，可调用 `get_snapshot`。
- `reader.history(...)` 以观测时间筛选读数。指定实例时只返回属于该实例的事件。
- `reader.iter_frames(ids, experiment=..., host_id=..., scope=..., instance_id=...)` 按快照完成时间和 ID 顺序逐轮返回所选字段。缺失的参数也保留位置。可用 `boot_id` 筛选启动周期，用 `since` 和 `until` 限定完成时间的左闭右开区间。时间字符串须带时区。每批默认最多 64 轮，字段多时自动缩小批次。可通过 `batch_size` 调低上限。每批取完索引就释放读事务，调用方暂停遍历时不会占用 SQLite 的读锁。扫描开始后登记的轮次不加入本次候选，包括后来补录的旧时间点。若检测到扫描范围内的历史被删除或替换，查询报错，需重新检索。提前停止遍历时请关闭迭代器。
- `frame["fields"][key]` 给出当轮状态和原始事件。缺测不会沿用旧值。除上述历史状态外，`other_scope`、`other_instance`、`unbound` 分别表示只见到其他作用域、其他实例或未绑定实例的跳过记录。`after_cutoff` 表示观测时间晚于该轮完成时间。
- `context_at` 可用 `anchor_id` 指定完成时间恰等于 `at` 的一个版本，避免同一时刻的后续版本混入结果。默认仍选择指定时刻已经完成的最新版本。
- `reader.contexts_for_frames(frames)` 为同一目标、同一字段选择的多轮结果批量还原 Context。只传入 L3 返回的完整帧。返回值按快照 ID 索引。多个端点共用的历史观测只取一次，年龄按各自完成时间计算。归档发生变动或内存读数与索引校验值不符时，重新核验归档。批量还原使用一次独立的只读事务，能看到还原开始前已补录的历史。

## 保留策略

`retention --experiment trial --before "$CUTOFF" --keep-last 1` 默认只预览。显式传入 `--apply` 才会删除。保留范围限定在指定归档和实验内。

- `--keep-last N` 为正数时，每台主机至少保留最近 N 轮和截止时刻以来的快照。还会保护截止时刻的锚点，以及该次启动中每个参数实例所需的最近尝试、最近成功和成功后的最近一次读取失败。为此额外保留的整轮快照标为 `boundary_baseline`。有未登记的快照时，同时保护已登记历史与同步后的历史。
- **`--keep-last 0` 使用严格时间截止**，允许删除早于截止时刻的全部快照，包括上述基线。此时窗口开头的慢采样参数可能暂时缺少成功读数。需要删除整个实验时使用 `delete-experiment`。
- 预览优先使用 SQLite 和文件元数据。遇到变动或需要确定未登记快照的实例时会访问归档。提交删除队列前逐个验证候选，执行物理删除前再次核对摘要。中断后由下一次写操作继续。
