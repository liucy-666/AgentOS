# AgentOS 验证报告

## 平台和核心行为

| 阶段 | 已验证的交付 | 验证方式 |
| --- | --- | --- |
| 1 | Linux 双向 FD 传输，派生预算继承和模型 HTTP 兼容 | 超过 64 KiB 的 Worker 回传，以及九个上游结果汇入单个 Worker 的回归测试 |
| 2 | Unix Socket 在线控制、SQLite WAL 恢复、命名空间和 cgroup 沙箱 | 两个工作流并发，在线暂停、恢复、取消和改优先级，`SIGKILL` 后恢复 DAG，命名空间探针和实际 CPU 节流 |
| 3 | 上下文切片、模型后端路由、Token 用量和流式时延 | 嵌套切片测试，两槽位亲和测试，DeepSeek 实际流式请求 |
| 4 | 真实仓库修复、故障注入和原生 openEuler 内核验证 | `more-itertools` 全套测试，2 和 4 并发度下的实测，以及双平台集成测试 |
| 收尾回归 | 同级 Agent 通信、提交预校验、沙箱响应大小处理和 wheel 独立安装 | Coder 与 Reviewer 实时交换消息，拒绝非法 DAG，生成大文件的小补丁，分离安装环境运行两套演示 |

openEuler 24.03 LTS SP3 在 QEMU/KVM 中启动发行版内核 `6.6.0-132.0.0.111.oe2403sp3.x86_64`，启用 cgroup v2 与 `psi=1`，使用 Python 3.11.6 和 bubblewrap 0.8.0。Ubuntu 22.04 WSL2 使用内核 `6.6.87.2-microsoft-standard-WSL2`、Python 3.10.12 和 bubblewrap 0.6.1。两边均通过 systemd 委派执行 20 项测试，全部通过、无跳过。 [openEuler 日志](../ccfa-workfiles/checks/openeuler-native/native-tests-final.log) · [WSL2 日志](../ccfa-workfiles/checks/wsl-final-tests.log) · [wheel 安装验收](../ccfa-workfiles/checks/wheel-verification.log)

## 真实仓库修复

