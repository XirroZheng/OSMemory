# Redis 调优历史筛选实验

每个旧负载只能展示两条历史记录。固定第一条为该负载上的最佳配置，检验不同的第二条记录能否帮助模型为新负载选择初始配置。

## 筛选与对照

假设 A 上配置 x 最好，B 上配置 y 最好。若 B 是优先参考的另一个负载，`cross` 在 A 下展示 x 和 y **在 A 上**的成绩。模型可以把 y 在 A 和 B 上的表现联系起来。只有实测过的组合才能入选。

| 组别 | 每个源负载展示的内容 | 用途 |
| --- | --- | --- |
| `none` | 无 | 检查只看目标参照是否足够 |
| `winner` | 冠军 | 检查增加第二条的价值 |
| `top2` | 冠军和亚军 | 同行数对照 |
| `cross` | 冠军和优先参考的其他源冠军在本源的成绩 | 主方法 |
| `cross_masked` | 与 cross 同配置、顺序及冠军标记，第二条的三个数值换为问号 | 检查额外数值的价值，配置出现频次保持不变 |
| `common` | 冠军和一个在所有可见源上都未夺冠的共同配置 | 检查跨源排名靠前的中间配置 |
| `common_masked` | 与 common 相同，仅隐藏共同配置的三列成绩 | 分离成绩与配置重复出现的作用 |
| `full` | 全部 12 条 | 衡量保留更多历史的收益与输入开销 |

默认仍运行 `none winner top2 cross cross_masked full` 六组。补充试验用 `--modes common common_masked` 和独立的 `--round`。共同配置必须在所有源均测过且从未排第一。先最小化最差名次，再按名次和、配置编号升序打破平局。没有符合条件的配置就停止该项试验。共同配置本身仍保留在完整菜单里。

`cross` 先按是否与目标同为突发或同为均匀排序，再按请求速率绝对差、较低速率、负载编号排序。依次跳过重复或未测配置，无候选时回到本源亚军。该规则只看目标速率和到达模式。菜单和源表的展示顺序由任务和种子共同打乱，同种子跨组一致。默认只展示源负载的 p99、按时率和后台进度。另可指定 `top3`、`masked`（完整表遮蔽非冠军成绩）、`kernel`（完整表增列限流和压力）。

## 数据和目标

- 每个目标提供一次独立的参照测量，包括限流和压力。R1–R4 分别留出自身，另外三个为源。R5、R6 只使用 R1–R4。生成提示时目标网格不进入筛选，评分时才使用该目标的网格。
- 容量标尺为 240000 GET/s 时，R1/R2、R3/R4、R5/R6 分别为 120000、192000、156000 GET/s。每对前者均匀到达，后者每 200 ms 先以三倍速率持续 40 ms，再以半速持续 160 ms。请求内容为 Redis GET，返回值 256 B，走 Unix socket。
- Redis 和后台计算任务各用一个子 cgroup，共用逻辑 CPU 1，驱动占用 CPU 0。Redis 配额为周期的 60%。周期取 10、50、100 ms，各配权重 50、100、200、400，按此顺序从 0 编号。参照编号 5 为 50 ms、权重 100。后台权重 100、无配额上限。
- 网格每个组合测三次，每块随机打乱，逐指标取中位数。首先要求 100 ms 内按时率至少 99%，后台每 100 ms 的工作单元数第 5 百分位至少为 3500，再最小化从计划到达到完成的 p99。分位数取向上取整的秩。不可行时按两项相对缺口之和、p99、配置编号升序排列。独立参照只测一次。
- [measure.py](measure.py) 在配置写回、测量前后核实参数。CPU 端点区间包含驱动准备、测量、排空和分位数计算。每阶段保存 `environment.json`、`rows.jsonl` 和 `memory/`。评分与筛选读取 L3 中带有试验结果的快照，原始行用于复核。仅记录端点的早期归档不能直接输入。试验 ID、主机信息和快照引用保留在本地。

## 测量

