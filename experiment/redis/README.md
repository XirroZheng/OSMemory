# Redis 历史证据实验

在 Linux 的独立 systemd 服务运行测量。需要 cgroup v2 委托 CPU 控制器、可使用逻辑 CPU 0 和 1、Python 3.12、gcc 和 Redis。驱动使用 Unix socket，校验每个 256 B 返回值。Redis 与计算任务共用 CPU 1，驱动使用 CPU 0。只在测量入口启动子进程，评分不会启动服务。工作目录不允许覆盖已有轮次。

## 测量

在仓库根目录准备专用数据目录。REDIS 指向可直接启动的 redis-server 绝对路径。动态库若放在独立目录，在 systemd-run 中显式传入 LD_LIBRARY_PATH。运行前确认 CPU 和系统负载允许测量。

~~~bash
mkdir -p "$HOME/osm-data"
D="$HOME/osm-data"
gcc -O2 -Wall -Wextra -Werror experiment/redis/load.c -o "$D/load"
PYTHON="$(command -v python3)"
measure_redis() {
    systemd-run --wait --pipe --collect -p Delegate=yes -p RuntimeMaxSec=1200s \
        -p WorkingDirectory="$PWD" -E PYTHONPATH="$PWD" \
        "$PYTHON" -B "$PWD/experiment/redis/measure.py" \
        --redis "$REDIS" --load "$D/load" "$@"
}
measure_redis ladder "$D/scale" --seconds 2 --warm 0
~~~

首版标尺为每秒 240000 次请求。复现实验时保持这一绝对速率。更换机器后重新校准的结果要独立标注。预热默认一秒，每轮结束排空。

~~~bash
measure_redis pilot "$D/pilot" --cap 240000 --blocks 2 --seed 1001
measure_redis profile "$D/profile" --cap 240000 --seed 6001
measure_redis matrix "$D/matrix" --cap 240000 --seed 7001
measure_redis midprofile "$D/midprofile" --cap 240000 --seconds 4 --seed 8001
measure_redis midpoint "$D/midpoint" --cap 240000 --seconds 4 --seed 9001
measure_redis confirm "$D/confirm" --cap 240000 --seconds 10 --seed 10001
~~~

每轮保存 environment.json、rows.jsonl 和 memory 快照。配置编号从 0 开始，周期优先，权重次之。周期为 10、50、100 ms，权重为 50、100、200、400。编号 5 即 50/100。正式表为三块逐字段中位数，进度采用每 100 ms 完成的计算单元数，分位数取向上取整的秩。CPU 端点区间包含驱动准备、测量、排空和分位数计算。端点采集在进程外完成。前后台常驻同一轮次，组和工作负载进程随服务退出回收。

## 盲评

在仓库根目录设置 D 为含上述数据的绝对路径。inspect 只生成提示，score 读取已有决策日志，不请求模型。infer 和 retry 使用主配置发出计费请求，每条超时项最多补一次。不要对已归档的数据重新执行推理。所有模式始终展示目标参照窗，历史按目标整行留出，后两题只用前四个场景。排名以可行性优先，可行时按 p99，若不可行则先按两项相对缺口之和。按工作负载解释，三次排列不增加场景数。

~~~bash
python3 -B -m experiment.redis.decision inspect "$D"
python3 -B -m experiment.redis.decision score "$D"
python3 -B -m experiment.redis.decision score "$D" --tasks R5 R6 --modes winner masked full top3 --round r2
~~~

新推理使用相同参数，把 score 换成 infer，首轮额外指定 --timeout 90 --workers 3，第二轮 --timeout 180 --workers 4。完成后以 retry 和 --timeout 180 重试，最后执行 score。文件名带 first 的评分按第一次超时保持现状，另一份评分纳入补试。fallback 为 1 表示无有效选择，按维持参照计分。seconds 是相关请求在客户端消耗的时长之和，tokens 仅指成功请求报告的输入 token。
