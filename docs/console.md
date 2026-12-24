# 运行时调度控制台

直接在本地浏览器打开 [console/index.html](../console/index.html)。页面无需安装依赖，不启动 Web 服务。若要只携带一个文件，在项目根目录用 Node.js 18 或更高版本运行 `node scripts/pack-console.cjs`，然后打开 `build/AgentOS-Console.html`。这一步也可以用 `make console` 完成。

## 先看推理路由

默认展示[同一组输入](../examples/inference_review.json)的三次离线运行。每张小卡片给出请求编号和选中的后端编号。绿色表示该后端在近期处理过相同前缀。

1. 依次点击「上次前缀」和「多前缀」行的 C2。看 B1 后端先处理 C1、后处理 B2 时，两种模式能否找到 C1 的前缀。
2. 在右侧检查相同前缀的字节数、并发上限和 KV 预留量。即使找到相同前缀，仍按完整估算量预留。
3. 离线示例不调用模型，服务端命中率显示未上报。导入有缓存计数的日志后可查看实际命中率。详见[路由实验与读数](inference.md)。

## 组长拿到回信的时间

切换到「单槽评审」查看[单槽评审](../examples/priority_review.json)的两次实际运行。两行完整记录固定显示，拖动时间线只改变下方的回放位置。点击任一行的任务即可切换到对应日志的那次调度。

1. 点「关闭继承」行的「取数」。组长让出了工作槽，但后台 1、2、3 都先运行了。
2. 点「开启继承」行的「取数」。调度决策展示组长、评审、校验、取数之间的等待关系，取数本次有效优先级从 −10 提升到 10。点击「校验」可看下一段继承路径。
3. 两行里的组长等待时间都取自同一行的实际日志，按 `peer_wait_start` 到 `peer_recv` 的时间差计算。它是单次观测。需要重复运行的中位数和 P95 时，使用[单槽优先级对照基准](baselines.md#单槽优先级对照)。

选择其他无对照的场景、导入或实时跟随个人日志时，对照区自动隐藏。导入包含优先级字段的日志后，点击对应的 `dispatch` 事件仍可查看继承路径。

## 继续看按需让位

1. 选择「阻塞等待对照」。组长先占住唯一工作槽，等待评审意见。取数任务已经就绪，但组长超时后它才有机会运行。评审员回信时，收信者已经结束。
2. 切换到「多层依赖评审」，点击「定位决策」。组长要等评审，评审依赖校验，校验又依赖取数。调度器沿这条链找到取数，验证释放一个工作槽后它能运行，随后让位。右侧显示本次释放的资源和事件序号。
3. 在时间线上逐步前进，或播放到结束。四个任务都成功，三条消息全部送达。点组长任务查看两次调度，其尝试次数仍为一次。恢复同一次通信不会从头重放已发消息。
4. 切换到「双槽并行对照」。两个槽都可用时，无需让位即可完成。最后切换「代码修复与重试」，查看审计任务的第二次尝试。这里使用仓库内固定候选方案，未调用在线模型。

上述三个让位场景使用相同的 [四任务输入](../examples/dependency_review.json)。阻塞策略用于对照，不能标为旧版本运行记录。内置样本由 C 程序实际产生，页面底部标明采集平台。毫秒读数受环境影响，适合核对事件顺序与调度行为。Windows 可直接查看，进程号、内核资源控制和守护进程恢复请用 Linux 现场采集。

## 现场导入与跟随

在 Linux 上编译后采集单次运行。运行时逐行刷新日志，要求新文件名。

```bash
out=$(mktemp -d build/console.XXXXXX)
build/agentos run examples/dependency_review.json --workers 1 --memory-mib 192 \
  --policy adaptive --peer-wait on-demand --events "$out/events.jsonl" > "$out/result.json"
build/agentos inspect "$out/events.jsonl" lead
```

在「导入日志」中选择生成的 JSONL。也可在桌面版 Edge 或 Chrome 中点「实时跟随」，选取正在写入的本地文件。浏览器每 500 毫秒读取新增字节，忽略未闭合的行，遇到结束事件自动停止。短工作流可能在选文件前结束，可以直接回放。若系统没有提供文件选择接口，使用静态导入。

守护进程可通过现有的 Unix 套接字和 `agentctl watch` 导出相同格式。先按[使用指南](user-guide.md)启动服务，再运行以下命令。

```bash
out=$(mktemp -d build/watch.XXXXXX)
id=$(build/agentctl submit examples/dependency_review.json --id-only --policy adaptive --workers 1)
build/agentctl watch "$id" > "$out/live.jsonl"
```

连接中断后，先确认最后一行是完整 JSON，检查并移除可能存在的末尾残行。然后在同一个 shell 中按游标追加。

```bash
n=$(tail -n 1 "$out/live.jsonl" | jq -er .seq)
build/agentctl watch "$id" --after "$n" >> "$out/live.jsonl"
```

## 可核验的事件

| 字段或事件 | 含义 |
| --- | --- |
| `workflow_id`、`seq`、`segment` | 工作流标识、流内单调序号、计时段。服务恢复后序号延续，计时段增加。时间线按序号拼接各段，停机时间未计入。 |
| `id`、`attempt`、`dispatch_seq` | 任务、尝试编号、本次调度对应的事件序号。一次尝试可以多次调度。 |
| `wait_begin`、`wait_change`、`wait_end` | 记录等待开始、原因或阻塞者变化、结束。结束及变化时 `waited_ms` 统计上一个区间。 |
| `peer_yield` | 按需模式给出发送者、拟解锁的任务、依赖路径、资源约束和让位前后资源数。实际执行以之后的 `dispatch` 为准。 |
| `base_priority`、`effective_priority`、`inheritance_path` | 本次调度的基础值、实际用于排序的值和继承路径。`without_inheritance` 记录同一轮取消继承后会改选的任务。 |
| `slot_release`、`dispatch` | 释放和分配后的局部与全局资源。预留量是预算记账值，不能当作实际内存峰值。 |
| `worker_start`、`worker_limits`、`worker_exit` | 有子进程时记录进程号、限额、可用的 cgroup 计数及退出状态。纯消息任务没有工作进程。 |
| `dispatch.inference` | 后端编号、槽位与 KV 预留、相同前缀字节数及前缀是否改变本次选择。 |
| `model_usage` | 后端响应状态、首个 token 时间、输入与缓存命中计数。缺少有效计数时不计入命中率。 |
| `model_request_id` | 运行时为模型调度分配的关联号，覆盖该次调度内的传输重试。服务商请求号另计。 |

控制台只处理单个工作流从序号 1 开始的完整日志。重复追加相同记录会去重，缺号、冲突或混入另一个工作流时会提示。旧日志缺失的决策字段无法补算。单文件限制为 32 MiB 或 10 万条事件。超过 80 个任务时保留时间线和筛选，隐藏过密的拓扑。时间线灰显播放位置之后的区间，可切换到「按事件」区分同毫秒的调度。

页面只读取用户选择的文件，使用允许字段列表生成视图和导出摘要。原始日志可能含有任务结果，请在分享摘要前检查任务名称、路径标识等是否适合公开。

## 维护和验证

- `make test` 运行 C 测试，有 Node.js 18 及以上时也会测试前端数据、单文件打包与调度定位逻辑。单独执行可用 `make test-console`。
- 重新采集示例可运行 `node scripts/console-demo.cjs build/agentos`。它会替换 `console/demo.js` 中的九个样本，不会读取个人工作流。采集后重新测试并打包。
- 交互逻辑位于 [app.js](../console/app.js)。[runtime.js](../console/runtime.js) 将同一事件格式用于实时跟随和离线回放。
