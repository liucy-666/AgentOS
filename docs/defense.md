# AgentOS 答辩提要

AgentOS 把多智能体工作流映射到独立的 Linux Worker。守护进程管理依赖图、进程生命周期、CPU 与内存预算和通信。演示从在线提交开始，观众可以在任务运行时查看 Agent 状态、消息进度和资源限额。

## 现场演示

| 顺序 | 操作 | 让评委观察 |
| --- | --- | --- |
| 1 | 启动守护进程，提交 [同级评审演示](../examples/peer_review.json) | `watch` 中 Coder 与 Reviewer 双向交换方案、评审意见和例子。两者在另一方进入终态前就能收到消息。 |
| 2 | 展示真实仓库的 [修复事件](../ccfa-workfiles/checks/repair-online.klh689/events.jsonl) 与 [补丁](../ccfa-workfiles/checks/repair-online.klh689/repair.patch) | Agent 并行检索与运行测试，在隔离副本中复验模型给出的修复。817 项测试中 816 项通过、1 项跳过。 |
| 3 | 打开 [调度图](figures/scheduling.png) 与 [压力图](figures/psi.png) | 2 Worker 下关键路径优先降低了总耗时，4 Worker 下直接启动子进程仍然最快。高 PSI 限流压低了并发，也增加了尾延迟。 |

## 性能结论

在同一份五节点仓库测试图上，2 Worker 下 AgentOS 感知模式相较 FIFO 提前完成关键节点，WSL2 提前 1.63 秒，openEuler 提前 1.45 秒。相较直接使用 asyncio 启动子进程，感知模式总耗时分别低 20.2% 和 9.7%。当并发上限增至 4 时，重排空间缩小，端到端耗时反映出快照、沙箱和独立 Worker 的运行成本。 [试验方法与数据](verification.md)

在 openEuler 高内存 PSI 下，准入机制把最大并发从 4 降至 1，任务从 READY 到完成的 P99 从 2.46 秒升至 7.63 秒，两组 OOM kill 均为 0。启动参数可以设置阈值。

含缓存的 DeepSeek 请求命中 2,304 个输入 token，同组 TTFT 仍高于另外两次请求。展示时将命中数和时延分别说明。当前实测覆盖远端 API 缓存，槽位调度使用模拟推理端点验证。 [缓存和前缀路由说明](verification.md#上下文与缓存)
