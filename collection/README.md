# Collection · 动态参数读取

L2 根据接口、文件名、表头和提供方实际返回的名称动态发现参数。指定 ID 时按需定位和读取。连续采样在进程内复用读取映射，每轮重新获取原始值、实例身份、时间和读取状态。读取映射仅存在于采样进程内，消失的参数不会从旧快照补值。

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

`--source` 和 `--id` 都可以重复。没有指定 ID 时发现所选来源下的所有参数。没有指定来源时使用可用的读取器。技术别名只影响读取路径，归档使用读数中的 `parameter_id`。例如同时请求 `linux.kernel.pid_max`、`pcp.kernel.all.pid_max`、`node_processes_max_processes` 时，若 sysctl 可用，会合并为一次原生读取。指定单一提供方会限制这一选择。读取器可以共享同一文件或同一批次，外部库内部仍可能访问相同内核文件。

`--device` 选整盘，`--data-path` 按文件系统定位磁盘。`--interface` 选网卡。这些选项只绑定相应的原生读取器。若只需要单个目标，请明确指定对应来源或 ID。`--label name=value` 只选择 PCP 和 Node 返回的标签实例。不同的 CPU、设备、cgroup 和命名空间保留各自身份。

```python
import collection

params = collection.discover(sources=["cgroup"])["parameters"]
sample = collection.prepare("linux.cgroup.cpu.max", "linux.cgroup.cpu.stat", refresh_every=300)
first = sample()
second = sample()
```

## 读取映射的生命周期

`discover()` 和 `read()` 各自独立执行。对同一组目标重复取样时，保留 `prepare()` 返回的函数，或在同一进程中使用 `watch`。两者在首轮按需建立映射，默认每 300 秒在下一轮开始时刷新。设置 `refresh_every=0` 或 `--refresh-every 0` 可让每轮重新发现。刷新间隔与采样周期独立。

- 单个 sysctl、cgroup 和设备文件按 ID 定位，无需遍历整个目录。全量读取时复用文件名和别名，目录标识、修改时间或目标实例变化时更新对应映射。部分内核目录不能及时反映变化，定期刷新用于补充发现。
- 每轮重新绑定目标，文件描述符仅在当轮有效。文件失效时保留当轮错误，并使相应映射失效。未找到的显式 ID 会在下次采样时再次尝试。
- procfs 表每轮读取一次，按实际字段名与单位匹配，列顺序改变不会沿用旧位置。PCP 复用名称与实例域描述，每轮重新取样。Node 首次定位未知名称可能需要运行全部采集组，后续按已知名称选择采集组。外部提供方按批次工作，一个 ID 可能涉及多个实例。

## 读数边界

文件值为去掉一个末尾换行的文本，保留空字符串、复合内容及 `max` 等标记。表格按源字段读取，保留来源明确给出的单位。例如 meminfo 返回 kB。多行 cgroup 文件按一个参数读取。L2 不计算使用率、增量或建议值。记录只包含 ID、目标、时间、来源、状态，以及成功值或失败原因。没有读数的请求单独保存在 `skipped`。已绑定的目标会带上 `instance_id`，仅有标签过滤条件时保留请求，无法确认的实例 ID 留空。

Python 接口返回整轮 `Context`，包括 `started_at` 和 `finished_at`。其中 `selection` 区分动态发现和显式请求，保留来源、筛选条件、原始 ID 到归档 ID 的映射及本轮发现的名称。动态发现结果为空时仍返回 `partial`，其 `records` 为空。

扫描不跟随目录中的符号链接，不读取只写文件，跳过已知的触发式或含密钥的 sysctl 项。文件读取上限为 1 MiB，超限、权限不足或设备消失都会留下失败证据。使用普通用户运行，记录可能包含主机标识、网络路径和进程信息，归档应按实际用途限定读取范围。

## 定时采集

```sh
python3 -B -m collection watch --rounds 3 --fast-every 5 --slow-every 30 \
  --id linux.cgroup.cpu.max --id linux.cgroup.cpu.stat --slow-id linux.cgroup.cpu.max
```

同一时刻到期的项合在一轮里。默认周期 30 秒，只有显式指定的 `--slow-id` 才使用慢周期，默认 300 秒。不同周期共用同一份读取映射，每轮只采集到期的 ID。不给 ID 时采集选定来源的所有默认可用参数。`watch --continuous` 会保存快照并建立 SQLite 索引，默认保留至少 1024 MiB 可用空间，低于该阈值暂停。服务文件仅提供手动启用的示例，范围为每 300 秒采集 procfs 与当前 cgroup。

可选读取器在 `providers/_runtime`。没有安装时，Linux 文件和系统调用仍可独立使用。新 Ubuntu 环境可按需运行 `python3 collection/providers/setup_local.py` 构建可选读取器。
