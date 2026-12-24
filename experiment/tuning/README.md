# 哪些来源历史能让模型在四次探索内更早达标？

[真实闭环与部署评分](ONLINE.md) · 本页记录离线回放协议。

在同一个目标上配对比较六组。前序冠军在新负载下的当前观测、动作空间、目标描述、四步预算、重试和反馈规则相同。每个决策独立请求，反馈仅含本轨迹已试项在 A 批的性能。未试结果、全局最优、达标线、归档 ID 和 B 批均不进提示。

## 提示条件与比较

| 条件 | 来源信息 | 对照 |
|---|---|---|
| current | 无来源记录，仍知道当前在用配置和初始读数 | 基线 |
| winner | 六个来源各自的冠军及成绩 | 对 current 检验冠军历史 |
| top2 | 每源前两项及成绩 | 对 winner 检验亚军记录 |
| delta | 与 top2 同行，额外列出亚军减冠军的三项差值 | 对 top2 检验显式差值表达 |
| state | 与 top2 同行，额外列出各行的限流周期占比和 CPU 压力 | 对 top2 检验系统状态 |
| full | 每源全部 36 项及成绩 | 对 top2 检验更长的性能历史 |

基础成绩依次为 p99 毫秒、100 ms 内准时率和后台工作量第 5 百分位。p99 展示四位小数，差值由显示值计算。组间上下文长度随内容变化。full 包含全部配置的基础成绩，未增加状态列。current 仍从同一个实测前序冠军起步，估计给定部署状态下展示历史的增量作用。来源行按菜单顺序排列，星号标明冠军。

## 负载与配置

Redis 和 Memcached 对 10 万个键随机 GET 256 B，Nginx 通过长连接读 256 B 静态对象。驱动在 CPU 0 用私有 Unix socket 开环发请求。前台与后台同在 CPU 1 的同级 cgroup，后台权重 100 且无配额上限。前台周期 10、50、100 ms，权重 50、100、200、400，单核配额 50%、60%、70%，按上述三维笛卡尔积编号 0 至 35，配额变化最快。仅校准固定用 50 ms / 100 / 60%。

每个服务分别校准。均匀负载从 1 万 GET/s 起每档递增 1 万，测 2 秒。第一次迟到率超过 1% 或耗时超过 2.1 秒时，取前一个通过档为容量。首档失败或所有档都通过应停止并检查校准范围。

每 200 ms 为一个周期，三个模式保持相同平均请求量。steady 匀速，burst 前 40 ms 为均速三倍、后 160 ms 为一半，pulse 前 50 ms 为两倍、后 150 ms 为三分之二。归档中的 burst 字段分别为 0、1、2。R1–R3 依次是容量 50% 的这三种模式，R4–R6 为 80% 的同序模式。

| 目标 | 前序 | 目标速率占容量 | 目标模式 |
|---|---|---:|---|
| R21 | R5 | 48% | steady |
| R22 | R6 | 54% | burst |
| R23 | R1 | 58% | pulse |
| R24 | R2 | 62% | steady |
| R25 | R3 | 68% | burst |
| R26 | R4 | 72% | pulse |
| R27 | R5 | 76% | steady |
| R28 | R1 | 82% | burst |

每个阶段在同一服务、同一启动周期和同一测量提交运行。来源三个独立洗牌块，A、B 各五块，逐配置逐指标取中位数。profile 在前序可行冠军上重放前序流量，切换后独立量一次初始读数。配置网格在预热后测稳态，不能据此推算在线切换耗时。

## 冻结与评分

先以 100 ms 内准时率至少 99%、后台每 100 ms 工作量第 5 百分位至少 3500 判断可行，再判断 p99 是否不超过该批可行最优的 105%。主指标为独立 B 批两次新增探索内达标率。两项主要对比为 winner 减 current、top2 减 winner。其它组相对 top2、第一步、四次内命中、至首中或耗尽的尝试次数、起点未中子集、10% 近优线与 A 批结果为补充分析。所有切换入组，目标成绩不用于挑选任务或修改历史。

