# 推理容量感知与 KV Cache 路由

多个 Agent 调用同一个模型时，后端可能已处理过请求开头的共享上下文。RelayOS 先检查哪台后端接得下新请求，再在负载接近的候选中寻找相同前缀。实际 KV Cache 由模型服务管理。RelayOS 只保存路由所需的元数据，始终把完整输入发送给服务。

## 三组离线对照

```bash
make -j2
for mode in off last on; do
  build/relaybench inference --kv-routing "$mode" --repeat 10
done | tee build/inference.jsonl
build/relayreport csv build/inference.jsonl > build/inference.csv
build/relayreport html build/inference.jsonl > build/inference.html
```

[评审样例](../examples/inference_review.json)有三份共享材料 A、B、C。每次请求还带一段不同的私有说明。七个任务按 A1、A2、B1、C1、A3、B2、C2 的顺序运行。任务用 `read_context` 读取上下文并申请 `model` 资源，经过和在线请求相同的准入与路由逻辑。实验使用一个工作槽、两个逻辑后端，每个后端的 KV 预算为 512 tokens。每轮重新建立空的路由历史。

| 决策模式 | 每轮选中的后端编号 | 10 轮有前缀匹配的请求 | 相同前缀总字节数 | 前缀改变选择的次数 |
| --- | --- | ---: | ---: | ---: |
| `off` 仅比较负载 | 0、1、0、1、0、1、0 | 10 / 70 | 2,180 | 0 |
| `last` 查看上次请求 | 0、0、1、1、0、1、0 | 30 / 70 | 6,570 | 10 |
| `on` 查看近期多条记录 | 0、0、1、1、0、1、1 | 40 / 70 | 8,810 | 20 |

三组都在选定后端后用同一个最近 8 条记录的窗口统计 `prefix_matches` 和 `prefix_bytes`。即使关闭路由偏好，也可能碰巧匹配。只有选中后端与本轮只比较负载时的选择不同，才计入 `affinity_routes`。

最后一次 C2 最能说明差异。B1 后端先处理了 C1，随后处理了 B2。只查最后一条会漏掉 C1，查看近期记录就能找回 224 字节的 C 前缀。打开[控制台](console.md)逐行点击 C2 可核对这一决定。离线实验没有推理服务，`cache_hit_ratio` 保持为空，不能据此推算显存节省量、模型提速或费用变化。

## 配置服务

以下示例假设本机两个端口运行同一个模型的不同实例。请按实际后端和容量调整。启动本地运行或守护进程前设置环境变量。通过 `relayctl` 提交工作流时，后端和容量由服务进程统一管理。

```bash
export AGENTOS_MODEL_BACKENDS='http://127.0.0.1:8000/v1,http://127.0.0.1:8001/v1'
export AGENTOS_MODEL_CAPACITY='[{"slots":2,"kv_tokens":8192},{"slots":4,"kv_tokens":16384}]'
export AGENTOS_KV_ROUTING=on
build/relayosd --workers 6 --per-workflow-workers 3 --model-slots 6
```

