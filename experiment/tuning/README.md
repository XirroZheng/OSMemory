# 同一中间配置的历史成绩，能否减少新负载下的探索？

每个应用独立采集来源、校准容量并调优。共用同一套 CPU 菜单、请求时间表、历史筛选、反馈与评分。v2.5 新测 Memcached 和 Nginx，Redis 的先前结果来自提交 `a88e36d`。旧数据请使用其实际采集和评分版本复核。

| 服务 | 请求 | 负载内容 |
|---|---|---|
| Redis | RESP GET | 从 10 万个键中随机读取 256 B |
| Memcached | 文本协议 get | 单工作线程，从相同规模的键集合中随机读取 256 B |
| Nginx | HTTP/1.1 GET | 单进程、长连接，读取同一个 256 B 静态文件 |

## 负载与对照

- 驱动在 CPU 0 通过私有 Unix socket 按计划的时刻发送请求。前台服务与后台计算在 CPU 1 的同级 cgroup 内竞争，后台权重 100、无配额上限。前台配额为周期的 60%。周期 10、50、100 ms 和权重 50、100、200、400 交叉组合，周期优先、权重次之，从 0 编号。参照为 50 ms / 100。突发每 200 ms 先按均值三倍发送 40 ms，再按均值一半发送 160 ms。
- 每个服务从 10000 GET/s 起，按 10000 递增，在参照配置下均匀发送 2 秒。第一个超出 1% 迟到率或耗时超过 2.1 秒的档位之前的最后一档作为容量标尺。无通过档位或达到阶梯上限仍未失败时应重新设计校准范围。
- R1–R4、R15、R16 是各服务内部的场景编号。来源为容量 50%、80% 各一对均匀与突发负载，三个随机块。两个目标均为突发，速率分别为容量的 62.5%、72.5%。独立测一次参照用于提示。两批目标网格 A、B 各五个随机块，逐指标取中位数。每个窗口预热 1 秒、测量 4 秒。
- 仅用来源和已知的目标到达模式选候选。排除参照、任一来源夺冠者、任一来源不可行者。对同速率的两个来源，用不同于目标到达模式的名次减去相同模式的名次，取平均升幅最大者，平分取小编号。
- `winner` 只给四个来源冠军。`shift` 在各来源冠军旁再展示这个候选在该来源的 p99、按时率和后台进度。`masked` 固定这 8 行的身份与顺序，只将候选的四行数值替换成 `? ? ?`。遮蔽改变输入长度。保留 `full`、`top2` 可选，本轮不运行。
- 同一目标与排列下所有组获得相同菜单、来源顺序与初始参照。种子 11、23、37 改变陈列顺序。每个服务 2 个负载 × 3 种排列 × 3 组，共 18 条轨迹、至多 72 个决策位。每条轨迹最多新试四个不同配置。只有 A 批中此前已试的配置成绩会反馈给该轨迹。B 批对相同路径重新评分，不能视作又一轮模型复现。

## 如何判定

先判断可行性。请求在 100 ms 内完成的比例至少 99%，后台每 100 ms 完成工作量的第 5 百分位至少 3500。延迟从计划发起到收到完整响应，包含积压。每批独立计算最优可行 p99，门槛为其 105%，110% 用于敏感性分析。模型不可见未试配置效果、最优值、达标线和归档标识。

首次达标轮次越低越好。按网格中位数判断参照是否已达标，达标记 0。四轮全未中记 5 分，实际只试了四次。失败前已命中仍能确定成本，未中且提前中断则记未知，前 k 次均未中时成本可能在 k+1 到 5 之间。评分另列上下界。每组决策均继续到预算耗尽或协议终止，在线时无法用未知的最优值确定停止位置。

在同一应用、目标和排列内先作差，再在目标内平均，最后对目标等权。主比较为 Shift 减 Masked，正值表明展示旧成绩后得分变差。两组相对 Winner 的比较检验实用收益。先检查两批达标集合及候选是否有用，再区分平均成本变化与是否更少尝试有用候选。无模型基线为同模式最近来源排名、四来源平均名次、无放回随机选择的精确期望。

## 复现

在有 CPU 0、1 和 cgroup v2 CPU 控制器的独立 Linux 主机上执行。需要 Python 3.11+、gcc、systemd 委派权限和应用程序。例中 `BINARY` 为已就绪的服务可执行文件的绝对路径，`SERVICE` 为 redis、memcached、nginx 之一。每个服务使用独立的空目录。确保依赖库可由临时服务加载。保留每阶段提交、工作区状态和差异，主机信息、原始日志与凭据均留在仓库之外。

~~~bash
D="$HOME/osm-v25/$SERVICE"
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

每个应用的四个正式阶段必须使用同一服务、版本、机器启动、采集代码、标尺和窗口，不同随机种子。下方只有 infer 发起模型请求，先确定默认客户端和 EXPECTED_MODEL。三个命令使用相同的轮次、任务、种子、组别与预算。

~~~bash
"$PYTHON" -B -m experiment.tuning.decision inspect "$D"
"$PYTHON" -B -m experiment.tuning.decision infer "$D" --expected-model "$EXPECTED_MODEL" \
    --effort low --stream --workers 8 --timeout 90
"$PYTHON" -B -m experiment.tuning.decision score "$D"
~~~

模型名须完全匹配。只接受单一合法字母或唯一的末行 `FINAL=X`。网络、流中断、格式错误或重复选择最多在同一提示上重试一次，版本错误不重试。超时限制单次网络等待。推理前冻结计划，单进程写日志。中断后同命令可恢复，未写盘的在途请求可能已经计费。离线评分按提示摘要、数据摘要和原始应答验证反馈链。

## 输出

- `study/grid.csv`、`windows.csv` 保存网格中位数和逐块观测。菜单和历史顺序分别在 `menus.csv`、`history.csv`，后者包含遮蔽标记。`steps.csv` 只记录 A 的实际选择顺序与网格值。
- `study/{matrix,validation}/within-{5,10}pct/` 内有 `paths.csv`、`summary.csv`、`paired.csv`。逐条记录候选编号、该批是否达标、首次被试轮次、截至首次命中或预算用尽是否尝试该候选。提前中断且尚未尝试、尚未达标时后一项留空。
- `initial_tokens` 为首请求输入量，`stop_tokens` 累计到首次命中或预算用尽，含重试。缺少必要用量或停止分数未知时留空。`tokens` 是全程已知输入用量之和，不能当作账单或归档大小。`first_try_cost` 仅用第一次失败前的连续决策。
- `services.py` 负责服务启动与初始化，`load.c` 在协议边界处理请求和响应。时序、cgroup 与归档统一在采集流程中。数据校验、单轨迹提示、调度、评分分别在 `dataset.py`、`search.py`、`decision.py`、`scoring.py`。L4 只按给定规则汇总与筛选，L5 只呈现证据。
