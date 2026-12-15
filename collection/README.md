# Collection · 动态参数读取

L2 负责确定本轮采哪些来源、目标和参数，按计划读取，返回带时间、实例、来源与状态的原始 Context。读取映射只保存在采样进程中。每轮重新绑定实例、读取原始值。L2 不补历史值，不判断参数的重要性、稳定性和经验有效期。快照发布、历史索引和检索由上层处理。

## 长期运行

从项目根目录使用 [long-term.toml](long-term.toml) 可以启动一份只读主机参数的采集计划。使用 TOML 配置需要 Python 3.11 及以上。下面的命令会持续写快照和 SQLite 索引，按 Ctrl+C 停止。

```sh
python3 -B -m collection watch --continuous --config collection/long-term.toml
```

示例只启用 procfs 和 sysctl，关闭目录发现。每 300 秒读取 8 个主机字段，每 1800 秒额外读 3 个配置值。每次启动采集进程再读取一次 `os.stat.btime`。首轮 12 项，常规轮 8 项，半小时边界 11 项。这个文件只定义用户选择的范围与周期，不向采集器注册参数。它不包含 cgroup、设备或外部提供方。

5 分钟间隔适合长期趋势，可能漏掉两次采样之间的短暂变化。对配置变更时间有更高精度要求时，把对应 ID 放到更短的周期组。对只在启动时读取的项，后续快照只能从历史中查询上次证据。

## 临时读取

从项目根目录运行。以下命令不会保存观测。

```sh
python3 -B -m collection discover --source cgroup
python3 -B -m collection discover --source sysctl
python3 -B -m collection read --id linux.cgroup.cpu.max --id linux.cgroup.cpu.stat
python3 -B -m collection read --id os.meminfo.MemFree --id linux.vm.swappiness
```

`discover`（也可用 `catalog`）输出本轮参数 ID、接口位置、作用域、名称映射和发现失败信息。为了枚举表头与可见的 Node 字段，发现过程可能读取数据，但只输出接口信息。PCP 目录包含没有可用实例的名称。默认读取略过没有样本的 PCP 项，proc、hotproc、acct、pmda 和 event 分支只按明确的 ID 请求。

`read` 与 `capture --format jsonl` 逐行输出统一的读数，错误或跳过原因同时可从退出码和标准错误检查。需要持久化时使用 `collection capture` 或 `collection watch`，将当轮 Context 交给 [Snapshot](../snapshot/README.md)。

## 来源和目标

| --source | 发现方式 | 示例 ID |
| --- | --- | --- |
| sysctl | 递归枚举 /proc/sys 下可读的普通文件，网络接口名中的点编码为 %2E | linux.kernel.pid_max |
| cgroup | 当前或 --cgroup 指定的 cgroup v2 目录文件 | linux.cgroup.cpu.max |
| sysfs | 选定磁盘的 queue 和 stat、选定网卡的属性和统计，以及本机 KSM 和 zswap 文件 | linux.block.scheduler |
| procfs | meminfo、vmstat、snmp、snmp6、netstat、stat、pressure 的实际字段 | os.meminfo.MemAvailable |
| syscall | 对当前或 --tid 指定的线程查询 getpriority | linux.process.nice |
| ethtool | 对选定网卡执行 ethtool --json -g，展开返回字段 | linux.ethtool.rings.rx |
| pcp | 已安装的本地读取器通过 PMAPI 枚举名称与实例 | os.cgroup.memory.current |
| node | 运行已安装的 Node 采集模块，展开名称和标签 | os.node.cpu_seconds_total |

`--source` 和 `--id` 都可以重复。没有指定 ID 和包含前缀时发现所选来源下的默认可读参数。没有指定来源时使用可用的读取器。技术别名只影响读取路径，归档使用读数中的 `parameter_id`。例如同时请求 `linux.kernel.pid_max`、`pcp.kernel.all.pid_max`、`node_processes_max_processes` 时，若 sysctl 可用，会合并为一次原生读取。指定单一提供方会限制这一选择。读取器可以共享同一文件或同一批次，外部库内部仍可能访问相同内核文件。

`--device` 选整盘，`--data-path` 按文件系统定位磁盘。`--interface` 选网卡。这些选项只绑定相应的原生读取器。若只需要单个目标，请明确指定对应来源或 ID。`--label name=value` 只选择 PCP 和 Node 返回的标签实例。不同的 CPU、设备、cgroup 和命名空间保留各自身份。

```python
import collection

params = collection.discover(sources=["cgroup"])["parameters"]
sample = collection.prepare("linux.cgroup.cpu.max", "linux.cgroup.cpu.stat", refresh_every=300)
first = sample()
second = sample()
```

## 范围和发现

`--include-prefix` 和 `--exclude-prefix` 可重复，按归档 ID 的字面前缀匹配，区分大小写。包含前缀与显式 ID 取并集，排除规则作用于归档 ID。空匹配不会扩大为全量读取。不同提供方可能有各自的 ID，限制来源可以避免无关的枚举。

```sh
python3 -B -m collection read --source procfs --include-prefix os.meminfo. --exclude-prefix os.meminfo.Huge
python3 -B -m collection read --source node --node-collector cpu --include-prefix os.node.cpu_
python3 -B -m collection read --discovery off --id linux.cgroup.cpu.max --id linux.cgroup.cpu.stat
```

