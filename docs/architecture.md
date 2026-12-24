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
    RUNNING --> WAITING_MESSAGE: 保存进度并释放 Worker
    WAITING_MESSAGE --> READY: 消息到达或重试
    WAITING_MESSAGE --> SUCCEEDED: 自适应模式完成末步收信
    WAITING_MESSAGE --> FAILED: 等待超时且用尽重试
    RUNNING --> READY: 失败且仍有重试预算
    RUNNING --> SUCCEEDED: 结果提交
    RUNNING --> FAILED: 尝试用尽
    WAITING --> SUSPENDED: 暂停
    READY --> SUSPENDED: 暂停
    RUNNING --> SUSPENDED: 冻结 Worker
    WAITING_MESSAGE --> SUSPENDED: 暂停等待
    SUSPENDED --> WAITING: 恢复依赖等待
    SUSPENDED --> READY: 恢复排队
    SUSPENDED --> RUNNING: 解冻 Worker
    SUSPENDED --> WAITING_MESSAGE: 恢复消息等待
    SUSPENDED --> FAILED: Worker 提前退出
    WAITING --> CANCELLED
    READY --> CANCELLED
    RUNNING --> CANCELLED
    WAITING_MESSAGE --> CANCELLED
    SUSPENDED --> CANCELLED
