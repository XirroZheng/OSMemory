# Redis 首次配置选择实验

研究问题是，负载变化后，展示一个从未夺冠的历史配置的实测成绩，会不会改善模型的首次选择？

## 只做一轮配对

每个目标先独立测一次参照，所有组看到相同的初始状态和完整的 12 项菜单。每个源的历史记录使用三次实测的分项中位数。配置编号、测量标识、快照引用和目标网格只用于本地核对。

| 默认组 | 每个源的历史 | 回答的问题 |
| --- | --- | --- |
| `none` | 无 | 只凭负载描述和参照能选多好 |
| `winner` | 冠军 | 只提供历史冠军能选多好 |
| `top2` | 冠军、亚军 | 相同行数下，选择本地亚军的效果如何 |
| `common` | 冠军、各源共同的非冠军 | 跨源表现稳定的非冠军是否有帮助 |
| `common_masked` | 与 Common 相同，仅遮住非冠军的三个成绩 | 在出现频次、顺序和冠军标识不变时，额外数值是否有帮助 |

主要对照是 Common 与 Common Masked。选择共同非冠军时，先排除在任一可见源得过第一名的配置，再按最差名次、名次和、配置编号依次取最小。模型仍可选未在历史中展示的配置。遮蔽组保留了配置入选这个信息。

默认 6 个目标 × 5 组 × 3 种排列，共 90 次模型请求。菜单顺序和源表顺序按目标与种子打乱，组间配对。排列只检验顺序敏感性。若有单独的研究问题，可用 `--modes` 指定 `full`、`cross` 和 `cross_masked`。Cross 在本源展示另一个源冠军在本源的实测成绩，优先同到达模式，再按速率差、较低速率及编号排序，缺少可用候选时取本源亚军。

## 数据与目标

- 每个目标提供一次独立的参照测量，包括限流和压力。R1–R4 分别留出自身，另外三个为源。R5、R6 只使用 R1–R4。生成提示时目标网格不进入筛选，评分时才使用该目标的网格。
- 容量标尺为 240000 GET/s 时，R1/R2、R3/R4、R5/R6 分别为 120000、192000、156000 GET/s。每对前者均匀到达，后者每 200 ms 先以三倍速率持续 40 ms，再以半速持续 160 ms。请求内容为 Redis GET，返回值 256 B，走 Unix socket。
- Redis 和后台计算任务各用一个子 cgroup，共用逻辑 CPU 1，驱动占用 CPU 0。Redis 配额为周期的 60%。周期取 10、50、100 ms，各配权重 50、100、200、400，按此顺序从 0 编号。参照编号 5 为 50 ms、权重 100。后台权重 100、无配额上限。
- 网格每个组合测三次，每块随机打乱，逐指标取中位数。首先要求 100 ms 内按时率至少 99%，后台每 100 ms 的工作单元数第 5 百分位至少为 3500，再最小化从计划到达到完成的 p99。分位数取向上取整的秩。不可行时按两项相对缺口之和、p99、配置编号升序排列。独立参照只测一次。
- `profile` 为全部六项各生成一个独立参照，`matrix` 为全部六项采集三块随机顺序的完整网格。设置种子控制块内顺序、请求序列和预热后等待。两阶段保存 `environment.json`、`rows.jsonl` 和 `memory/`。每个负载的试验记录及两个快照编号共同计算摘要。性能数据通过 L3 读取，原始行用于审计。
- 仅在阿里云真实 Linux 上测量。保留实际提交、差异、内核、Python 和资源记录。WSL 仅用于开发、单元测试与离线检查。改变机器、测量窗口或版本时使用新目录。每次运行前确保服务使用的逻辑 CPU 0、1 和 cgroup v2 CPU 控制器可用，Redis 和 gcc 已准备好。

## 云端测量

在仓库根目录设置 `D` 为仓库外的新目录，`REDIS` 为 redis-server 的绝对路径。以下示例使用此前校准的容量标尺。更换环境时先用 `ladder` 校准。

~~~bash
D="$HOME/osm-study-new"
PYTHON="$PWD/.venv/bin/python"
mkdir "$D"
git rev-parse HEAD > "$D/measurement.commit"
git status --short > "$D/measurement.status"
git diff HEAD > "$D/measurement.diff"
gcc -O2 -Wall -Wextra -Werror experiment/redis/load.c -o "$D/load"
measure_redis() {
    systemd-run --wait --pipe --collect -p Delegate=yes -p RuntimeMaxSec=2400s \
        -p WorkingDirectory="$PWD" -E PYTHONPATH="$PWD" \
        "$PYTHON" -B -m experiment.redis.measure --redis "$REDIS" --load "$D/load" "$@"
}
# 如需容量校准
# measure_redis ladder "$D/scale" --seconds 2 --warm 0 --seed 1001
measure_redis profile "$D/profile" --cap 240000 --seed 6001
measure_redis matrix "$D/matrix" --cap 240000 --seed 7001
~~~

默认预热 1 秒、测量 4 秒。参照和网格使用不同种子，容量、窗口、预热、启动周期、内核、解释器、提交和程序哈希须一致。驱动 p99 包含发送滞后。CPU 计数器端点还包含请求准备和排空。不能据此推断纯 Redis 服务时间。

## 检查、推理和离线评分

~~~bash
"$PYTHON" -B -m experiment.redis.decision inspect "$D"
# 仅 infer 会调用主模型配置并产生费用。先设置预期的精确响应标识 EXPECTED_MODEL。
# "$PYTHON" -B -m experiment.redis.decision infer "$D" --expected-model "$EXPECTED_MODEL"
# "$PYTHON" -B -m experiment.redis.decision score "$D"
~~~

- 可用 `--tasks`、`--seeds`、`--modes` 缩小范围。三条命令的任务、种子、组别和 `--round` 要相同。每轮日志首行冻结数据摘要、完整计划摘要、模型请求与预期返回标识、推理强度、超时和传输方式。使用流式 Chat Completions 时，推理和续跑都加 `--stream`。超时是网络读取等待上限。
- 请求串行执行，每条原始回答或错误立即落盘。中断后原命令只继续尚未记录的位置。已记录的失败不重抽，响应版本不符时保存该次结果并暂停。保留每次实验的代码版本、差异和运行日志，不混用不同模型版本。
- `score` 离线校验计划、数据和逐次响应，按原始字母与菜单映射恢复选择。断流、版本不符、截断、非法回答均计入失败，CSV 的配置、可行性和延迟留空。5 号参照有单独基线。另报最近源冠军和跨源平均名次最佳，均无需调用模型。
- 先报告回答数、可行数与覆盖任务。按目标和种子配对，仅双方都有效且可行时比较 `100 × (p99 / 最优可行 p99 − 1)`。先在每个目标内取平均，再对有数据的目标等权平均。配对差值 `delta_pp` 为方法减对照，负值有利。没有共同可行配对时为 `None`，不能解释为两组等效。失败集中在某组时，有效子集也可能偏倚。
- 只评价首次选择。等行数不等于等 token，输入变短不能证明持久化占用、查询内存或在线调优时间下降。历史实验由各自随附的提交和复核包复核，不能与本轮合并。
