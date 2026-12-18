# Collection · 原始观测

L2 按调用方给出的范围发现名称、绑定目标、读取一次，并返回原始 `model.Context`。`prepare()` 在进程内复用名称和读取映射，只有调用返回的函数时才采样。每轮重新绑定目标、读取值和状态，结束时关闭文件描述符。

计划、计时、后台运行与归档调用见 [Recorder](../recorder/README.md)。L2 不决定采样周期，不补历史值，不做负载分类、性能评价或诊断。

## 默认读取范围

| 调用方式 | 范围 |
| --- | --- |
| `read`、`capture`、`watch --rounds N` 均未指定范围 | 所有默认可用来源和字段，原生 cgroup 只读采集进程所在组 |
| 只指定 `--source cgroup` | 当前组可发现的原生字段 |
| 只指定 `--cgroup` 或 `--active-cgroups` | 选中组的原生字段 |
| `--id` 或 `--include-prefix` | 在允许的来源中按需选择，可再用 `--exclude-prefix` 排除 |
| `watch --continuous` | 需要明确范围、配置文件或 `--all` |
| [长期配置](long-term.toml) | 仅 12 个主机字段，按周期分组，不扫描 cgroup |

## 临时读取

从项目根目录运行。以下命令不会保存观测。

```sh
python3 -B -m collection discover --source cgroup
python3 -B -m collection discover --source sysctl
python3 -B -m collection read --id linux.cgroup.cpu.max --id linux.cgroup.cpu.stat
python3 -B -m collection read --id os.meminfo.MemFree --id linux.vm.swappiness
```

`discover`（也可用 `catalog`）输出本轮参数 ID、接口位置、作用域、名称映射和发现失败信息。为了枚举表头与可见的 Node 字段，发现过程可能读取数据，但只输出接口信息。PCP 目录包含没有可用实例的名称。默认读取略过没有样本的 PCP 项，proc、hotproc、acct、pmda 和 event 分支只按明确的 ID 请求。

`read` 与 `capture --format jsonl` 逐行输出统一的读数，错误或跳过原因同时可从退出码和标准错误检查。持久化由 [Recorder](../recorder/README.md) 调用 L3 完成。

## 来源和目标

| --source | 发现方式 | 示例 ID |
| --- | --- | --- |
| sysctl | 递归枚举 /proc/sys 下可读的普通文件，网络接口名中的点编码为 %2E | linux.kernel.pid_max |
| cgroup | 当前组、显式路径或活跃组对应的 cgroup v2 文件 | linux.cgroup.cpu.max |
| sysfs | 选定磁盘的 queue 和 stat、选定网卡的属性和统计，以及本机 KSM 和 zswap 文件 | linux.block.scheduler |
| procfs | meminfo、vmstat、snmp、snmp6、netstat、stat、pressure 的实际字段 | os.meminfo.MemAvailable |
| syscall | 对当前或 --tid 指定的线程查询 getpriority | linux.process.nice |
| ethtool | 对选定网卡执行 ethtool --json -g，展开返回字段 | linux.ethtool.rings.rx |
| pcp | 已安装的本地读取器通过 PMAPI 枚举名称与实例 | os.cgroup.memory.current |
| node | 运行已安装的 Node 采集模块，展开名称和标签 | os.node.cpu_seconds_total |

`--source` 和 `--id` 都可以重复。没有指定 ID 和包含前缀时发现所选来源下的默认可读参数。只指定 cgroup 目标时，默认来源收窄为原生 cgroup。技术别名只影响读取路径，归档使用读数中的 `parameter_id`。例如同时请求 `linux.kernel.pid_max`、`pcp.kernel.all.pid_max`、`node_processes_max_processes` 时，若 sysctl 可用，会合并为一次原生读取。指定单一提供方会限制这一选择。读取器可以共享同一文件或同一批次，外部库内部仍可能访问相同内核文件。

`--device` 选整盘，`--data-path` 按文件系统定位磁盘。`--interface` 选网卡。这些选项只绑定相应的原生读取器。若只需要单个目标，请明确指定对应来源或 ID。`--label name=value` 只选择 PCP 和 Node 返回的标签实例。不同的 CPU、设备、cgroup 和命名空间保留各自身份。

```python
import collection

params = collection.discover(sources=["cgroup"])["parameters"]
sample = collection.prepare("linux.cgroup.cpu.max", "linux.cgroup.cpu.stat", refresh_every=300)
first = sample()
second = sample()
```

## 多个 cgroup 与活跃组

`--cgroup` 可重复，适合已知路径。指定多个目标时每个字段仍使用同一个参数 ID。每条记录保留自己的源文件、目标路径和实例 ID。以下命令要求两个目录实际存在。

```sh
python3 -B -m collection read --discovery off \
  --cgroup /sys/fs/cgroup/system.slice/redis-server.service \
  --cgroup /sys/fs/cgroup/system.slice/nginx.service \
  --id linux.cgroup.cpu.stat --id linux.cgroup.memory.current
```

`--active-cgroups ROOT` 启用独立的目标扫描。它可以与 `--discovery off` 同时使用。下面只读两个字段，不写快照。

```sh
python3 -B -m collection read --discovery off \
  --active-cgroups /sys/fs/cgroup/system.slice --cgroup-depth 1 \
  --cgroup-match '*.service' --cgroup-limit 32 \
  --id linux.cgroup.cpu.stat --id linux.cgroup.memory.current
```

