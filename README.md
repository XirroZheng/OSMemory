# OSMemory

[在线调优与终选复测](experiment/tuning/ONLINE.md) · [离线实验](experiment/tuning/README.md)

当前主问题是相同预算下，L3 保存的实测记录经 L4 筛选、L5 展示后，能否改善模型最终部署的配置。每次探索都真实执行，终选独立复测。下列离线研究仅用于理解探索过程。

**负载变化后，哪些历史信息能让语言模型用更少的配置试验达到性能目标？**

固定模型、目标初始观测、菜单和探索预算，比较不同历史下的首次达标轮次与实际尝试次数。只看旧冠军的模型也能选完整菜单。先分清旧冠军能否达标、历史规则能否找出有用候选，再看展示候选及其成绩能否让模型更早命中。

[实验沿革与证据边界](experiment/README.md) · [采集与离线回放](experiment/tuning/README.md)

Redis、Memcached 和 Nginx 共用同一套测量与回放入口。每轮从实测前序冠军出发，允许四次新尝试。当前比较无来源历史、冠军、前二、显式差值、系统状态和完整成绩，使用独立网格评分。历史研究及适用范围见[实验沿革](experiment/README.md)。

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

L5 只定义本地访问权限、读操作和工具。模型由五层之外的宿主通过 [Model 接口和 Responses 适配器](client/README.md) 接入。模型 ID 和端点只进本机配置。导入模块、构造接口和查看工具清单均不会发送模型请求。
