# 外部模型客户端 · Chat Completions 与 Responses

这里是 [L5 只读接口](../interface/README.md) 的可选调用方，使用 Python 标准库。客户端把模型请求的函数分派给 L5，按调用 ID 回填工具结果，直到模型给出答案或达到预算。L5 不依赖此目录。没有后台服务、自动采样任务或持久化对话。

## 连接服务

工具调用需要服务商支持非流式请求、Bearer 密钥鉴权和函数工具调用。客户端保留 `ChatCompletions.from_profile()` 和 `from_env()` 两个入口，按完整 URL 选择协议，不会自动更换服务地址。

- 以 `/responses` 结尾时使用 [Responses 格式](https://docs.modelstudio.console.alibabacloud.com/en/model-studio/qwen-api-via-openai-responses)。客户端设置 `store=false`，在本次问答内将历史工具调用和结果按 `call_id` 配对回传，不依赖服务端保存的上一轮 ID。用量中的输入和输出 token 分别归入 `prompt_tokens` 和 `completion_tokens`。
- 其他地址沿用 [Chat Completions 格式](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create/)，使用 `messages`、`tool_calls` 和 `tool_call_id`。

两种协议复用同一个工具目录、访问权限和预算。仅使用文本消息和本地函数工具，不支持服务端内置的远程工具。

无工具的 Chat Completions 文本请求可传入 `stream=True`。客户端读取单个选择的最终文本、结束原因、模型名及服务端上报的用量，丢弃推理片段。未收到结束标记或结束原因的响应视为不完整。超时参数限制单次网络等待时间，持续有数据时总耗时可以更长。工具调用和 Responses 仍使用非流式请求。

### Linux 与 WSL 长期实验配置

在仓库根目录的 Bash 终端运行以下命令，按提示依次输入服务商提供的完整请求 URL、模型 ID、API Key。URL 通常以 `/chat/completions` 或 `/responses` 结尾，客户端不会拼接路径或跟随重定向。远程服务使用 HTTPS，本机回环地址可用 HTTP。密钥只输入原始值，不加 Bearer，不要粘贴到聊天、源码或命令行参数中。

```bash
python3 -B -m client.configure main
```

看到“已保存配置 main”只表示本地保存完成。此步骤不访问模型服务。用户目录 `~/.config/osmemory/` 的权限为 700。地址、默认模型和可选推理强度存在 `main.json`，密钥和对应的服务地址存在 `main.key`，文件权限均为 600。密钥文件为本机明文，请勿上传或提交。客户端核对两个文件的服务地址，避免切换服务时误用旧密钥。

- 同一服务修改默认模型，运行 `python3 -B -m client.configure main --model '新模型ID'`。
- 运行 `python3 -B -m client.configure main --reasoning-effort high` 设置推理强度，也可以和 `--model` 一起更新。传入 `default` 可恢复服务端默认值。未设置时省略此参数。Chat Completions 使用 `reasoning_effort`，Responses 使用 `reasoning.effort`。请按服务商文档选择支持的档位。
- 临时切换模型，使用 `ChatCompletions.from_profile("main", model="另一个模型ID")`，文件不会改变。
- 新增另一家服务，运行 `python3 -B -m client.configure backup`。在代码中用 `ChatCompletions.from_profile("backup")` 选择。
- 轮换密钥或更换地址时，重新执行对应配置名的交互命令，确认替换并输入三项内容。

### 临时环境变量

临时实验或自动化可以选用 `ChatCompletions.from_env()`。两个入口分别读取自己的配置，不会跨来源回退。下面的环境变量仅影响当前 Shell 及其启动的子进程。可选的 `OSMEMORY_REASONING_EFFORT` 控制推理强度。

```bash
read -r -p '模型 API 完整 URL > ' OSMEMORY_API_URL
read -r -p '模型名 > ' OSMEMORY_MODEL
read -r -s -p 'API Key > ' OSMEMORY_API_KEY
printf '\n'
export OSMEMORY_API_URL OSMEMORY_MODEL OSMEMORY_API_KEY
```

## 发起一次只读问答

下面的示例读取配置文件 main。使用临时环境变量时，将代码中的 `ChatCompletions.from_profile("main")` 改为 `ChatCompletions.from_env()`。示例只授权当前 cgroup 的 `cpu.max`。运行到 `ask` 时会调用配置的模型服务，可能计费。问题、工具描述、调用参数以及获准的观测结果可能发给服务商。工具隐藏目标元数据中的主机和实例 ID，原始值仍需由宿主筛选。不要直接授权整个参数目录用于外部调用。

```bash
python3 -B - <<'PY'
import collection
from client import ChatCompletions, ask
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
model = ChatCompletions.from_profile("main")
result = ask(model, "请读取 linux.cgroup.cpu.max，引用原始值和采样时间，说明它代表什么。", tools=Tools(api))
print(result)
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
    ChatCompletions.from_profile("main"),
    "查找 linux.cgroup.cpu.max 发生变化的历史片段。核对两端原始值，给出快照 ID 和缺测情况。",
    tools=Tools(api), budget=Budget(max_rounds=5, max_calls=6),
)
print(result)
```

## 运行边界与实验记录

- `ask(client, question)` 不传工具，适用于无工具对照。要比较当前观测与历史记忆的作用，可固定模型、问题和字段，分别授权仅 `observe`、当前观测加历史查询、再增加 `retrieve`。需要重复比较时优先固定同一批归档与参考快照，实时读数会变化。
- `Budget` 默认最多 6 次模型请求、8 次工具调用、128 KiB 的累计工具结果和 90 秒的问答时间预算。时间在每次请求和工具调用边界检查，剩余时间传给网络连接。已开始的本地采集不会被强制中断。单次 HTTP 响应限制为 2 MiB。没有自动重试。
- `stop_reason="stop"` 代表模型返回完整文本，`answer` 保存答案。检查 `tool_calls` 才能确认模型是否实际查过证据。达到上限返回 `round_limit`、`call_limit`、`byte_limit` 或 `timeout`。不完整文本、异常响应、网络及 HTTP 错误分别记录原因，HTTP 失败时包含状态码，不回显错误正文或请求头。
- `rounds` 为发起的模型请求次数，`model` 是服务商返回的模型标识。`usage` 按轮累计服务商报告的 token 数，信息不全的字段为 null。`elapsed_ms` 是端到端耗时。`tool_bytes` 统计进入对话的工具结果字节，每条只计一次，不含后续请求重复携带的历史和协议开销。
- `tool_calls` 记录每次工具调用的操作名、轮次、状态、耗时、结果字节数、裁剪标记、错误码和返回的快照 ID。达到字节上限时，最后一次本地调用仍计入轨迹，但超限结果不会继续发出。这份记录可用于核对模型引用，不能单独证明答案正确或某项调整有效。
