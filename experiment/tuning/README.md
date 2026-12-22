# 同一条中间配置的历史成绩，怎样表达才有助于减少探索？

采集、候选选择和多轮搜索共用一套实现。既可采集一个服务的完整数据，也可从实测档案挑选负载组成回放集。模型看不到目标网格、阈值和未试配置的表现。

## v2.7 的三组对照

每个服务在下列四次切换中复用同一份历史。用前一负载的实测可行冠军作为起点，先在这个配置下重放前一负载，再切换流量，独立测一次新负载作为初始提示。仅容量校准固定使用 50 ms / 100。

| 前一负载 | 目标负载 |
|---|---|
| R1 50% 均匀 | R17 68% 突发 |
| R2 50% 突发 | R18 68% 均匀 |
| R3 80% 均匀 | R19 74% 突发 |
| R4 80% 突发 | R20 74% 均匀 |

三组均展示四个来源的冠军和实测值。`winner` 只给冠军。`masked` 额外给出同一条历史候选在各源的配置字母，隐藏其指标。`placebo` 只更换这个字母，按配置编号排序后从其余合格项中均匀抽取，种子为 `control:{service}:{task}:2701`。任一组缺少可选项时该组仅保留冠军，保留该切换。菜单种子 11、23 只改变展示顺序。主比较是 `masked` 分别减去 `winner` 和 `placebo`。

### 从归档回放

给 `decision` 传入 JSON 清单文件。顶层 `service` 为服务名，`stages` 为列表。每项包含阶段名 `stage`、相对清单的测量目录 `path`、完整区块号列表 `blocks`、工作负载到 `trial_digest` 的映射 `trials`。目录中的 `memory/` 保留完整的实测记录。摘要在取子集前由原测量记录核对。来源、参照、反馈和验证阶段分别为 `sources`、`profile`、`matrix`、`validation`。每条来源配置需要三个区块，与提示一致。每个目标都需要独立参照和反馈，验证可只覆盖部分目标。清单模式核对试验、快照身份和摘要，随机种子需回到原始测量记录核对。清单和正式轨迹保存在仓库外。

~~~bash
PYTHON="$PWD/.venv/bin/python"
"$PYTHON" -B -m experiment.tuning.decision inspect "$MANIFEST"
"$PYTHON" -B -m experiment.tuning.decision score "$MANIFEST" --output "$NEW_DIRECTORY"
~~~

回放原始数据需使用当时的提交、参数和日志。只有 `infer` 会调用模型。

## 负载构造

| 服务 | 请求 | 负载内容 |
|---|---|---|
| Redis | RESP GET | 从 10 万个键中随机读取 256 B |
| Memcached | 文本协议 get | 单工作线程，从相同规模的键集合中随机读取 256 B |
| Nginx | HTTP/1.1 GET | 单进程、长连接，读取同一个 256 B 静态文件 |

### 采集完整数据集

- 驱动在 CPU 0 通过私有 Unix socket 按计划的时刻发送请求。前台服务与后台计算在 CPU 1 的同级 cgroup 内竞争，后台权重 100、无配额上限。前台配额为周期的 60%。周期 10、50、100 ms 和权重 50、100、200、400 交叉组合，周期优先、权重次之，从 0 编号。参照为 50 ms / 100。突发每 200 ms 先按均值三倍发送 40 ms，再按均值一半发送 160 ms。
- 每个服务从 10000 GET/s 起，按 10000 递增，在参照配置下均匀发送 2 秒。第一个超出 1% 迟到率或耗时超过 2.1 秒的档位之前的最后一档作为容量标尺。无通过档位或达到阶梯上限仍未失败时应重新设计校准范围。
- 来源网格三个随机块。反馈网格 A 和独立评分网格 B 各五个随机块。每个配置逐指标取中位数。每个窗口预热 1 秒、测量 4 秒。
- 仅用来源和已知的目标到达模式选候选。排除起点、任一来源夺冠者、任一来源不可行者。对同速率的两个来源，用不同于目标到达模式的名次减去相同模式的名次，取平均升幅最大者，平分取小编号。
- 同一目标、同一排列下所有组都能选择尚未试过的任一菜单项，即使其历史没有展示。每次只反馈本轨迹此前已试的成绩。

## 如何判定

先判断可行性。请求在 100 ms 内完成的比例至少 99%，后台每 100 ms 完成工作量的第 5 百分位至少 3500。延迟从计划发起到收到完整响应，包含积压。每批独立计算最优可行 p99，门槛为其 105%，110% 用于敏感性分析。模型不可见未试配置效果、最优值、达标线和归档标识。

