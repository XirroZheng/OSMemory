# 模型接口和 Responses 客户端

[模型接口](model.py)只约定单轮输入、正文、工具调用和用量。L5 提供[只读工具](../interface/README.md)，不依赖模型名、HTTP 或服务商。[Responses](responses.py) 支持多轮工具调用。[Chat Completions](chat.py) 提供独立文本决策，支持普通 JSON 和流式正文，不接受工具或历史续接。其他协议需要另写 `Model.turn` 适配器。纯文本决策要求模型能返回文本，多轮查询还需要模型支持函数调用。

## 配置

在 ECS 的仓库根目录运行。下面的配置示例使用 [DeepSeek 官方 Responses API](https://api-docs.deepseek.com/zh-cn/api/create-response/)，推理强度为 `low`。密钥只在隐藏输入提示中填写。WSL 的单元测试无需真实密钥。

~~~bash
.venv/bin/python -B -m client.configure main --url https://api.deepseek.com/responses \
    --model deepseek-flash --reasoning-effort low
~~~

[2026 年 12 月 14 日的官方更新](https://api-docs.deepseek.com/zh-cn/updates/)将 `deepseek-flash` 指向 DeepSeek-V4.1-Flash-1214。该名称会随服务升级。复核实验时应同时记录调用日期、请求名、响应名和当日官方版本说明。

- 配置存于 `~/.config/osmemory/`，目录权限 700，文件权限 600。每个配置由同名的 `.json` 和 `.key` 组成。前者保存地址、模型和可选推理强度，后者明文保存绑定该地址的密钥。换端点需要重新输入密钥。配置命令不访问网络。
- `load_model()`、配置命令和调优命令在省略配置名时读取该目录下的 `default` 文件。例如 `{"profile": "deepseek"}` 选用已有的 `deepseek` 配置。文件不存在时使用 `main`。显式指定的名称优先。指定的配置缺失时会报错。
- 在同一 Responses 端点切换模型可用 `.venv/bin/python -B -m client.configure main --model MODEL_ID --reasoning-effort default`。`default` 清除显式推理强度。临时覆盖可用 `load_model("main", model="MODEL_ID")`。
- `Responses.from_env()` 只读 `OSMEMORY_API_URL`、`OSMEMORY_MODEL`、`OSMEMORY_API_KEY` 和可选的 `OSMEMORY_REASONING_EFFORT`。不会从其他来源寻找凭据。密钥不要写进命令行、仓库或实验日志。

配置加载时按完整 URL 路径选择适配器。不同通道分别命名，避免覆盖现有配置。在 ECS 用隐藏输入绑定对应分组的密钥。流式 Chat 需要正文、稳定的返回模型名、正常 stop 和 [DONE]，不完整的回答不计入决策。客户端不会自动改用其他模型或协议。

~~~bash
.venv/bin/python -B -m client.configure pilot --url https://example.org/v1/chat/completions --model MODEL_ID
~~~

## 会话边界

- 在线调优使用 `--profile` 指定本机配置，并以 `--expected-model` 检查模型返回名。不同端点单独保存配置。切换渠道时重新建立实验目录，不合并轨迹。
- 单步调优调用 `model.complete_text(prompt, instructions=instructions, timeout=90, stream=True)`。每次发送[实验计划](../experiment/tuning/README.md)冻结的公共指令和一个用户输入，不发工具。不同轨迹可并发使用同一无状态客户端。调用方决定本轮附带哪些历史。
- 每次 `ask` 独立管理工具调用 ID、启动标识别名和历史。只为同一问题保留上轮有序输出项，包含不透明推理项、消息、函数调用及对应结果。每次发送 `store=false`，不依赖 `previous_response_id` 或持久会话。服务端实际留存规则由服务商决定。
- 传 `stream=True, on_text=回调` 可预览正文增量。完整终态才用于决策与工具执行。流中断、模型标识中途改变、重复调用 ID 或未授权工具不会产生有效答案。可用 `expected_model` 校验每轮返回的模型名。第三方网关返回的标识无法独立证明后端身份。
- 新适配器实现 `Model.turn` 并返回 `Turn`。工具为 `ToolCall(id, name, arguments)`，参数是 JSON 字符串。`history` 仅包含该问题内的 `(Turn, 有序工具结果)`，适配器可在 `Turn.continuation` 保留续接所需的信息。不要在模型对象上保存会话状态。见[替代模型与隔离测试](test_model.py)。

## 发起一次只读问答

下面的示例读取本机默认配置。使用临时环境变量时，将代码中的 `load_model()` 改为 `Responses.from_env()`，另导入 `from client import Responses`。示例只授权当前 cgroup 的 `cpu.max`。运行到 `ask` 时会调用配置的模型服务，可能计费。问题、工具描述、调用参数以及获准的观测结果可能发给服务商。工具隐藏目标元数据中的主机和实例 ID，原始值仍需由宿主筛选。不要直接授权整个参数目录用于外部调用。

```bash
.venv/bin/python -B - <<'PY'
import collection
from client import ask, load_model
from interface import MemoryInterface, Tools
from memory import MemoryReader

key = "linux.cgroup.cpu.max"
sources = ("cgroup",)
context = collection.read(key, sources=sources)
row = next((r for r in context["records"] if r["parameter_id"] == key and r["status"] == "ok"), None)
if not row:
    raise SystemExit("当前 cgroup 无可用的 cpu.max 读数")
target = row["target"]
api = MemoryInterface(
    MemoryReader(), experiment="trial", host_id=target["host_id"], boot_id=target["boot_id"],
    scope=target["scope"], instance_id=target["instance_id"],
    parameter_ids=[key], sources=sources, operations=["observe"],
)
model = load_model()
result = ask(
    model, "请读取 linux.cgroup.cpu.max，引用原始值和采样时间，说明它代表什么。",
    tools=Tools(api), stream=True, expected_model=model.model,
    on_text=lambda text: print(text, end="", flush=True),
)
print("\n", result["stop_reason"], result["usage"])
PY
```

该示例不需要历史索引。第一次读取用于确定真实实例，模型请求 `observe` 时会重新读取。示例不会生成快照。会话结束后可用 `unset OSMEMORY_API_KEY` 清除当前 Shell 中的密钥变量。

## 查询经过授权的历史

已有真实归档与索引时，在相同的 Python 代码中用下面的配置替换上面的 `api` 和问答部分。按实际情况修改归档根目录、实验名、授权起止时间和实例。这里绑定当前启动周期，其他启动的快照不会入选。没有历史时先通过已有的 [采集归档入口](../collection/README.md) 建立记录。

```python
from client import Budget

api = MemoryInterface(
    MemoryReader("snapshot/runs"), experiment="trial",
    host_id=target["host_id"], boot_id=target["boot_id"],
    scope=target["scope"], instance_id=target["instance_id"],
    since="2026-12-01T00:00:00+08:00", until="2026-12-02T00:00:00+08:00",
    parameter_ids=[key], operations=["retrieve", "get_snapshot", "compare", "get_context_at"],
)
result = ask(
    load_model(),
    "查找 linux.cgroup.cpu.max 发生变化的历史片段。核对两端原始值，给出快照 ID 和缺测情况。",
    tools=Tools(api), budget=Budget(max_rounds=5, max_calls=6),
)
print(result)
```

## 运行边界与实验记录

- `ask(client, question)` 不传工具，适用于无工具对照。要比较当前观测与历史记忆的作用，可固定模型、问题和字段，分别授权仅 `observe`、当前观测加历史查询、再增加 `retrieve`。需要重复比较时优先固定同一批归档与参考快照，实时读数会变化。
- `Budget` 默认最多 6 次模型请求、8 次工具调用、128 KiB 的累计工具结果和 90 秒的问答时间预算。时间在每次请求和工具调用边界检查，剩余时间传给网络连接。已开始的本地采集不会被强制中断。单个 JSON 或 SSE 事件上限为 4 MiB，整条流上限为 32 MiB。没有自动重试。
- `stop_reason="stop"` 代表模型返回完整文本，`answer` 保存答案。检查 `tool_calls` 才能确认模型是否实际查过证据。达到上限返回 `round_limit`、`call_limit`、`byte_limit` 或 `timeout`。不完整文本、异常响应、网络及 HTTP 错误分别记录原因，HTTP 失败时包含状态码，不回显错误正文或请求头。
- `rounds` 为发起的模型请求次数，`model` 是服务商返回的模型标识。`usage` 按轮累计服务商报告的 token 数，信息不全的字段为 null。`elapsed_ms` 是端到端耗时。`tool_bytes` 统计进入对话的工具结果字节，每条只计一次，不含后续请求重复携带的历史和协议开销。
- `tool_calls` 记录每次工具调用的操作名、轮次、状态、耗时、结果字节数、裁剪标记、错误码和返回的快照 ID。达到字节上限时，最后一次本地调用仍计入轨迹，但超限结果不会继续发出。这份记录可用于核对模型引用，不能单独证明答案正确或某项调整有效。