```

守护进程通过 SQLite WAL 保存事件和任务快照，派生节点与父节点完成状态在同一事务中提交。恢复按父子关系重建共享上下文，保留已完成节点的结果，重新执行中断尝试，最多额外恢复 `retries + 1` 次。Worker 绑定父进程退出信号。带 cgroup 的任务还会在恢复前清理事件中已记录的任务控制组。远程模型请求在结果提交前中断时可能再次调用，工具修复在临时副本中执行。

首次提交时，守护进程检查静态 `peer_exchange` 收发通道、成员资格和消息字段，并分析任务字段、资源上限、重复 ID、缺失依赖和环。依赖环检查沿边更新入度，动态派生沿用同一校验。上下文预校验使用原文 UTF-8 字节长度检查切片范围，无需分配 `memfd`。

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

每个工作流独享命名邮箱。每个收件箱限 8 条，整个工作流限 64 条待收消息，单条 JSON 消息限 32 KiB。运行时根据 Worker 会话确定发送者，检查双方的通道成员资格。默认按入队顺序交付。`recv.from` 选取指定成员最早的一条消息，其他成员的消息保持原有顺序。队列满时发送返回错误。单次接收超时可设为 0.05 至 600 秒，默认 2 秒，任务总预算也适用。终态释放收件箱。事件日志记录通道、双方、尝试次数和字节数，消息内容可能出现在任务结果和检查点中。

`always` 模式的 `peer_exchange` 在没有匹配消息时保存步骤、已读消息和最近的工具结果。Worker 退出并回收 cgroup 后，任务进入 `WAITING_MESSAGE`。消息到达时任务重新排队，新的 Worker 重新通过准入，从原步骤继续。切换保留原尝试编号和任务超时预算。Linux CPU 时间与地址空间限额按物理进程设置。

常驻模式将收发带来的邮箱变更和步骤游标、事件在同一 SQLite 事务中提交，提交成功后才回复 Worker。工具步骤完成后也要先存下结果才能进入下一步。恢复时从快照重建邮箱与游标，用绝对截止时间折算剩余预算。守护进程停机时间计入等待。测试覆盖消息已入队且 Worker 已退出、消息已确认但 Worker 仍运行两个崩溃点。旧快照缺少通信状态时中断的通信任务会失败。一次性 `agentos run` 没有持久化恢复。未提交的工具调用可能重跑，外部副作用仍需业务层幂等。

在 `fifo` 和 `aware` 下，按需模式 `--peer-wait on-demand` 先看 `recv.from`，未指定时尝试在双人通道推断唯一发送者。候选不唯一时保留阻塞接收。调度器复用派发时的资源准入判断，要求发送方处于 `READY`、当前无法准入，且扣除等待方的资源后可以准入。满足时才让出 Worker。等待期间每 25 毫秒复查，消息到达直接唤醒。让出后，调度器在当前工作流中优先选择可派发的发送方。存在逻辑循环时仍依靠超时和取消收敛。

`adaptive` 还会沿发送方的未完成依赖、下一层收信等待继续找就绪任务，遇到未限定来源的接收则检查通道内其他成员。访问集合防止搜索陷入环。末步仅剩收信的挂起者，由调度器复用邮箱取信、来源过滤和期望值校验，再把收信结果和状态写入同一检查点。仍有工具或其他步骤时恢复独立 Worker。

守护进程在一个 SQLite 事务中写入工作流和可选的 `--request-id`，初始化运行时并创建执行协程。同步启动失败时回滚两条记录，提交失败时还会取消已创建的任务。提交后的 Worker 执行失败由状态机记录。幂等比较时，新旧记录都按实际等待策略统一默认值与别名。相同请求 ID、工作流和有效参数复用已有记录，参数冲突返回错误。

`tool` 并发读取标准输出与标准错误，合计上限 48 KiB。成功时只解析标准输出中的 UTF-8 JSON 对象，非零退出时优先报告标准错误尾部。普通沙箱命令保留合并输出。

`cancel` 先持久化 `CANCELLING` 再取消运行协程，清理 Worker 后提交 `CANCELLED`。重启时会继续未完成的取消。`wait` 的客户端超时或断开不会取消后台执行。

工具沙箱从显式指定的项目目录复制普通文件，过滤符号链接、`.git`、`.env` 及工作产物，输入快照最多 64 MiB 和 10,000 个文件或目录。bubblewrap 在独立的 Linux 命名空间内只读挂入快照和系统运行库，在临时文件系统中执行检索、受限命令与验证。系统不向沙箱继承宿主环境变量。工作流可设置 `pids_max` 和 `io_max`，后者要求系统已委派 `io` 控制器。正常使用工具沙箱要求 `cpu`、`memory`、`pids` 委派齐全。

## 并发准入与上下文

守护进程对所有在线工作流执行全局 Worker、内存和模型并发准入，并允许提交时设定各工作流的并发上限。感知策略可优先选择传递依赖链更长的就绪节点，会在系统或委派 cgroup 的 PSI 高时减少新任务准入。FIFO 和感知策略使用相同的资源上限。工作流时间预算覆盖从提交到完成的时间。Token 预算按后端已报告用量扣减，达到额度后取消尚未开始的模型节点，已经发出的请求可继续产生费用。

[自适应调度器](../agentos/adaptive.py) 在共享的 `Capacity` 上协调多个选择 `adaptive` 的工作流。每次派发先筛选满足现有预算和资源约束的任务，再比较工作流的等待时间、消息交接和当前占用。内存高水位、硬限额、压力事件和 Worker 峰值决定并行上限。收紧时只限制后续派发，恢复时逐步增加名额。不同策略仍共享硬预算，旧策略不参与自适应排序。服务重启会重建队列和短期峰值统计。详见[算法、边界和复现实验](adaptive.md)。

PSI 使用系统与委派 cgroup 各自的 `some avg10` 读数，逐维取较高值。`some` 表示至少有一个任务在等待该资源的时间比例。CPU 或 I/O 越过阈值时，工具准入上限降至全局 Worker 数的一半，至少保留一个工具槽。内存越过阈值时，`aware` 等全局活动任务清空后再放行，`adaptive` 将新派发的并发上限收紧到 1。`fifo` 不按 PSI 降档。阈值通过 `--memory-pressure` 配置，默认 10%。[Linux PSI 文档](https://docs.kernel.org/accounting/psi.html)

`context_indices` 从继承的上下文块中选择子集。`context_windows` 以选中后的块索引指定 UTF-8 字节范围，支持零起点的半开区间 `[start, end)`。非压缩块用只读 `mmap` 选取所需字节，压缩块先解压再截取。`context_summary` 可生成事实、证据和待确认事项，下游通过依赖读取摘要，也可按需保留原始块。

对于多个独立推理地址，守护进程使用块哈希前缀树估算每个空闲后端的匹配长度。模型请求保持共享文本在任务私有字段之前，帮助后端复用预填充。前缀估计记录于 `model_route`，实际缓存 token 数以推理端点返回的 `model_usage` 为准。TTFT 从发起请求到首个可见文本片段计时。TPOT 用首末可见片段间隔和后端报告的输出 token 数估算。
