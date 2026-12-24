# AgentOS 答辩提要

一个 Worker 能否完成需要回执的双向协作？执行方如果占着唯一的 Worker 等待，已经就绪的审核方就无法启动。AgentOS 结合消息接收方、候选发送方和资源预算，判断让出当前 Worker 能否让发送方启动。需要时保存进度并回收进程，资源充足时保留原进程等待。

在原生 openEuler 上重放 115 条公开零售轨迹，单 Worker 的阻塞组交付 0 份，按需让出交付 115 份。双 Worker 下，相对每次让出，按需让出的成功 P95 从 403.2 ms 降至 284.9 ms。单 Worker 下两种让出策略都能完成，每次让出的 P95 更低。该实验衡量固定模型决策下的交付能力。[实测报告](retail-report.html) · [基线边界与复跑命令](baselines.md)

## 现场演示

| 顺序 | 操作 | 让评委观察 |
| --- | --- | --- |
| 1 | 执行下面的三人协作工作流 | 测试员的消息先到，组长指定先读评审员的回复。组长让出唯一的 Worker，随后按指定顺序收信。 |
| 2 | 打开离线报告，切换 1 和 2 个 Worker | 比较交付、启动次数及切换耗时，再选一个任务编号核对逐题数据。 |
| 3 | 用 `agentctl check` 检查原版和注入回归的 more-itertools | 原版 816 通过、1 跳过，带回归的副本出现 37 个失败和 3 个错误。可接着展示[模型修复流程](verification.md)。 |
| 4 | 打开 [调度图](figures/scheduling.png) 与 [压力图](figures/psi.png) | 2 Worker 下关键路径优先降低了总耗时，4 Worker 下直接启动子进程仍然最快。高 PSI 限流压低了并发，也增加了尾延迟。 |

```bash
agentos run examples/team_review.json --live --workers 1 --memory-mib 96 --policy fifo --peer-wait on-demand
```

演示前用 `agentctl status` 确认 `sandbox_configured`，并用 `python3 -B scripts/prepare-repair-demo.py` 准备原版和回归副本。模型修复会向配置的服务发送公开源码片段和测试诊断。演示时展示最终补丁和复验摘要。

如果评委问是否超过了已有框架，先说明各层的职责。两批双并发零售重放中，AgentOS 的吞吐高于接入的 AIOS 单工具队列，低于直接执行、LangGraph、AutoGen Core 和 CrewAI Flow。直接执行与这些框架也都能完成两阶段任务。上面的 0/115 来自 AgentOS 自身阻塞模式的双向回执实验。

## 性能结论

在同一份五节点仓库测试图上，2 Worker 下 AgentOS 感知模式相较 FIFO 提前完成关键节点，WSL2 提前 1.63 秒，openEuler 提前 1.45 秒。相较直接使用 asyncio 启动子进程，感知模式总耗时分别低 20.2% 和 9.7%。当并发上限增至 4 时，重排空间缩小，端到端耗时反映出快照、沙箱和独立 Worker 的运行成本。 [试验方法与数据](verification.md)

在 openEuler 高内存 PSI 下，准入机制把最大并发从 4 降至 1，任务从 READY 到完成的 P99 从 2.46 秒升至 7.63 秒，两组 OOM kill 均为 0。启动参数可以设置阈值。

含缓存的 DeepSeek 请求命中 2,304 个输入 token，同组 TTFT 仍高于另外两次请求。展示时将命中数和时延分别说明。当前实测覆盖远端 API 缓存，槽位调度使用模拟推理端点验证。 [缓存和前缀路由说明](verification.md#上下文与缓存)
