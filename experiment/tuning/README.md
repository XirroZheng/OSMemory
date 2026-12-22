# 同一条中间配置的历史成绩，怎样表达才有助于减少探索？

采集、候选选择和多轮搜索共用一套实现。既可采集一个服务的完整数据，也可从实测档案挑选负载组成回放集。模型看不到目标网格、阈值和未试配置的表现。

## v2.6 的四组对照

从四个来源 R1–R4 各取一个冠军，再仅用来源排名选择一个共同的非冠军。每个目标、菜单种子下固定初始观测、菜单、来源顺序、冠军行、列说明和反馈规则。

| 组别 | 行数 | 附加记录的内容 |
|---|---:|---|
| `winner` | 4 | 无，仅提供各源冠军的本源成绩 |
| `masked` | 8 | 配置可见，三项指标遮蔽 |
| `absolute` | 8 | p99 毫秒数、按时率、后台进度 |
| `relative` | 8 | p99 相对同源冠军的差距、按时率、后台进度 |

相对差距等于 `100 × (候选 p99 / 同源冠军 p99 − 1)`，按未舍入的来源中位数计算，显示带正负号的百分数。冠军、初始观测和新探索的反馈始终使用绝对值。四种提示使用相同的列说明，输入 token 数仍可能不同。可选的 `full`、`top2` 不参加本轮。

Redis 的三个目标均为已查看过的突发负载，分别是 R10、R14、R16，速率为 18 万、16.8 万、17.4 万 GET/s。选择它们的理由是旧冠军全部失效。三个目标都检索出 100/400，R10 上这条记录不达标，另两个目标上它是唯一达标项。分目标报告结果，不能由这三个案例估计实际部署的平均收益。三个菜单种子 11、23、37 用于检验顺序敏感性。主比较为 Relative 减 Absolute，另用 Winner 判断实用收益，显示所有组间配对。

### 从冻结档案回放

给 `decision` 传入 JSON 清单文件。顶层 `service` 为服务名，`stages` 为列表。每项包含阶段名 `stage`、相对清单的测量目录 `path`、完整区块号列表 `blocks`、工作负载到 `trial_digest` 的映射 `trials`。目录中的 `memory/` 保留完整的实测记录。摘要在取子集前由原测量记录核对。来源、参照、反馈和验证阶段分别为 `sources`、`profile`、`matrix`、`validation`。每条来源配置需要三个区块，与提示一致。每个目标都需要独立参照和反馈，验证可只覆盖部分目标。清单模式核对试验、快照身份和摘要，随机种子需回到原始测量记录核对。清单和正式轨迹保存在仓库外。

~~~bash
D="$HOME/osm-v2.6"
PYTHON="$PWD/.venv/bin/python"
"$PYTHON" -B -m experiment.tuning.decision inspect "$D/archives.json"
"$PYTHON" -B -m experiment.tuning.decision score "$D/archives.json"
~~~

上面两步复核已有日志，无需联网。`inspect` 查看安排，`score` 校验完整反馈链，默认另建同级目录 `study-scores/`。再次复核用 `--output 新目录`，已有目录和轮次内部路径会被拒绝。只有 `infer` 会调用模型并可能计费。

默认参数为所有清单目标、四种历史、三个种子、四步预算。只有主测网格 A 反馈给模型。R10 和 R14 各用三个区块，R16 用五个区块。仅 R16 有独立 B 批，用来给原路径重新评分。历史归档和旧版报告请使用各自记录的提交复核。

## 负载构造

| 服务 | 请求 | 负载内容 |
|---|---|---|
| Redis | RESP GET | 从 10 万个键中随机读取 256 B |
| Memcached | 文本协议 get | 单工作线程，从相同规模的键集合中随机读取 256 B |
| Nginx | HTTP/1.1 GET | 单进程、长连接，读取同一个 256 B 静态文件 |

### 采集完整数据集