在真实 Linux 实验机的仓库根目录执行。需要 systemd 委托 cgroup v2 CPU 控制器、逻辑 CPU 0 和 1、Python 3.11 或以上、gcc 和 Redis。预先将 REDIS 设为 redis-server 的绝对路径。动态库若放在独立目录，在 systemd-run 中显式传入 LD_LIBRARY_PATH。每阶段使用新目录，保留提交及工作区差异。先检查机器负载，容量阶梯与预实验可单独做。更换机器后重新校准的结果要分开报告。

~~~bash
D="$HOME/osm-data-v21"
PYTHON="$PWD/.venv/bin/python"
mkdir -p "$D"
git rev-parse HEAD
git status --short
git diff HEAD > "$D/worktree.diff"
gcc -O2 -Wall -Wextra -Werror experiment/redis/load.c -o "$D/load"
measure_redis() {
    systemd-run --wait --pipe --collect -p Delegate=yes -p RuntimeMaxSec=1200s \
        -p WorkingDirectory="$PWD" -E PYTHONPATH="$PWD" \
        "$PYTHON" -B "$PWD/experiment/redis/measure.py" \
        --redis "$REDIS" --load "$D/load" "$@"
}
measure_redis ladder "$D/scale" --seconds 2 --warm 0
measure_redis pilot "$D/pilot" --cap 240000 --blocks 2 --seed 1001
measure_redis profile "$D/profile" --cap 240000 --seconds 4 --seed 6001
measure_redis matrix "$D/matrix" --cap 240000 --seconds 4 --seed 7001
measure_redis midprofile "$D/midprofile" --cap 240000 --seconds 4 --seed 8001
measure_redis midpoint "$D/midpoint" --cap 240000 --seconds 4 --seed 9001
~~~

上述新实验统一使用 4 秒测量窗和默认 1 秒预热。早期 R1–R4 用过 2 秒窗，不能与新结果合并。若要独立检查 R6 的窗口敏感性，可用 `measure_redis confirm "$D/confirm" --cap 240000 --seconds 10 --seed 10001`。它只覆盖 6 个指定配置，不参与排名或提示。

## 盲评与复核

`inspect` 只生成提示。`infer` 和 `retry` 使用主模型配置，会发出计费请求，后者只重试首次超时项一次。`score` 读取决策记录并离线评分。决策日志记录请求模型、推理强度和返回模型。复用同一轮次名时须保持任务、模式和种子一致，续跑、重试和离线评分时均检查请求模型、推理强度和传输方式一致，并核对已有成功响应的返回模型名是否一致。长推理可在 `infer` 和 `retry` 同时加 `--stream`，只适用于 Chat Completions，需另起轮次。默认 6 组，以下 6 个任务各有 3 种排列，共 108 个初次请求。

~~~bash
decide() {
    "$PYTHON" -B -m experiment.redis.decision "$1" "$D" \
        --tasks R1 R2 R3 R4 R5 R6 --seeds 11 23 37 --round v21
}
decide inspect
# 仅在确定推理预算后执行
# decide infer
# decide retry
# decide score
~~~

用 `v21.first.csv` 复核首次结果，`v21.csv` 纳入重试。超时或无效选择按维持参照计分，另记 `fallback`。评分还包括维持参照、最近源冠军、跨源平均名次最优这三个无需模型的基线。

控制台按目标和排列配对，比较 cross 与 top2、cross 与 cross_masked，以及 common 与 common_masked。先报告两组可行次数，wins、ties、losses 仅统计双方都可行时前者的 p99 更低、相同、更高的次数。with_fallback 单列含回退的配对数，这些配对仍参与计分。分析时先报告可行率，再对两组均可行的选择比较 p99 相对最优可行配置的差距 `100 × (p99 / opt_ms − 1)`。若无可行配置，最优值与相对差距留空。按负载报告改善、持平和变差次数，三次排列不算三个独立负载。输入 token 采用服务端上报值，行数相等不保证 token 数相等。该实验测量单次选择质量，不直接衡量在线调优时间或磁盘压缩率。
