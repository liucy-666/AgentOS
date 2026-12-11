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

```mermaid
stateDiagram-v2
    [*] --> WAITING
    WAITING --> READY: 依赖全部成功
    WAITING --> SKIPPED: 依赖失败或取消
    READY --> RUNNING: 资源准入
    RUNNING --> READY: 失败且仍有重试预算
    RUNNING --> SUCCEEDED: 结果提交
    RUNNING --> FAILED: 尝试用尽
    WAITING --> SUSPENDED: 暂停
    READY --> SUSPENDED: 暂停
    RUNNING --> SUSPENDED: 冻结 Worker
    SUSPENDED --> WAITING: 恢复依赖等待
    SUSPENDED --> READY: 恢复排队
    SUSPENDED --> RUNNING: 解冻 Worker
    SUSPENDED --> FAILED: Worker 提前退出
    WAITING --> CANCELLED
    READY --> CANCELLED
    RUNNING --> CANCELLED
    SUSPENDED --> CANCELLED
```

守护进程通过 SQLite WAL 保存事件和任务快照，派生节点与父节点完成状态在同一事务中提交。恢复按父子关系重建共享上下文，保留已完成节点的结果，重新执行中断尝试，最多额外恢复 `retries + 1` 次。Worker 绑定父进程退出信号。带 cgroup 的任务还会在恢复前清理事件中已记录的任务控制组。远程模型请求在结果提交前中断时可能再次调用，工具修复在临时副本中执行。

首次提交时，守护进程先分析任务字段、资源上限、重复 ID、缺失依赖和环。依赖环检查沿边更新入度，动态派生沿用同一校验。上下文预校验使用原文 UTF-8 字节长度检查切片范围，无需分配 `memfd`。

## 通信与工具隔离

客户端通过用户私有 Unix 域 Socket 发送换行分隔的 JSON。`watch` 从指定事件序号续读，在线收到 Worker 的文本进度和模型用量。Worker 使用 `SOCK_SEQPACKET` 与运行时通信，控制帧上限 64 KiB。超过 16 KiB 的请求参数、依赖结果或回复以封存 `memfd` 传入，JSON 载荷上限 16 MiB。接收端校验文件大小、封存标志和描述符数，再读取内容。大载荷省去 Socket 内联传输，JSON 解码仍需物化数据。

```mermaid
sequenceDiagram
    participant C as Coder Worker
    participant R as Runtime 与命名通道
    participant V as Reviewer Worker
    V->>R: peer recv
    Note over R,V: 等待消息，Worker 超时预算继续计时
    C->>R: peer send 元数据与 SCM_RIGHTS
    Note over C,R: 大消息放在封存的 memfd，控制帧只含文件大小及描述符
    R-->>C: peer_reply queued
    R-->>V: peer_reply 发送者与消息
    V->>R: peer send 评审意见
    C->>R: peer recv
    R-->>C: peer_reply 评审意见
```

| 帧 | 数据与作用 |
| --- | --- |
| 引导帧 | 任务 ID、操作与预算，另传上下文描述符及参数与依赖结果 |
| `limits`、`metric`、`progress` | Worker 限额、模型用量和进度通知 |
| `peer`、`peer_reply` | 成员发送、限时接收、入队确认与错误 |
| `result` | Worker 最终结果以及可选的派生任务 |

命名通道使用每工作流独立的内存邮箱，每个收件箱限 8 条，整个工作流限 64 条待收消息，单条 JSON 消息限 32 KiB。运行时根据 Worker 会话确定发送者，检查发送方和接收方是否同属一个通道。每个收件箱按入队顺序交付。队列满时发送返回错误，接收等待最多 5 秒。任务进入终态会释放其收件箱。消息保存在内存，守护进程恢复后从空邮箱开始，入队确认仅表示运行时已接收，重试可能使业务消息再次发送。事件日志记录通道、通信双方、尝试次数和消息大小，任务也可以显式把接收数据写入自己的结果。需要等待彼此消息的任务要提供足够的并发资源，可用示例中的 2 个 Worker 和 FIFO 策略演示。

工具沙箱从显式指定的项目目录复制普通文件，过滤符号链接、`.git`、`.env` 及工作产物，输入快照最多 64 MiB 和 10,000 个文件或目录。bubblewrap 在独立的 Linux 命名空间内只读挂入快照和系统运行库，在临时文件系统中执行检索、受限命令与验证。系统不向沙箱继承宿主环境变量。工作流可设置 `pids_max` 和 `io_max`，后者要求系统已委派 `io` 控制器。正常使用工具沙箱要求 `cpu`、`memory`、`pids` 委派齐全。

## 并发准入与上下文

守护进程对所有在线工作流执行全局 Worker、内存和模型并发准入，并允许提交时设定各工作流的并发上限。感知策略可优先选择传递依赖链更长的就绪节点，会在系统或委派 cgroup 的 PSI 高时减少新任务准入。FIFO 和感知策略使用相同的资源上限。工作流时间预算覆盖从提交到完成的时间。Token 预算按后端已报告用量扣减，达到额度后取消尚未开始的模型节点，已经发出的请求可继续产生费用。

PSI 使用系统与委派 cgroup 各自的 `some avg10` 读数，逐维取较高值。`some` 表示至少有一个任务在等待该资源的时间比例。CPU 或 I/O 越过阈值时，工具准入上限降至全局 Worker 数的一半，至少保留一个工具槽。内存越过阈值时，已有任务先执行，等全局活动任务清空后再放行。阈值通过 `--memory-pressure` 配置，默认 10%。[Linux PSI 文档](https://docs.kernel.org/accounting/psi.html)

`context_indices` 从继承的上下文块中选择子集。`context_windows` 以选中后的块索引指定 UTF-8 字节范围，支持零起点的半开区间 `[start, end)`。非压缩块用只读 `mmap` 选取所需字节，压缩块先解压再截取。`context_summary` 可生成事实、证据和待确认事项，下游通过依赖读取摘要，也可按需保留原始块。

对于多个独立推理地址，守护进程使用块哈希前缀树估算每个空闲后端的匹配长度。模型请求保持共享文本在任务私有字段之前，帮助后端复用预填充。前缀估计记录于 `model_route`，实际缓存 token 数以推理端点返回的 `model_usage` 为准。TTFT 从发起请求到首个可见文本片段计时。TPOT 用首末可见片段间隔和后端报告的输出 token 数估算。
