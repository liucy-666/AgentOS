# AgentOS 系统设计

```mermaid
flowchart LR
    CLI[agentctl] -->|Unix 域 Socket| Scheduler[agentosd 调度与控制]
    Scheduler <-->|检查点与事件| State[(SQLite WAL)]
    Scheduler <-->|控制帧与 memfd 描述符| Worker[独立 Worker]
    Worker -->|工具任务| Sandbox[Linux 命名空间与 cgroup]
    Worker -->|模型任务| Backend[Chat Completions 推理端点]
    Backend -->|流式文本与用量| Worker
    Scheduler -->|选取空闲后端| Prefix[前缀树]
```

## Agent 控制块与恢复

控制块记录任务描述、父节点、依赖、状态、尝试次数、预算、上下文引用和结果。节点从 `WAITING` 进入 `READY`，资源准入后进入 `RUNNING`。操作员可以暂挂或恢复待运行和运行中的节点。取消、失败和跳过沿依赖边传播，独立节点继续调度。Linux cgroup 可冻结工作单元，未配置 cgroup 的可信 Worker 使用进程组信号暂停和恢复。

守护进程通过 SQLite WAL 保存事件和任务快照，派生节点与父节点完成状态在同一事务中提交。恢复按父子关系重建共享上下文，保留已完成节点的结果，重新执行中断尝试，最多额外恢复 `retries + 1` 次。Worker 绑定父进程退出信号。带 cgroup 的任务还会在恢复前清理事件中已记录的任务控制组。远程模型请求在结果提交前中断时可能再次调用，工具修复在临时副本中执行。

## 通信与工具隔离

客户端通过用户私有 Unix 域 Socket 发送换行分隔的 JSON。`watch` 从指定事件序号续读，在线收到 Worker 的文本进度和模型用量。Worker 使用 `SOCK_SEQPACKET` 与运行时通信，控制帧上限 64 KiB。超过 16 KiB 的请求参数、依赖结果或回复以封存 `memfd` 传入，JSON 载荷上限 16 MiB。接收端校验文件大小、封存标志和描述符数，再读取内容。大载荷省去 Socket 内联传输，JSON 解码仍需物化数据。

工具沙箱从显式指定的项目目录复制普通文件，过滤符号链接、`.git`、`.env` 及工作产物，输入快照最多 64 MiB 和 10,000 个文件或目录。bubblewrap 在独立的 Linux 命名空间内只读挂入快照和系统运行库，在临时文件系统中执行检索、受限命令与验证。系统不向沙箱继承宿主环境变量。工作流可设置 `pids_max` 和 `io_max`，后者要求系统已委派 `io` 控制器。正常使用工具沙箱要求 `cpu`、`memory`、`pids` 委派齐全。

## 并发准入与上下文

守护进程对所有在线工作流执行全局 Worker、内存和模型并发准入，并允许提交时设定各工作流的并发上限。感知策略可优先选择传递依赖链更长的就绪节点，会在系统或委派 cgroup 的 PSI 高时减少新任务准入。FIFO 和感知策略使用相同的资源上限。工作流时间预算覆盖从提交到完成的时间。Token 预算按后端已报告用量扣减，达到额度后取消尚未开始的模型节点，已经发出的请求可继续产生费用。

`context_indices` 从继承的上下文块中选择子集。`context_windows` 以选中后的块索引指定 UTF-8 字节范围，支持零起点的半开区间 `[start, end)`。非压缩块用只读 `mmap` 选取所需字节，压缩块先解压再截取。`context_summary` 可生成事实、证据和待确认事项，下游通过依赖读取摘要，也可按需保留原始块。

对于多个独立推理地址，守护进程使用块哈希前缀树估算每个空闲后端的匹配长度。模型请求保持共享文本在任务私有字段之前，帮助后端复用预填充。前缀估计记录于 `model_route`，实际缓存 token 数以推理端点返回的 `model_usage` 为准。TTFT 从发起请求到首个可见文本片段计时。TPOT 用首末可见片段间隔和后端报告的输出 token 数估算。