`discover()` 和 `read()` 各自独立执行。重复取样时，使用 `prepare()` 返回的函数或同一进程中的 `watch`。发现策略控制名称范围，采样周期控制读取时间。

| `--discovery` | 行为 |
| --- | --- |
| `periodic`（默认） | 按需复用映射，默认每 300 秒在下一轮刷新。目录或表头变化可能更早生效。设置 `--refresh-every 0` 可每轮重建。 |
| `once` | 在没有来源发现错误的首轮，按前缀固定匹配的 ID。重启进程或更换主机、启动实例后重新发现。名称固定期间仍读取新值、检查目标和标签，缺失 ID 记为 skipped。 |
| `off` | 必须给出明确 ID，仅使用 Linux 原生读取器，不扫描参数目录，不运行 PCP 或 Node。仍需定位目标，读取包含该字段的内核表或查询设备。 |

Python 接口对应 `discovery`、`include_prefixes`、`exclude_prefixes` 和 `refresh_every`。例如 `collection.prepare(sources=["procfs"], include_prefixes=["os.meminfo."], discovery="once")` 每次调用都会重新读取 meminfo。

- 单个 sysctl、cgroup 和设备文件按 ID 定位，无需遍历整个目录。全量读取时复用文件名和别名，目录标识、修改时间或目标实例变化时更新对应映射。部分内核目录不能及时反映变化，定期刷新用于补充发现。
- 每轮重新绑定目标，文件描述符仅在当轮有效。文件失效时保留当轮错误，并使相应映射失效。未找到的显式 ID 会在下次采样时再次尝试。
- procfs 表每轮读取一次，按实际字段名与单位匹配，列顺序改变不会沿用旧位置。PCP 复用名称与实例域描述，每轮重新取样。Node 首次定位未知名称可能需要运行全部采集组，后续按已知名称选择采集组。v1.1 的 `--node-collector` 是严格允许列表，只启用列出的采集组。PCP 会先枚举元数据，再对匹配的名称批量取值。外部提供方按批次工作，一个 ID 可能涉及多个实例。

## 读数边界

文件值为去掉一个末尾换行的文本，保留空字符串、复合内容及 `max` 等标记。表格按源字段读取，保留来源明确给出的单位。例如 meminfo 返回 kB。多行 cgroup 文件按一个参数读取。L2 不计算使用率、增量或建议值。记录只包含 ID、目标、时间、来源、状态，以及成功值或失败原因。没有读数的请求单独保存在 `skipped`。已绑定的目标会带上 `instance_id`，仅有标签过滤条件时保留请求，无法确认的实例 ID 留空。

Python 接口返回整轮 `Context`，包括 `started_at` 和 `finished_at`。其中 `selection` 区分动态发现和显式请求，保留来源、筛选条件、原始 ID 到归档 ID 的映射及本轮发现的名称。动态发现结果为空时仍返回 `partial`，其 `records` 为空。

扫描不跟随目录中的符号链接，不读取只写文件，跳过已知的触发式或含密钥的 sysctl 项。文件读取上限为 1 MiB，超限、权限不足或设备消失都会留下失败证据。使用普通用户运行，记录可能包含主机标识、网络路径和进程信息，归档应按实际用途限定读取范围。

## 定时采集

```sh
python3 -B -m collection watch --rounds 3 --fast-every 5 --slow-every 30 \
  --id linux.cgroup.cpu.max --id linux.cgroup.cpu.stat --slow-id linux.cgroup.cpu.max
```

命令行简洁模式保留快慢两档，默认分别为 30 秒和 300 秒。持续采集必须提供配置、来源、显式 ID、包含前缀或明确传入 `--all`。有界的 `--rounds` 保留原有行为。需要多种周期时使用 `--config`，以下配置展示按前缀发现的用法。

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
- `--config` 管理来源、范围和间隔。目标（例如 `--cgroup`）、归档目录和实验名仍由命令行指定。同一时刻到期的组共享一次读取和一份快照，未到期的参数不填值。耗时超过周期时跳过已错过的轮次，避免连续补采。
- 快照的 `collection` 记录到期组、周期（`null` 表示只采一次）、错过的周期数和本轮耗时。`elapsed_us` 为实际耗时，`process_cpu_us` 和 `children_cpu_us` 为采集进程与已退出子进程的 CPU 耗时，单位均为微秒。计时范围仅覆盖 L2 读取及构造 Context，排除快照发布和建索引。
- `watch --continuous` 默认保留至少 1024 MiB 可用空间，低于该阈值时暂停。服务文件是手动启用的示例，使用上面的长期配置。

分组周期参考 [OpenTelemetry Host Metrics](https://github.com/open-telemetry/opentelemetry-collector-contrib/blob/main/receiver/hostmetricsreceiver/README.md#different-frequencies)，单次采集参考 [PCP pmlogger](https://man7.org/linux/man-pages/man1/pmlogger.1.html#EXAMPLES)，采集前筛选和计时参考 [Node Exporter](https://github.com/prometheus/node_exporter/blob/master/collector/collector.go#L98-L165)。

可选读取器在 `providers/_runtime`。没有安装时，Linux 文件和系统调用仍可独立使用。新 Ubuntu 环境可按需运行 `python3 collection/providers/setup_local.py` 构建可选读取器。