每个服务的八个切换分别用 11、23、37 三个菜单种子，组内共用同一菜单、来源顺序和初始观测，轮换各组次序。按服务、目标、种子配对，先在切换内平均，再对切换等权。按服务单列，共用历史的切换和排列不算独立复现。最近同模式来源排序、跨源平均名次和无放回随机的精确期望为无需模型的参考。

起点在相应网格达标记 0。模型仍走完四步或在协议失败时终止。首次未能取得合法应答时原提示重试一次。保留失败，不填补选择。若已观察两次未中，即使后续中断也能确定两次内失败。其余未知保留上下界。四次未中按 4 次尝试和 5 分惩罚计。评分看首中位置，不能解释为模型能自行识别全局近优线。

## 在 ECS 采集和推理

WSL 只做开发与单元测试。经 Git 更新 ECS 的干净工作区，记录提交、差异、内核、解释器、CPU 与限额。需要 Linux cgroup v2、systemd 委派、gcc、Python 3.11 以上和服务可执行程序。相同机器上的采集串行执行。每个服务使用新的仓库外目录。下例取项目根目录为工作目录，SERVICE、BINARY、D 和 OFFSET 分别为服务名、其可执行文件绝对路径、服务输出绝对路径和服务种子偏移（Redis 0、Memcached 10000、Nginx 20000）。

~~~bash
set -eu
umask 077
PYTHON="$PWD/.venv/bin/python"
mkdir "$D"
gcc -O2 -Wall -Wextra -Werror experiment/tuning/load.c -o "$D/load"

measure_stage() {
    local stage="$1" seed="$2"
    shift 2
    systemd-run --wait --pipe --collect -p Delegate=yes -p RuntimeMaxSec=6h \
        -p WorkingDirectory="$PWD" -E PYTHONPATH="$PWD" \
        "$PYTHON" -B -m experiment.tuning.measure "$stage" "$D/$stage" \
        --service "$SERVICE" --binary "$BINARY" --load "$D/load" \
        --seed "$((seed + OFFSET))" "$@"
}
measure_stage ladder 310010 --seconds 2 --warm 0
# 从 ladder/rows.jsonl 按上述规则确认 CAP 后继续
measure_stage sources 311020 --cap "$CAP"
measure_stage profile 312030 --cap "$CAP"
measure_stage matrix 313040 --cap "$CAP"
measure_stage validation 314050 --cap "$CAP"
~~~

每次正式测量预热 1 秒、发压 4 秒。只在 infer 时使用 [ECS 模型配置](../../client/README.md)。冻结端点摘要、请求与预期返回名、公共指令、推理强度、并发和重试等设置。返回一个合法标签或唯一的末行 FINAL=Axx，标签从 A01 至 A36。切换模型或参数时另开轮次。别名可能更新，需保留调用日期。

~~~bash
"$PYTHON" -B -m experiment.tuning.decision inspect "$D"
"$PYTHON" -B -m experiment.tuning.decision infer "$D" \
    --expected-model deepseek-flash --effort low --stream --workers 4 --timeout 90
"$PYTHON" -B -m experiment.tuning.decision score "$D"
~~~

中断后同命令可续写未完成推理，单进程写入。study 保存冻结计划和逐请求应答。score 只离线读取，复算须用新的 --output 目录。可用含 service 和 stages 的清单指定来源、参照、反馈、验证档案及区块，旧实验应使用各自原始提交和参数复核。

## 输出

- grid.csv、windows.csv、menus.csv、history.csv 和 steps.csv 分别保存网格、逐块观测、菜单、实际展示的来源行和配置轨迹。current 没有来源行。steps 第 0 步记录 A 网格的起点表现，实际初始提示见 profile 和冻结计划。
- matrix 和 validation 下各含 5% 与 10% 评分，paths.csv 为单轨迹，summary.csv 为分组均值，paired.csv 按命令中的模式顺序计算前组减后组，解读时核对 method、control 和符号。hit2_low 和 hit2_high 表示考虑未知结果的界限。
- tested 是有效选择总数，stop_trials 只到首中或耗尽，cost 含未中惩罚。tokens 为已知输入量总和，stop_tokens 为截至首中的累计输入量，含重试。它们不能代替账单。
