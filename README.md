# OSMemory

[在线调优与跨模型对照](experiment/tuning/ONLINE.md) · [终选实验结果](experiment/tuning/SELECTION.md) · [v3.0 实测结果](experiment/tuning/RESULTS.md) · [离线实验](experiment/tuning/README.md)

**负载变化后，哪些历史信息能帮模型减少代价高的尝试，选出部署后表现更好的配置？**

L3 保存每次调优的设置、结果和前后快照。L4 根据负载和已试配置筛选历史，L5 将可见证据和审计引用分开。Redis、Memcached 和 Nginx 共用测量入口。实验程序把模型选择写入临时 cgroup，回读设置，再施加负载。

[在线实验](experiment/tuning/ONLINE.md)分开检验两个问题。

- **探索**　同一负载再次出现时，给模型一条固定的历史推荐，或每轮重新检索尚未试过的最佳项，与不提供来源历史对照。每条路径有四次实测机会，用新的测量窗口复核最慢的一次尝试和最终部署。
- **终选**　固定已完成的实测轨迹，让不同模型在同一组候选中选择。只改变历史证据，重复请求以区分模型自身波动与历史造成的选择变化。

两种实验使用不同的切换集合，分开报告。见[实验沿革与证据边界](experiment/README.md)。

运行环境为 Linux 和 Python 3.11 或更新版本。使用项目虚拟环境运行采集、归档与测试。涉及 cgroup 的采集要求目标位于 cgroup v2 文件系统。

本项目在 WSL 开发、调试和运行单元测试。代码只通过 Git 同步，WSL 推送到 GitHub 后，阿里云 ECS 用 `git pull --ff-only` 更新并核对提交。联网验收、采集、推理和实验评分在 ECS 上运行。记录实际提交、工作区差异、内核、解释器、CPU 拓扑和资源限制。密钥和实验数据保存在仓库外。

系统按五个功能层组织。采集、快照和历史索引共用一份 [Context 数据模型](model/__init__.py)。

| 层级 | 职责 | 实现位置 |
| --- | --- | --- |
| L1 | 提供内核与硬件运行状态 | Linux 系统接口 |
| L2 | 动态发现、绑定目标、按需读取原始参数 | [collection](collection/README.md) |
| L3 | 关联调优结果与前后快照，维护索引、版本和保留策略 | [snapshot](snapshot/README.md)、[memory](memory/README.md) |
| L4 | 汇总重复试验，筛选调优记录，检索状态和变化片段 | [retrieval](retrieval/README.md) |
| L5 | 把选中的记录展示给模型，分离审计信息，提供只读工具 | [interface](interface/README.md)，只读接口和模型工具 |

## 共享模型

`model/` 只定义数据结构、参数实例身份和一致性规则。它只依赖 Python 标准库，不执行采集、调度、归档、检索或推理。

- L2 的 `collection.read()` 和 `collection.prepare()` 返回一轮 `model.Context`，其中包含观察者、采样起止时间、选择范围、原始读数、跳过记录和来源问题。
- L3 的 `snapshot` 将完整一轮作为独立压缩帧追加到分段日志，校验并恢复原始 Context。通过 `snapshot.load_context(snapshot_id, store=root)` 可以离线读取。
- L3 的 `memory` 管理可重建的稀疏索引、版本、历史查询和保留策略。录制器调用 `memory.manager.record(context, root=root)`，L4 从 `memory.MemoryReader(root)` 读取同一归档。默认根目录为 `snapshot/runs/`。
- [recorder](recorder/README.md) 是五层之外的命令行程序。它读取采样计划、安排到期的请求、计时并调用 L3 归档。L2 只响应当前请求。归档比较用 `model.observation_key()` 对齐参数、主机、启动、作用域和实例。

## 调用关系

```text
调优历史写入  实验程序 → collection → memory.trials.record_trial → snapshot
调优历史筛选  实验程序 → MemoryReader.trials → retrieval.tuning → interface.tuning
单轮读取      调用方 → collection → model.Context
定时与归档    recorder → collection → model.Context → memory.manager.record → snapshot
只读访问      调用方 → interface.MemoryInterface.call → 按操作选择 L2、L3 或 L4
外部模型      client → interface.Tools → interface.MemoryInterface.call
精确历史查询  调用方 → memory.MemoryReader → L3 索引与快照
相关历史检索  调用方 → retrieval.search_report / search → memory.MemoryReader → L3 索引与快照
```

需要指定时刻的状态、指定参数的历史或两个已知版本的差异时，直接使用 [MemoryReader](memory/reader.py)。需要从多个候选中挑选相关状态或变化片段时使用 [L4](retrieval/README.md)。L4 只读取历史证据，不触发采集，不生成新的归档或修改系统。

上层可先调用 `retrieval.search_report` 获取轻量候选和排序依据，再对选中的快照使用 `MemoryReader.get_frame` 读取指定实例的字段。完整片段查询继续使用 `retrieval.search`。

## L5 只读入口

宿主程序为每个授权目标创建一个 `MemoryInterface`，对调用方开放 `call({"operation": ..., "arguments": ...})`。八项操作覆盖参数发现、当前观测、版本列表、快照读取、历史序列、时刻还原、两轮比较和相关历史检索。见 [使用示例及访问范围](interface/README.md)。实时读取不会自动写入历史。

L5 只定义本地访问权限、读操作和工具。模型由五层之外的宿主通过 [Model 接口和端点适配器](client/README.md) 接入。模型 ID 和端点只进本机配置。导入模块、构造接口和查看工具清单均不会发送模型请求。
