# AgentOS C 版演示提纲

现场可先打开[运行时控制台](console.md)对比单槽阻塞、间接依赖让位和双槽并行。以下演示从项目根目录开始。运行 `make -j2`，再用 `out=$(mktemp -d build/show.XXXXXX)` 创建证据目录。以下四步可以离线完成，无需密钥或沙箱权限。

## 开场演示 · 为什么把 C2 送到 B1

打开控制台，逐行点最后一张 C2 卡片。可以这样讲。

> 三组请求相同。只看负载时，70 次请求里有 10 次碰巧找到了相同前缀。把上次请求也作为参考，匹配次数达到 30。让调度器再往前看几条，就能找到被 B2 隔开的 C1，匹配次数达到 40。有过相同输入，模型服务就有机会复用缓存。为了防止缓存已经失效，我们仍按完整请求预留容量。

这里展示的是[离线路由实验](inference.md)。只有服务实际上报的缓存计数才能用于汇报命中率。若要说明过载处理，可展示本机 HTTP 集成测试中第一个后端返回 429、请求通过重试转向第二个后端的过程。

## 让位后，谁先用这个槽

切换到「单槽评审」，先展示两条完整的调度顺序。点击「关闭继承」里的取数，再点「开启继承」里的取数。可以这样讲。

> 组长的优先级最高，但它只能等评审回信。评审要先拿到校验和取数结果。关闭继承时，组长让出的工作槽先被三个后台任务占用。开启继承后，调度器把组长的优先级沿等待链传下去，让取数先运行。两边都只用一个工作槽，也都完成了七个任务。我们想缩短的是组长等回信的时间。

在[一次 Linux 实测](baselines.md#一次实测)中，组长等待中位数从 69.62 ms 降到 6.54 ms，整体耗时中位数分别为 70.82 ms 和 71.29 ms。控制台显示的是各一次独立回放，计时读数可能不同。可用[配对基准](baselines.md#单槽优先级对照)复核。汇报时同时展示组长等待和全部任务完工的时间，避免把这个结果外推为所有负载的吞吐收益。

## 1. 只给一个工作槽，三个人怎么协作

```bash
build/agentos run examples/team_review.json --workers 1 --memory-mib 96 \
  --policy adaptive --events "$out/team.jsonl" > "$out/team.json"
jq '.counts, .states.lead.result.received' "$out/team.json"
jq -c 'select(.event=="peer_yield" or .event=="peer_recv") | {seq,event,id,sender}' "$out/team.jsonl"
```

测试员先发信，组长等评审员，运行时保留未匹配的信件并允许其他任务执行。组长依次读到 `reviewer` 和 `tester` 的消息。检查三个任务都成功，并结合事件序号说明执行顺序与接收顺序可以不同。

## 2. 哪个任务失败，谁负责修正

```bash
build/agentos run examples/unicode_repair.json --policy aware --events "$out/fix.jsonl" > "$out/fix.json"
build/agentos pstree "$out/fix.jsonl"
build/agentos inspect "$out/fix.jsonl" audit | jq '.worker_exits | map(.returncode)'
jq '.states.verify.result.passed, .states["verify-repair"].result.passed' "$out/fix.json"
jq -r '.states.integrate.result.patch' "$out/fix.json" | git apply --check
```

`audit` 首次以 42 退出，重新执行后返回 0。`verify` 正常执行完毕，但报告候选方案没有通过用例。它创建修复任务，`verify-repair` 检查第二个方案。区分执行失败和业务检查不通过，有助于解释为什么最终 9 个节点都能成功。

## 3. 一个进程崩溃后，其他任务怎样继续

```bash
rc=0
build/agentos run examples/failure_isolation.json --events "$out/fail.jsonl" > "$out/fail.json" || rc=$?
test "$rc" -eq 1
jq -e '.counts == {"SUCCEEDED":4,"FAILED":3,"SKIPPED":1}' "$out/fail.json"
build/agentos ps "$out/fail.jsonl"
```

永久失败、墙钟超时和耗尽 CPU 预算各造成一次失败。依赖永久失败任务的节点被跳过。内存探针验证超额分配被拒绝，独立分支仍能完成。

## 4. 如何证明上下文发生了共享

```bash
build/agentos context "$out/fix.jsonl"
build/agentbench context
build/agentbench context --no-compression
```

先比较 `logical_bytes_with_independent_copies` 与 `unique_logical_bytes` 观察共享，再用 `stored_payload_bytes` 看实际存储的载荷。两次基准都保留去重，只有压缩开关发生变化。不要把载荷减少的比例直接当成系统内存节省比例。

## 进一步展示

- 需要在线控制时，按[使用指南](user-guide.md)启动服务，执行 `agentctl watch`、`inspect` 和 `top --once`。重启恢复由[集成测试](../tests/integration.c)覆盖。
- 需要展示公开数据时，按[基准说明](baselines.md)准备缓存。Telecom 检查 89 项断言。Retail 将整轮回放完成数和最终状态一致数分别列出。
- 需要现场展示真实编译、模型提案和隔离验证时，先检查[环境条件](verification.md)。离线 Unicode 用例采用固定候选方案，不能用来推断外部模型能力。