本项目把“活跃”定义为本组直接有可见任务。通过 `cgroup.threads` 的首字节判断是否有可见线程，休眠线程也算。仅子组有任务的父组不因此入选。`cgroup.events` 中的 `populated` 会计入后代，见 [Linux cgroup v2 文档](https://docs.kernel.org/admin-guide/cgroup-v2.html#threads)。层级计数器可能包含子组，不能直接把父子组的数值相加。

| 选项 | 含义 |
| --- | --- |
| `--cgroup-match` | 目录末级名称的通配模式，可重复，任一匹配即可。默认不限名称 |
| `--cgroup-depth` | 扫描深度，根为 0，默认 4 |
| `--cgroup-limit` | 自动入选组数上限，默认 32。显式指定的组始终列入请求 |
| `--cgroup-refresh-every` | 刷新候选路径的间隔，默认 30 秒。0 表示每次请求 cgroup 字段时重新扫描 |

每次扫描最多访问 1024 个目录。扫描截断或目标绑定失败会在 `issues` 留下原因。固定组与自动组按实例去重。每轮重新校验自动组，退出的组不再产生旧值。新组要等到下次扫描才可能出现，寿命短于扫描间隔的任务可能漏采。空匹配不会回退到当前进程所在组。

多目标采集把各实例的 ID 和路径写入 `selection.selectors.cgroup_targets`。共享模型按 `<scope>_targets` 声明检查实例归属和覆盖。各实例独立发现字段时，采集层用 `<scope>_fields_per_target` 标记该范围。

指定 ID 或包含前缀时，选中的字段适用于每个已绑定的组。若只有部分组缺少该字段，缺失的组记为 `read_error`，其余组照常读取。未指定 ID 和包含前缀时，各组可用字段可以不同。两种规则在 `discovery="once"` 的首轮和后续轮次保持一致。

```python
import collection

sample = collection.prepare(
    "linux.cgroup.cpu.stat", "linux.cgroup.memory.current",
    discovery="off", active_cgroups="/sys/fs/cgroup/system.slice",
    cgroup_match=["*.service"], cgroup_depth=1, cgroup_refresh_every=10,
)
context = sample()
```

Python 的 `cgroup` 接受单一路径，`cgroups` 接受路径序列。两者均可与 `active_cgroups` 合用。采集组反映操作系统资源使用情况，不直接提供请求吞吐量和响应延迟。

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
| `once` | 在没有来源发现错误的首轮，按前缀固定匹配的 ID。重启进程或更换主机、启动实例后重新发现。名称固定期间仍读取新值、检查目标和标签，所有实例都缺失的 ID 记为 skipped。 |
| `off` | 必须给出明确 ID，仅使用 Linux 原生读取器，不扫描参数目录，不运行 PCP 或 Node。仍需定位目标，读取包含该字段的内核表或查询设备。 |

Python 接口对应 `discovery`、`include_prefixes`、`exclude_prefixes` 和 `refresh_every`。例如 `collection.prepare(sources=["procfs"], include_prefixes=["os.meminfo."], discovery="once")` 每次调用都会重新读取 meminfo。

- 单个 sysctl、cgroup 和设备文件按 ID 定位，无需遍历整个目录。全量读取时复用文件名和别名，目录标识、修改时间或目标实例变化时更新对应映射。部分内核目录不能及时反映变化，定期刷新用于补充发现。
- 每轮重新绑定目标，文件描述符仅在当轮有效。文件失效时保留当轮错误，并使相应映射失效。未找到的显式 ID 会在下次采样时再次尝试。
- procfs 表每轮读取一次，按实际字段名与单位匹配，列顺序改变不会沿用旧位置。PCP 复用名称与实例域描述，每轮重新取样。Node 首次定位未知名称可能需要运行全部采集组，后续按已知名称选择采集组。v1.1 的 `--node-collector` 是严格允许列表，只启用列出的采集组。PCP 会先枚举元数据，再对匹配的名称批量取值。外部提供方按批次工作，一个 ID 可能涉及多个实例。

## 读数边界

文件值为去掉一个末尾换行的文本，保留空字符串、复合内容及 `max` 等标记。表格按源字段读取，保留来源明确给出的单位。例如 meminfo 返回 kB。多行 cgroup 文件按一个参数读取。L2 不计算使用率、增量或建议值。记录只包含 ID、目标、时间、来源、状态，以及成功值或失败原因。没有读数的请求单独保存在 `skipped`。已绑定的目标会带上 `instance_id`，仅有标签过滤条件时保留请求，无法确认的实例 ID 留空。

Python 接口返回整轮 `Context`，包括 `started_at` 和 `finished_at`。其中 `selection` 区分动态发现和显式请求，保留来源、筛选条件、原始 ID 到归档 ID 的映射及本轮发现的名称。动态发现结果为空时仍返回 `partial`，其 `records` 为空。

扫描不跟随目录中的符号链接，不读取只写文件，跳过已知的触发式或含密钥的 sysctl 项。文件读取上限为 1 MiB，超限、权限不足或设备消失都会留下失败证据。使用普通用户运行，记录可能包含主机标识、网络路径和进程信息，归档应按实际用途限定读取范围。

可选读取器在 `providers/_runtime`。没有安装时，Linux 文件和系统调用仍可独立使用。新 Ubuntu 环境可按需运行 `python3 collection/providers/setup_local.py` 构建可选读取器。
