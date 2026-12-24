# 工作槽不足时怎样调度

在[双人评审](../examples/peer_review.json)里，`coder` 发出提案后需要等待 `reviewer` 的意见。若两者共用一个工作槽，接收方占着工作槽等待会让发送方没有机会运行。`on-demand` 在这种情况下保存接收进度并释放资源，消息到达后再恢复。

## 复现一次让位

```bash
out=$(mktemp -d build/schedule.XXXXXX)
build/agentos run examples/peer_review.json --workers 2 --memory-mib 192 \
  --policy adaptive --memory-pressure 0 --events "$out/pressure.jsonl" > "$out/result.json"
jq '.counts' "$out/result.json"
jq -c 'select(.event=="admission" or .event=="peer_yield" or .event=="peer_recv") |
  {seq,event,id,limit,reason,channel,sender}' "$out/pressure.jsonl"
```

阈值 0 会使非负的内存 PSI 采样值触发限流。即使配置了两个工作槽，`admission.limit` 也会降到 1。应看到 `peer_yield`，并在汇总里看到两个成功任务。该命令用于稳定复现限流路径，不能据此推断机器实际存在内存压力。

## 如何选择策略

| 策略 | 排序和并发控制 | 默认接收策略 |
| --- | --- | --- |
| `fifo` | 先选就绪时间最早且满足资源约束的任务，使用静态容量 | `block` |
| `aware` | 结合优先级、等待时间、依赖深度和续跑状态。内存、CPU、I/O 的 PSI 任一达到阈值时将并发限制到 1 | `block` |
| `adaptive` | 默认沿依赖和消息等待关系继承优先级，优先处理持续就绪满一秒的任务，结合内存余量和压力调整上限 | `on-demand` |

`block` 等待期间保留工作槽。`always` 在接收不到消息时立即让位。`on-demand` 检查候选发送者是否就绪、让位后是否满足容量，以及当前策略的动态并发上限。`on-demand` 会沿候选发送者尚未完成的依赖向上找已就绪节点。多方通道中建议用 `from` 表达希望接收的发送者。若业务本身形成循环等待，仍可能超时。

## 间接依赖与按需让位

在[四任务评审](../examples/dependency_review.json)里，组长先等评审员回信。评审员依赖校验，校验依赖取数。调度器从符合通道和发送者条件的候选出发，广度优先遍历未完成的前置依赖。注册时解析依赖指针，单次查找中每个节点至多入队一次，菱形依赖也只检查一次共享前驱。

对于就绪任务，在同一资源快照中先核算当前是否可运行，再扣除等待者持有的资源重新核算。只有释放后才满足条件时触发按需让位。探测过程不会更新压力恢复计时或预订资源。自适应策略给找出的候选加权，实际调度仍检查资源上限。纯消息循环没有可推进的前置任务，仍依靠接收超时终止。

`peer_yield` 中的 `path` 按发送者到就绪前驱的方向排列，`target` 是本次希望解锁的节点。用[控制台](console.md)可从事件回到对应的任务和调度序号。

## 优先级反转与继承

[单槽评审](../examples/priority_review.json)有七个任务。组长的基础优先级为 10，评审、校验、取数各为 −10，三个独立后台任务各为 6。组长要收到评审回信才能完成。即便让出了工作槽，取数原来的排序分数也可能低于后台任务，导致高优先级的组长间接等在队尾。

`adaptive` 默认启用优先级继承。关闭时仍然按需让位，仍然保留发送者和让位目标的加分。可用下面的命令采集对照日志。

```bash
out=$(mktemp -d build/priority.XXXXXX)
for mode in off on; do
  build/agentos run examples/priority_review.json --workers 1 --memory-mib 512 \
    --policy adaptive --priority-inheritance "$mode" --events "$out/$mode.jsonl" > "$out/$mode.json"
  jq -c 'select(.event=="dispatch") | {id,base_priority,effective_priority,inheritance_path,without_inheritance}' "$out/$mode.jsonl"
done
```

### 谁能继承优先级

1. 调度器先收集本轮完成和到达的消息，再检查前置任务与邮箱。任务在输入文件中的先后顺序不影响本轮能否看到已完成的前驱。
2. 尚未满足依赖的任务将优先级传给未完成的前驱。已开始等待消息的任务将优先级传给候选发送者。候选的剩余步骤必须包含同一通道、发给该接收者的 `send`，还须符合 `from` 筛选。未指定发送者时，可能有多个符合条件的候选。已有匹配消息时停止传递。
3. [优先级计算](../src/priority.c)按基础优先级从 10 到 −10 分层，同层起点一起入队。沿等待关系只传递更高的值。多条路径合流取最高值，每轮每个活动任务至多展开一次。有效优先级和路径只属于本轮，暂停、终止或调整优先级会改变下一轮计算。消息环不会引起无限传递，无法推进的通信仍按接收超时处理。
4. 硬预算允许的就绪任务才参与竞争。连续就绪至少一秒的任务中，先选就绪时间最早的。其余任务按有效优先级每级 10 分、等待每秒 4 分、依赖深度每层扣 0.1 分排序。续跑加 50 分，匹配的发送者或让位目标加 120 分，后者在同轮最多加一次。分数相同时保留任务登记顺序。最终分配仍要通过压力和内存余量检查。

这一机制只在同一工作流内生效，不会抢占正在运行的进程。任务的基础优先级继续由工作流和 `reprioritize` 控制。检查点保存就绪等待时长，恢复后重新计算优先级，停机时间不计入就绪等待。

### 如何验证排序确实改变

取数获得工作槽时，`dispatch.inheritance_path` 应为 `["lead","reviewer","check","fetch"]`。路径从等待者指向实际获选的任务。基础优先级保留 −10，本次有效优先级为 10。

`without_inheritance` 只在两个候选不同的情况下出现。它使用相同的候选集和时间读数，比较只取消继承后本轮会排第一的任务。关闭继承后的整个执行顺序需要单独运行才能观察，见[配对基准](baselines.md#单槽优先级对照)。

## 如何读调度记录

1. `dispatch` 记录当前占用、内存预留、模型槽和三类压力。所有策略都必须满足资源池和工作流硬约束。
2. 启用 cgroup 后，运行时读取本级与祖先的 `memory.current`、`memory.max` 和 `memory.high`，取最小可用余量。`free_mib` 为空表示没有可用的限额读数。
3. `adaptive` 对普通任务和工具类任务分别保存最近 16 个可用的 `memory.peak` 样本。估算以 32 或 64 MiB 为起点，取历史峰值的 1.25 倍与起点中的较大值，再限制到任务声明的内存。余量计算还会保留至少 8 MiB 或限额的 5%。
4. 内存 PSI 到阈值或监测到相关内存事件增加时收紧并发。压力缓解后每隔至少 250 毫秒增加一个工作槽。`admission.reason` 可以是 `capacity`、`headroom`、`memory_pressure` 或 `recovery`。
5. 守护进程调度多个工作流时，优先检查当前没有活动任务、离上次获得工作槽最久的自适应工作流。

实现见 [runtime.c](../src/runtime.c)、[resources.c](../src/resources.c) 和 [peer.c](../src/peer.c)。运行 `bash scripts/compare-adaptive.sh build/adaptive-run` 可以用同一批数据对比三种策略，输出目录必须尚未存在。详见[基准说明](baselines.md)。本目录原有的 `adaptive*.html` 和 `adaptive*.csv` 记录迁移前的历史实验。