- 配置模型名称、可信端点和密钥的方法见[使用指南](user-guide.md#4-模型与工具)。环境变量中的密钥会发给所有已配置地址。显式列表最多 64 项，去除尾部斜杠后不可重复。只有一个默认基础地址时，容量数组也只写一项。
- 容量数组可省略。设置时按地址顺序一一对应。每项可设置 `slots`（1 到 1,024）和 `kv_tokens`（1 到 2,147,483,647）。默认每个显式后端有一个槽，单个隐式后端沿用全局模型槽数。省略 `kv_tokens` 只记录估算量，无额外 KV 上限。格式、数量、字段或范围无效时拒绝启动。
- `AGENTOS_KV_ROUTING` 默认为 `on`，也可选 `off` 和 `last`。三个模式都执行容量检查、过载退让和计数。切换模型或替换实例时重启服务，清空旧路由记录。
- 可在模型任务的 `args` 中给出 `max_output_tokens`（1 到 1,536），同步限制实际请求与输出预留。委派产生的模型子任务继承此值。未指定时保留原有服务请求上限，普通端点为 1,536，DeepSeek 端点为 2,048，调度时统一预留 2,048。

## 调度规则

1. **先看资源。** 现有工作流和全局的工作槽、内存、模型槽、压力约束仍生效。后端另行核对当前并发与在途 KV 预留。估算采用 128 tokens 的固定余量，加输入字节数除以 3 向上取整，再加输出预留。输入统计上下文窗口长度、模型参数、相关依赖结果及委派分支原目标。离线读任务只计上下文和固定余量。不同分词器和模板会带来偏差，配置时应留出余量。
2. **区分暂时等待与完全放不下。** 当前没有并发槽、KV 余量不足或后端处于冷却期时，分别记录 `backend`、`kv_capacity`、`backend_cooldown`。可执行的其他任务仍可运行。估算超过所有后端的静态上限时直接失败，避免永久排队。暂停时保留预留，完成、失败、让位、取消或工作流退出时释放。恢复检查点时重新估算。
3. **在可用后端中选择。** 负载取并发占比和已预留 KV 占比中的较大值。未设 KV 上限时仅比较并发。先选负载最低的后端，同负载先选历史调度次数较少者，再按配置顺序。前缀偏好只在距最低负载不超过 25 个百分点的后端间生效。取连续相同前缀字节数最多者，同分沿用负载规则。任何匹配都不抵扣本次预留。
4. **限制历史范围。** 每个后端维护最近 8 个不同的成功上下文，重复项移到最前面。匹配时忽略满 60 秒的记录。按系统提示模板分类，逐块比对内容摘要、窗口偏移和长度，第一处不同即停止。仓库提案把依赖源码放在请求开头，跳过上下文前缀偏好。路由记录不保存正文，不写入检查点。服务重启后从空历史开始。
5. **响应过载。** 收到 HTTP 429 或 503 时，该后端冷却 1 秒，并发上限减半，最低为 1。冷却中再次收到过载响应会延长冷却，不重复减半。冷却后收到成功响应，每秒最多恢复一个槽，直到配置上限。工作流的 `retries` 决定失败请求能否重试，重试要重新选择后端。

## 读懂在线结果

在另一个终端运行 `build/relayctl top --once` 或 `build/relayctl status | jq .inference`。后端编号从 0 开始。`active` 是在途请求数，`limit` 是当前并发上限，`slots` 是配置上限。`kv_reserved` 为在途估算总量，后端的真实显存和其他进程占用不在计数范围内。

```bash
build/relayctl watch "$id" > build/model-events.jsonl
jq -c 'select(.event=="dispatch" and .inference) | {id,dispatch_seq,inference}' build/model-events.jsonl
jq -c 'select(.event=="model_usage") | {id,dispatch_seq,backend,http_status,ttft_ms,prompt_tokens,cached_tokens}' build/model-events.jsonl
```

`dispatch.inference` 展示选择时的预算与前缀信息。`model_usage` 记录服务返回的计数和请求计时。命中量可来自 `prompt_cache_hit_tokens`、`prompt_tokens_details.cached_tokens` 或 `cached_tokens`。只有输入数为正整数、命中数为 0 到输入数之间的整数时，才把两者一起计入统计。命中率为有效命中总数除以对应的输入总数。明确上报的 0 计入，缺失和越界值排除。没有有效样本时显示未上报。

服务状态统计本次启动以来的各后端数据。控制台显示当前工作流截至所选事件的记录。用真实服务比较时应保持相同的模型、输入、工作槽和缓存初始状态，结合实际命中率、首个 token 时间、失败数和完整工作流耗时一起判断。

实现见[后端准入与路由](../src/inference.c)、[请求与用量](../src/model.c)、[路由测试](../tests/inference.c)和[本机 HTTP 集成测试](../tests/integration.c)。