- 驱动在 CPU 0 通过私有 Unix socket 按计划的时刻发送请求。前台服务与后台计算在 CPU 1 的同级 cgroup 内竞争，后台权重 100、无配额上限。前台配额为周期的 60%。周期 10、50、100 ms 和权重 50、100、200、400 交叉组合，周期优先、权重次之，从 0 编号。参照为 50 ms / 100。突发每 200 ms 先按均值三倍发送 40 ms，再按均值一半发送 160 ms。
- 每个服务从 10000 GET/s 起，按 10000 递增，在参照配置下均匀发送 2 秒。第一个超出 1% 迟到率或耗时超过 2.1 秒的档位之前的最后一档作为容量标尺。无通过档位或达到阶梯上限仍未失败时应重新设计校准范围。
- R1–R4、R15、R16 是各服务内部的场景编号。来源为容量 50%、80% 各一对均匀与突发负载，三个随机块。两个目标均为突发，速率分别为容量的 62.5%、72.5%。独立测一次参照用于提示。两批目标网格 A、B 各五个随机块，逐指标取中位数。每个窗口预热 1 秒、测量 4 秒。
- 仅用来源和已知的目标到达模式选候选。排除参照、任一来源夺冠者、任一来源不可行者。对同速率的两个来源，用不同于目标到达模式的名次减去相同模式的名次，取平均升幅最大者，平分取小编号。
- 同一目标、同一排列下所有组都能选择尚未试过的任一菜单项，即使其历史没有展示。初始参照固定为 50/100。每次只反馈本轨迹此前已试的成绩。

## 如何判定

先判断可行性。请求在 100 ms 内完成的比例至少 99%，后台每 100 ms 完成工作量的第 5 百分位至少 3500。延迟从计划发起到收到完整响应，包含积压。每批独立计算最优可行 p99，门槛为其 105%，110% 用于敏感性分析。模型不可见未试配置效果、最优值、达标线和归档标识。

首次达标轮次越低越好。按网格中位数判断参照是否已达标，达标记 0。四轮全未中记 5 分，实际只试了四次。失败前已命中仍能确定成本，未中且提前中断则记未知，前 k 次均未中时成本可能在 k+1 到 5 之间。评分另列上下界。每组决策均继续到预算耗尽或协议终止，在线时无法用未知的最优值确定停止位置。

配对方向按 `--modes` 的声明顺序固定，执行轮转及 B 批覆盖范围不改变方向。在同一应用、目标和排列内先作差，再在目标内平均，最后对目标等权。配对分差为前者减后者，正值说明前者得分更差。先检查两批达标集合及候选是否有用，再区分平均成本变化与是否更少尝试有用候选。无模型基线为同模式最近来源排名、四来源平均名次、无放回随机选择的精确期望。

## 采集并回放一套新数据

在有 CPU 0、1 和 cgroup v2 CPU 控制器的独立 Linux 主机上执行。需要 Python 3.11+、gcc、systemd 委派权限和应用程序。例中 `BINARY` 为已就绪的服务可执行文件的绝对路径，`SERVICE` 为 redis、memcached、nginx 之一。每个服务使用独立的空目录。确保依赖库可由临时服务加载。保留每阶段提交、工作区状态和差异，主机信息、原始日志与凭据均留在仓库之外。

~~~bash
D="$HOME/osm-study/$SERVICE"
PYTHON="$PWD/.venv/bin/python"
mkdir -p -m 700 "$D"
git rev-parse HEAD > "$D/measurement.commit"
git status --short > "$D/measurement.status"
git diff HEAD > "$D/measurement.diff"
gcc -O2 -Wall -Wextra -Werror experiment/tuning/load.c -o "$D/load"

measure_stage() {
    local stage="$1"
    shift
    systemd-run --wait --pipe --collect -p Delegate=yes -p RuntimeMaxSec=1500s \
        -p WorkingDirectory="$PWD" -E PYTHONPATH="$PWD" \
        "$PYTHON" -B -m experiment.tuning.measure "$stage" "$D/$stage" \
        --service "$SERVICE" --binary "$BINARY" --load "$D/load" "$@"
}
measure_stage ladder --seconds 2 --warm 0 --seed 1001
# 按上述阶梯规则从 ladder/rows.jsonl 确定 CAP，再继续。
measure_stage sources --cap "$CAP" --seed 27001
measure_stage profile --cap "$CAP" --seed 71401
measure_stage matrix --cap "$CAP" --seed 82633
measure_stage validation --cap "$CAP" --seed 95003
~~~