首次达标轮次越低越好。按网格中位数判断参照是否已达标，达标记 0。四轮全未中记 5 分，实际只试了四次。失败前已命中仍能确定成本，未中且提前中断则记未知，前 k 次均未中时成本可能在 k+1 到 5 之间。评分另列上下界。每组决策均继续到预算耗尽或协议终止，在线时无法用未知的最优值确定停止位置。

主指标是 B 批 5% 门槛下两次新尝试内达标的比例，起点达标记 0 次。按同服务、同目标、同菜单配对，先在切换内平均，再对切换等权。配对方向按 `--modes` 的声明顺序，`hit2_delta` 为前者减后者，越大越好。未判定的配对保留上下界。另看四次内达标、实际尝试次数、起点未达标子集、A 批和 10% 门槛。无模型基线包括同模式最近来源排名、四来源平均名次、无放回随机选择的精确期望和有候选时先试候选再按最近来源排名。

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
    systemd-run --wait --pipe --collect -p Delegate=yes -p RuntimeMaxSec=2700s \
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
    --expected-model "$EXPECTED_MODEL" --effort low --stream --workers 4 --timeout 90
"$PYTHON" -B -m experiment.tuning.decision score "$D" --round "$ROUND"
~~~

每次决策都从一个新请求开始。所有组、步骤和重试显式发送同一句中性指令 `Follow the user's instructions exactly.`，减少服务商默认指令带来的不确定性。用户消息仅含本组冻结提示和这条轨迹已完成的反馈，无工具或服务端会话引用。计划冻结指令原文、协议、端点摘要、请求模型、预期模型、推理强度、流式开关、并发与重试策略。更换指令、通道或模型需新开轮次，旧轮次仍可离线评分。

默认使用 ECS 上的 `main` 配置和其中的推理强度。`--expected-model` 要求返回名完全匹配，无法锁定滚动别名背后的版本。若服务商升级模型，另开轮次。只接受单一合法字母或唯一的末行 `FINAL=X`。每一步首次调用失败、响应无法解析、模型名不符或选择无效时，使用完全相同的提示重试一次。两次都不成功则停止该轨迹。重试本身不增加探索次数，两次请求都保留在日志中。超时限制单次网络等待。推理前冻结计划，单进程写日志。中断后同命令可恢复，未写盘的在途请求可能已经计费。离线评分按提示摘要、数据摘要和原始应答验证反馈链。

## 输出

`study/` 保存冻结计划和请求日志。以下文件相对评分输出目录，默认是 `study-scores/`。

- `grid.csv`、`windows.csv` 保存网格中位数和逐块观测。菜单和历史顺序分别在 `menus.csv`、`history.csv`，后者包含遮蔽标记。`steps.csv` 只记录 A 的实际选择顺序与网格值。
- `{matrix,validation}/within-{5,10}pct/` 内有 `paths.csv`、`summary.csv`、`paired.csv`。逐条记录历史筛选候选编号（各组实际展示项见 `history.csv`）、该批是否达标、首次被试轮次、截至首次命中或预算用尽是否尝试该候选。提前中断且尚未尝试、尚未达标时后一项留空。
- `tested` 是轨迹中全部有效选择数，含命中后的继续探索。`stop_trials` 只数到首次命中或预算用尽。`cost` 是带未中惩罚的分数。四次未中对应 4 次和 5 分，参照达标均为 0，未达标就中断时这两项留空，已试次数仍保留。组均值按可判定路径计算，`stop_trials_delta` 与 `cost_delta` 使用相同的可判定配对。随机基线列出无放回抽样期望。
- `initial_tokens` 为首请求输入量，`stop_tokens` 累计到首次命中或预算用尽，含重试。缺少必要用量或停止分数未知时留空。`tokens` 是全程已知输入用量之和，不能当作账单或归档大小。`first_try_cost` 仅用第一次失败前的连续决策。
- `protocol.py` 定义配置、测量安排、排序和摘要规则。`services.py` 负责服务启动与初始化，`load.c` 在协议边界处理请求和响应。时序、cgroup 与归档统一在采集流程中。数据校验、单轨迹提示、调度、评分分别在 `dataset.py`、`search.py`、`decision.py`、`scoring.py`。L4 只按给定规则汇总与筛选，L5 只呈现证据。