工作流固定到 `more-itertools v10.5.0`，在独立副本中注入 `take()` 多取一项的回归。守护进程并行定位源码、搜索相关声明和执行首次测试。首次测试报告 37 个失败、3 个错误和 1 个跳过。DeepSeek 根据输出提出补丁，沙箱在新的工作副本中应用补丁并复跑同一套 817 项测试，结果为 816 项通过、1 项跳过。在线流程共完成 7 个 Agent 节点，耗时 11.12 秒。 [上游版本](https://github.com/more-itertools/more-itertools/tree/v10.5.0) · [任务树](../ccfa-workfiles/checks/repair-online.klh689/tree.txt) · [补丁](../ccfa-workfiles/checks/repair-online.klh689/repair.patch) · [事件记录](../ccfa-workfiles/checks/repair-online.klh689/events.jsonl)

## 调度与进程开销

固定任务图由五个任务组成，使用同一份未注入回归的仓库。任务运行 `test_more` 或 `test_recipes`，并以依赖边连接关键路径。每个条件重复三次。总时间、关键节点时间和 PSS 峰值取各轮中位数。排队 P99 来自合并后的任务样本，采用最近秩定义。进程内存通过 `/proc/<pid>/smaps_rollup` 定期采集，覆盖可读的子进程并聚合到运行级。

### Ubuntu 22.04 WSL2

| 配置 | 并发上限 | 总耗时（s） | 关键节点完成（s） | 排队 P99（ms） | 峰值 PSS（MiB） |
| --- | ---: | ---: | ---: | ---: | ---: |
| Python asyncio 子进程 | 2 | 4.30 | 4.21 | 1649.81 | 88.0 |
| AgentOS FIFO | 2 | 4.92 | 4.73 | 1581.36 | 109.1 |
| AgentOS 感知 | 2 | 3.43 | 3.10 | 1610.62 | 136.1 |
| Python asyncio 子进程 | 4 | 2.72 | 2.60 | 0.01 | 109.2 |
| AgentOS FIFO | 4 | 3.44 | 3.25 | 0.08 | 166.8 |
| AgentOS 感知 | 4 | 3.43 | 3.22 | 0.60 | 163.8 |

并发上限为 2 时，感知策略比 FIFO 提前 1.63 秒完成关键节点，比 Python asyncio 总耗时低 20.2%。并发上限为 4 时，Python asyncio 总耗时最短。感知策略比该基线多用 0.72 秒和 54.6 MiB 峰值 PSS。 [WSL2 数据](../ccfa-workfiles/checks/repository-perf.json)

### openEuler 24.03 LTS SP3

| 配置 | 并发上限 | 总耗时（s） | 关键节点完成（s） | 排队 P99（ms） | 峰值 PSS（MiB） |
| --- | ---: | ---: | ---: | ---: | ---: |
| Python asyncio 子进程 | 2 | 3.31 | 3.25 | 1820.78 | 73.7 |
| AgentOS FIFO | 2 | 3.71 | 3.63 | 1496.23 | 117.7 |
| AgentOS 感知 | 2 | 2.99 | 2.18 | 1471.80 | 117.7 |
| Python asyncio 子进程 | 4 | 2.01 | 1.94 | 0.01 | 101.2 |
| AgentOS FIFO | 4 | 2.40 | 2.28 | 0.07 | 164.1 |
| AgentOS 感知 | 4 | 2.29 | 2.19 | 0.42 | 165.0 |

3 vCPU 的 openEuler 虚拟机使用从上游提交 `4998a257373f36e91edef7324572ed8df10f39d1` 导出的仓库。在 2 Worker 下，感知策略比 FIFO 提前 1.45 秒完成关键节点，总耗时比 asyncio 低 9.7%。两个环境都显示并发槽紧张时，提前启动关键路径节点能减少等待。任务图只有五个节点，4 Worker 已能容纳初始就绪任务，重排的空间缩小。AgentOS 与 asyncio 的差值包含隔离进程、工作区快照和调度开销，本实验把它们作为端到端总成本测量。 [openEuler 数据](../ccfa-workfiles/checks/openeuler-native/repository-perf.json) · [运行日志](../ccfa-workfiles/checks/openeuler-native/repository-perf.log)

![WSL2 和 openEuler 的任务总耗时及峰值 PSS](figures/scheduling.png)

## 上下文与缓存

四个 Worker 读取相同的约 1 MiB 文本，素材取自仓库测试源码并做重复扩展。三轮比较记录封存文件的载荷与进程树内存。 [数据](../ccfa-workfiles/checks/context-perf.json)

| 方式 | `memfd` 载荷（B） | 峰值 PSS（MiB） | 总耗时（ms） |
| --- | ---: | ---: | ---: |
| 独立块 | 4,194,304 | 72.3 | 829.12 |
| 共享块 | 1,048,576 | 69.2 | 786.87 |
| 共享加压缩 | 223,117 | 69.9 | 787.84 |

压缩大幅减少了封存载荷，三个条件的进程峰值 PSS 相差约 3 MiB。测试 Worker 启动时会物化收到的字节。

用 DeepSeek API 初次发送上下文、等待缓存，再发送相同或改动的前缀。相同前缀请求的 2,526 个输入 token 中有 2,304 个缓存命中，初次请求和改动前缀请求均为 0。三个请求的 TTFT 分别为 481、4,694、967 ms。这是一组三请求的缓存功能对照，延迟保留为服务端实际观测。 [模型用量](../ccfa-workfiles/checks/cache-usage.json) · [DeepSeek 缓存说明](https://api-docs.deepseek.com/guides/kv_cache/)

## 故障混合负载

用 4 个 Worker 执行 16 个真实测试任务。注入组额外加入一次异常重试、超时、CPU 超额和内存超额，各组执行三轮。两组各自的 48 个正常测试任务均成功。注入后总耗时中位数从 3.41 秒上升到 4.19 秒，正常节点的 READY 到完成 P99 从 3.32 秒上升到 4.10 秒。单独的故障恢复对照中，从第一次 Worker 退出到该节点完成重试为 268 ms。 [混合负载数据](../ccfa-workfiles/checks/stress-perf.json) · [恢复数据](../ccfa-workfiles/checks/repository-perf.json)

## openEuler 高 PSI 对照

在同一台 3 vCPU 虚拟机中，固定感知调度排序、4 Worker 上限、每个任务 192 MiB 和同一份仓库。每轮用 8 个 Agent 执行 `tests.test_more` 和 `tests.test_recipes`。单独施加 CPU 和内存压力，每个开关条件运行三轮，并交替两组的执行次序。CPU 压力来自同级 cgroup 中 6 个忙循环进程。内存压力来自同级 cgroup 反复触页的 112 MiB 分配，软限额为 64 MiB，硬限额为 256 MiB。开始计时前，目标 PSI 达到至少 25%，另一维低于默认准入阈值 10%。CPU 和内存组实测目标维的委派 scope `some avg10` 分别为 **76.59%–86.91%** 和 **59.15%–68.67%**。 [Linux PSI 文档](https://docs.kernel.org/accounting/psi.html) · [cgroup v2 内存控制](https://docs.kernel.org/admin-guide/cgroup-v2.html) · [采样与计数原始数据](../ccfa-workfiles/checks/openeuler-native/psi-perf-final.json)

| 压力 | PSI 准入 | 最大并发 | 总耗时中位数（s） | READY 到完成 P99（s） | 测试任务成功 | Worker OOM kill |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| CPU | 关闭 | 4 | 3.23 | 3.23 | 24/24 | 0 |
| CPU | 开启 | 2 | 4.14 | 4.20 | 24/24 | 0 |
| 内存 | 关闭 | 4 | 2.40 | 2.46 | 24/24 | 0 |
| 内存 | 开启 | 1 | 7.47 | 7.63 | 24/24 | 0 |

默认阈值在两组都降低了最大并发。内存策略等待现有任务结束后再准入，后续任务排队时间累积，P99 升幅更大。每组 P99 由 24 个成功任务按最近秩计算，对应当组最慢一项。该轮所有 scope 的 `oom` 和 `oom_kill` 计数增量均为 0。高 PSI 对照证明了限流生效，在这批未触及 OOM 的任务上代价是更长的尾延迟。

![高 PSI 时准入开关对任务 P99 和工具并发的影响](figures/psi.png)

## 复现入口

```bash
bash scripts/with-cgroup.sh python3 -B -m unittest discover -s tests -v
bash scripts/demo-repository.sh
bash scripts/with-cgroup.sh python3 -B -m benchmarks.repository_perf --out /tmp/repository-perf.json
python3 -B -m benchmarks.repository_perf --context-only --out /tmp/context-perf.json
bash scripts/with-cgroup.sh python3 -B -m benchmarks.repository_perf --stress-only --out /tmp/stress-perf.json
bash scripts/with-cgroup.sh python3 -B -m benchmarks.psi_perf --workspace /path/to/more-itertools --out /tmp/psi-perf.json
python3 -B -m benchmarks.cache_usage --out /tmp/cache-usage.json
```

上下文和混合故障对照在 WSL2 上执行。推理后端的缓存数据来自一组远程 API 请求，仍缺少多 GPU 槽位的实测。