每个应用的四个正式阶段必须使用同一服务、版本、机器启动、采集代码、标尺和窗口，不同随机种子。完整采集目录还会检查各区块实际使用的洗牌种子和请求种子有无重叠。下方只有 infer 发起模型请求。先将 [模型配置](../../client/README.md) 绑定到 Responses 端点，确认预期返回的模型 ID。三个命令使用相同的轮次、任务、种子、组别与预算。

~~~bash
ROUND=study-01
EXPECTED_MODEL=deepseek-flash
"$PYTHON" -B -m experiment.tuning.decision inspect "$D" --round "$ROUND"
"$PYTHON" -B -m experiment.tuning.decision infer "$D" --round "$ROUND" \
    --expected-model "$EXPECTED_MODEL" --stream --workers 4 --timeout 90
"$PYTHON" -B -m experiment.tuning.decision score "$D" --round "$ROUND"
~~~

每次决策都从一个新请求开始。所有组、步骤和重试显式发送同一句中性指令 `Follow the user's instructions exactly.`，减少服务商默认指令带来的不确定性。用户消息仅含本组冻结提示和这条轨迹已完成的反馈，无工具或服务端会话引用。计划冻结指令原文、协议、端点摘要、请求模型、预期模型、推理强度、流式开关、并发与重试策略。更换指令、通道或模型需新开轮次，旧轮次仍可离线评分。

默认使用 ECS 上的 `main` 配置和其中的推理强度。`--expected-model` 要求返回名完全匹配，无法锁定滚动别名背后的版本。若服务商升级模型，另开轮次。只接受单一合法字母或唯一的末行 `FINAL=X`。每一步首次调用失败、响应无法解析、模型名不符或选择无效时，使用完全相同的提示重试一次。两次都不成功则停止该轨迹。重试本身不增加探索次数，两次请求都保留在日志中。超时限制单次网络等待。推理前冻结计划，单进程写日志。中断后同命令可恢复，未写盘的在途请求可能已经计费。离线评分按提示摘要、数据摘要和原始应答验证反馈链。

## 输出

`study/` 保存冻结计划和请求日志。以下文件相对评分输出目录，默认是 `study-scores/`。

- `grid.csv`、`windows.csv` 保存网格中位数和逐块观测。菜单和历史顺序分别在 `menus.csv`、`history.csv`，后者包含遮蔽标记。`steps.csv` 只记录 A 的实际选择顺序与网格值。
- `{matrix,validation}/within-{5,10}pct/` 内有 `paths.csv`、`summary.csv`、`paired.csv`。逐条记录候选编号、该批是否达标、首次被试轮次、截至首次命中或预算用尽是否尝试该候选。提前中断且尚未尝试、尚未达标时后一项留空。
- `tested` 是轨迹中全部有效选择数，含命中后的继续探索。`stop_trials` 只数到首次命中或预算用尽。`cost` 是带未中惩罚的分数。四次未中对应 4 次和 5 分，参照达标均为 0，未达标就中断时这两项留空，已试次数仍保留。组均值按可判定路径计算，`stop_trials_delta` 与 `cost_delta` 使用相同的可判定配对。随机基线列出无放回抽样期望。
- `initial_tokens` 为首请求输入量，`stop_tokens` 累计到首次命中或预算用尽，含重试。缺少必要用量或停止分数未知时留空。`tokens` 是全程已知输入用量之和，不能当作账单或归档大小。`first_try_cost` 仅用第一次失败前的连续决策。
- `protocol.py` 定义配置、测量安排、排序和摘要规则。`services.py` 负责服务启动与初始化，`load.c` 在协议边界处理请求和响应。时序、cgroup 与归档统一在采集流程中。数据校验、单轨迹提示、调度、评分分别在 `dataset.py`、`search.py`、`decision.py`、`scoring.py`。L4 只按给定规则汇总与筛选，L5 只呈现证据。
