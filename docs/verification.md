# AgentOS 四阶段验证报告

## 平台和核心行为

| 阶段 | 已验证的交付 | 验证方式 |
| --- | --- | --- |
| 1 | Linux 双向 FD 传输，派生预算继承和模型 HTTP 兼容 | 超过 64 KiB 的 Worker 回传，以及九个上游结果汇入单个 Worker 的回归测试 |
| 2 | Unix Socket 在线控制、SQLite WAL 恢复、命名空间和 cgroup 沙箱 | 两个工作流并发，在线暂停、恢复、取消和改优先级，`SIGKILL` 后恢复 DAG，命名空间探针和实际 CPU 节流 |
| 3 | 上下文切片、模型后端路由、Token 用量和流式时延 | 嵌套切片测试，两槽位亲和测试，DeepSeek 实际流式请求 |
| 4 | 真实仓库修复、故障注入和原生 openEuler 内核验证 | `more-itertools` 全套测试，2 和 4 并发度下的实测，以及双平台集成测试 |

在 QEMU/KVM 虚拟机中启动了 openEuler 24.03 LTS SP3 的发行版内核 `6.6.0-132.0.0.111.oe2403sp3.x86_64`。虚拟机启用 cgroup v2，工具使用 bubblewrap 0.8.0。第二个环境为 Ubuntu 22.04 WSL2，内核 `6.6.87.2-microsoft-standard-WSL2`。两边都通过 systemd 委派各完成了 16 项自动化测试，无跳过。 [openEuler 日志](../ccfa-workfiles/checks/openeuler-native/native-tests.log)

## 真实仓库修复

工作流固定到 `more-itertools v10.5.0`，在独立副本中注入 `take()` 多取一项的回归。守护进程并行定位源码、搜索相关声明和执行首次测试。首次测试报告 37 个失败、3 个错误和 1 个跳过。DeepSeek 根据输出提出补丁，沙箱在新的工作副本中应用补丁并复跑同一套 817 项测试，结果为 816 项通过、1 项跳过。在线流程共完成 7 个 Agent 节点，耗时 11.12 秒。 [上游版本](https://github.com/more-itertools/more-itertools/tree/v10.5.0) · [任务树](../ccfa-workfiles/checks/repair-online.klh689/tree.txt) · [补丁](../ccfa-workfiles/checks/repair-online.klh689/repair.patch) · [事件记录](../ccfa-workfiles/checks/repair-online.klh689/events.jsonl)

## 调度与进程开销

固定任务图由五个任务组成，使用同一份未注入回归的仓库。任务运行 `test_more` 或 `test_recipes`，并以依赖边连接关键路径。每个条件重复三次。总时间、关键节点时间和 PSS 峰值取各轮中位数。排队 P99 来自合并后的任务样本，采用最近秩定义。进程内存通过 `/proc/<pid>/smaps_rollup` 定期采集，覆盖可读的子进程并聚合到运行级。

| 配置 | 并发上限 | 总耗时（s） | 关键节点完成（s） | 排队 P99（ms） | 峰值 PSS（MiB） |
| --- | ---: | ---: | ---: | ---: | ---: |
| Python asyncio 子进程 | 2 | 4.30 | 4.21 | 1649.81 | 88.0 |
| AgentOS FIFO | 2 | 4.92 | 4.73 | 1581.36 | 109.1 |
| AgentOS 感知 | 2 | 3.43 | 3.10 | 1610.62 | 136.1 |
| Python asyncio 子进程 | 4 | 2.72 | 2.60 | 0.01 | 109.2 |
| AgentOS FIFO | 4 | 3.44 | 3.25 | 0.08 | 166.8 |
| AgentOS 感知 | 4 | 3.43 | 3.22 | 0.60 | 163.8 |

并发上限为 2 时，感知策略将 AgentOS 的总耗时从 4.92 秒降到 3.43 秒，关键节点提前 1.63 秒结束，峰值 PSS 上升。并发上限为 4 时，两种 AgentOS 策略耗时接近，直接启动子进程的 Python 基线耗时和 PSS 均更低。Python 基线执行相同测试命令，AgentOS 的耗时还包含工作区快照和沙箱启动。 [数据](../ccfa-workfiles/checks/repository-perf.json)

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

## 复现入口

```bash
bash scripts/with-cgroup.sh python3 -B -m unittest discover -s tests -v
bash scripts/demo-repository.sh
bash scripts/with-cgroup.sh python3 -B -m benchmarks.repository_perf --out /tmp/repository-perf.json
python3 -B -m benchmarks.repository_perf --context-only --out /tmp/context-perf.json
bash scripts/with-cgroup.sh python3 -B -m benchmarks.repository_perf --stress-only --out /tmp/stress-perf.json
python3 -B -m benchmarks.cache_usage --out /tmp/cache-usage.json
```

性能矩阵在 WSL2 上单机执行。高 PSI 条件下的扩展性、更大规模的工作流、不同推理 GPU 的实际槽位缓存收益需要另行测量。
