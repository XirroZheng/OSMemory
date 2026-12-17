# Recorder · 采集与归档命令行

`python3 -B -m collection` 是统一入口。`collection/__main__.py` 只启动本程序。导入 L2 库不会加载调度器或快照存储。

- `discover` 和 `read` 只调用 L2。无筛选条件时会使用所有默认可用来源。
- `capture` 采一轮并调用 L3 写入快照。`--store` 指定统一归档根目录，默认 `snapshot/runs/`。标准输出返回快照 ID。选择 `--format jsonl` 时只输出读数。
- `watch` 读取计划，合并同刻到期的字段，安排每轮读取与发布。`--rounds` 限制轮数。`--continuous` 还管理单实例锁、磁盘预留和退出信号，在首次发布前调用 L3 同步索引。

## 关联实验记录

`capture` 和 `watch` 都可指定 `--event-ref`。每次独立试验使用一个不包含成绩的唯一 ID。将相同 ID 写入外部负载发生器的结果表，按测量起止时间选取同一次试验的快照。不要用相邻文件名猜测对应关系。跨重启或重新创建 cgroup 后分开计算计数增量。

每个定时快照的 `collection` 保存 `run_id`、本轮序号、各组周期和 `group_selections`（每组计划中的 ID 和前缀）。结合 `due_groups`、`missed_ticks` 和本轮 `selection` 区分计划与实际采集。被跳过的时刻没有实测值，前缀也不能证明该时刻实际存在某个动态字段。业务成绩、动作和评估标签由实验层保管。

## 长期运行

从项目根目录使用 [long-term.toml](../collection/long-term.toml) 可以启动一份只读主机参数的采集计划。使用 TOML 配置需要 Python 3.11 及以上。下面的命令会持续追加快照并按块更新索引，按 Ctrl+C 停止。

```sh
python3 -B -m collection watch --continuous --config collection/long-term.toml
```

示例只启用 procfs 和 sysctl，关闭目录发现。每 300 秒读取 8 个主机字段，每 1800 秒额外读 3 个配置值。每次启动采集进程再读取一次 `os.stat.btime`。首轮 12 项，常规轮 8 项，半小时边界 11 项。这个文件只定义用户选择的范围与周期，不向采集器注册参数。它不包含 cgroup、设备或外部提供方。

5 分钟间隔适合长期趋势，可能漏掉两次采样之间的短暂变化。对配置变更时间有更高精度要求时，把对应 ID 放到更短的周期组。对只在启动时读取的项，后续快照只能从历史中查询上次证据。

## 发现活跃的服务组

把下面的配置保存为 `services.toml`，从项目根目录执行 `python3 -B -m collection watch --config services.toml --rounds 3`。命令会写入三轮快照。示例假设服务由 systemd 管理，其他部署方式请指定实际的 cgroup v2 子树。

```toml
sources = ["cgroup"]
discovery = "off"

[cgroup]
active_root = "/sys/fs/cgroup/system.slice"
match = ["redis*.service", "nginx*.service"]
depth = 1
limit = 8
refresh_every = 10

[[group]]
name = "workload"
every = 2
ids = ["linux.cgroup.cpu.stat", "linux.cgroup.memory.current", "linux.cgroup.io.stat"]
```

这份计划每 2 秒请求三个固定字段，距上次扫描满 10 秒后，在下一次请求 cgroup 字段时重新查找活跃组。`[cgroup].paths` 可列出固定路径，与自动发现取并集。只用固定路径时，去掉 `active_root` 及其筛选和刷新设置。活跃组没有匹配结果时不会改采其他服务。详见 [L2 目标选择](../collection/README.md#多个-cgroup-与活跃组)。

## 周期与字段

```sh
python3 -B -m collection watch --rounds 3 --fast-every 5 --slow-every 30 \
  --id linux.cgroup.cpu.max --id linux.cgroup.cpu.stat --slow-id linux.cgroup.cpu.max
```

命令行简洁模式保留快慢两档，默认分别为 30 秒和 300 秒。持续采集必须提供配置、来源、显式 ID、包含前缀、cgroup 目标或明确传入 `--all`。有界的 `--rounds` 保留原有行为。需要多种周期时使用 `--config`，以下配置展示按前缀发现的用法。

```toml
sources = ["procfs", "cgroup"]
discovery = "periodic"
refresh_every = 1800
exclude_prefixes = ["os.meminfo.Huge"]

[[group]]
name = "memory"
every = 300
prefixes = ["os.meminfo."]

[[group]]
name = "cpu"
every = 60
ids = ["linux.cgroup.cpu.stat"]

[[group]]
name = "quota"
every = 900
ids = ["linux.cgroup.cpu.max"]
```

- `sources` 和至少一个周期组是必填项。组名唯一，每组用 `ids`、`prefixes` 或两者选取参数。跨组不可重复指定相同 ID 或相交前缀。建议使用归档 ID，避免不同别名指向同一参数。可用 `node_collectors` 限定 Node 采集组。
- `every` 接受正数秒或 `"once"`。后者仅在本次运行首次未暂停的采集轮尝试一次。`discovery = "once"` 只固定名称，不改变采样次数。只有 `periodic` 接受 `refresh_every`。
- `--config` 管理来源、范围和间隔。cgroup 目标可在命令行或 TOML 的 `[cgroup]` 中指定，二者择一。归档目录和实验名由命令行指定。同一时刻到期的组共享一次读取和一份快照，未到期的参数不填值。耗时超过周期时跳过已错过的轮次，避免连续补采。
- 快照的 `collection` 记录到期组、周期（`null` 表示只采一次）、错过的周期数和本轮耗时。`elapsed_us` 为实际耗时，`process_cpu_us` 和 `children_cpu_us` 为采集进程与已退出子进程的 CPU 耗时，单位均为微秒。计时范围仅覆盖 L2 读取及构造 Context，排除快照发布和建索引。
- `watch --continuous` 默认保留至少 1024 MiB 可用空间，低于该阈值时暂停。[服务文件](osmemory-watch.service) 是手动启用的示例，使用上面的长期配置。

分组周期参考 [OpenTelemetry Host Metrics](https://github.com/open-telemetry/opentelemetry-collector-contrib/blob/main/receiver/hostmetricsreceiver/README.md#different-frequencies)，单次采集参考 [PCP pmlogger](https://man7.org/linux/man-pages/man1/pmlogger.1.html#EXAMPLES)，采集前筛选和计时参考 [Node Exporter](https://github.com/prometheus/node_exporter/blob/master/collector/collector.go#L98-L165)。
