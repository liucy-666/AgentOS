# AgentOS 验证报告

当前测试集共 56 项，其中 3 项覆盖原始目标传递、工具授权边界和两个命令入口的混合分支执行。下文保留各版本当时的实测结果。标为本地离线归档的路径相对于仓库根目录，Git 检出不包含这些文件。

## 提交 `75ce92a` 的用户验收

Ubuntu 24.04 WSL2、Python 3.12.3、用户级 systemd 委派及 bubblewrap 环境下，**53 项测试全部通过，零跳过，耗时 28.589 秒**。本次未重跑原生 openEuler 及完整的跨框架性能矩阵。以下命令适用于用户管理器已获得 `cpu memory pids` 委派的环境。

```bash
systemd-run --user --scope -p Delegate=yes bash scripts/with-cgroup.sh --inside python -B -m unittest discover -s tests -v
```

- 单 Worker 三人协作在 `fifo`、`aware` 和 `adaptive` 配合 `on-demand` 时均完成 3/3。Unicode 修复完成 9/9，`audit` 第二次成功。故障隔离示例中 4 项成功、3 项预设失败、1 项跳过。
- 在线控制覆盖暂停、恢复、调整优先级、终止、取消及幂等重试。四个并发自适应工作流全部完成。`memory.high` 依次为 512、72、512 MiB 时，峰值并发为 2、1、2，18 项均成功，零 OOM。
- 本地固定响应端点提供预设补丁，修复流程完成 7 个节点。这次只验证协议和工具执行。下表选取真实模型验收中的三个场景。

### DeepSeek 真实模型验收

使用 `deepseek-flash`，按 `model_usage` 事件统计，表中三个场景合计 10 次生成、13,149 Tokens。每个场景运行一次，耗时取末条工作流事件，提示词和任务结构有差异。

| 任务 | 请求 | Tokens | 秒 | 复核结果 |
|---|---:|---:|---:|---|
| 单机 Unicode 分析 | 4 | 3,761 | 6.26 | 两个分析分支完成，核对了主要示例 |
| 以附件提供八行文本并要求逐行复核去重结果 | 5 | 8,533 | 7.31 | 行号与脚本输出一致 |
| 工具计算后由模型解释 | 1 | 855 | 1.03 | 与脚本实际输出一致 |

本轮离线记录为 `AgentOS-75ce92a-验收记录.zip` 和 `AgentOS-DeepSeek-75ce92a.zip`，存放在本机仓库的上一级目录，未随 Git 分发。分别解压后可用 `sha256sum -c SHA256SUMS` 检查。

## 0.4.0 自适应调度（原始验收）

Ubuntu 22.04 WSL2 委派 cgroup 下，Python 3.11.17 的 45 项测试全部通过，无跳过。新增验证包含等待者取消、发送者依赖、多方通信、收信预期不符、服务崩溃后的恢复、内存反馈和对照数据校验。在临时目录离线安装 0.4.0 wheel 后，使用 Python 3.10.12 从源码目录外运行 `team_review.json`，1 个 Worker 完成 3 个 Agent。此轮未重新验证原生 openEuler。

[Telecom 资源对照](adaptive.md)包含 64 组主实验、8 组换序复测和 3 组消融。另有一组运行中改变 `memory.high` 的验证。原始数据、日志、安装包和带 SHA-256 清单的 `AgentOS-Adaptive-evidence.zip` 位于本机 `ccfa-workfiles/checks/adaptive/`，不进入 Git。

## 0.3.0 用户版

Ubuntu 22.04 WSL2 与 openEuler 24.03 LTS SP3 的原生发行版内核各通过 31 项测试，均无跳过。新增验收覆盖用户脚本与依赖结果、三人通道按来源接收、提交去重、客户端超时和工作流取消。两项故障测试直接杀掉服务，分别检查已停放的接收方和已确认发送的运行中 Worker。重启后两种情形都只发出预期的三条业务消息。

在全新 Python 3.11 环境中安装 wheel，离开源码目录，启动临时守护进程。`agentctl check` 对 more-itertools v10.5.0 的 817 个用例得到 816 通过、1 跳过，对已注入回归的副本得到 37 失败、3 错误、1 跳过，客户端分别返回 0 和 1。另用 systemd 临时服务验证 `--systemd` 的 cgroup 委派、SDK 示例和重复请求 ID。没有为当前用户启用常驻自启动。

[τ-bench 对照及复现说明](baselines.md)覆盖公开零售任务、三套框架、两种 AIOS 工具队列、经典 CFS 和 cgroup v2。[离线交互报告](retail-report.html)可切换 Worker 数、系统指标和任务编号。证据目录为 `ccfa-workfiles/checks/user-runtime/`。下文保留早期版本和独立实验的原始口径。

## 平台和核心行为

| 阶段 | 已验证的交付 | 验证方式 |
| --- | --- | --- |
| 1 | Linux 双向 FD 传输，派生预算继承和模型 HTTP 兼容 | 超过 64 KiB 的 Worker 回传，以及九个上游结果汇入单个 Worker 的回归测试 |
| 2 | Unix Socket 在线控制、SQLite WAL 恢复、命名空间和 cgroup 沙箱 | 两个工作流并发，在线暂停、恢复、取消和改优先级，`SIGKILL` 后恢复 DAG，命名空间探针和实际 CPU 节流 |
| 3 | 上下文切片、模型后端路由、Token 用量和流式时延 | 嵌套切片测试，两槽位亲和测试，DeepSeek 实际流式请求 |
| 4 | 真实仓库修复、故障注入和原生 openEuler 内核验证 | `more-itertools` 全套测试，2 和 4 并发度下的实测，以及双平台集成测试 |
| 收尾回归 | 同级 Agent 通信、提交预校验、沙箱响应大小处理和 wheel 独立安装 | Coder 与 Reviewer 实时交换消息，拒绝非法 DAG，生成大文件的小补丁，分离安装环境运行两套演示 |

openEuler 24.03 LTS SP3 在 QEMU/KVM 中启动发行版内核 `6.6.0-132.0.0.111.oe2403sp3.x86_64`，启用 cgroup v2 与 `psi=1`，使用 Python 3.11.6 和 bubblewrap 0.8.0。Ubuntu 22.04 WSL2 使用内核 `6.6.87.2-microsoft-standard-WSL2`、Python 3.10.12 和 bubblewrap 0.6.1。两边均通过 systemd 委派执行 20 项测试，全部通过、无跳过。 openEuler 日志（本地离线归档 `ccfa-workfiles/checks/openeuler-native/native-tests-final.log`） · WSL2 日志（本地离线归档 `ccfa-workfiles/checks/wsl-final-tests.log`） · wheel 安装验收（本地离线归档 `ccfa-workfiles/checks/wheel-verification.log`）

## 真实仓库修复（历史演示）

工作流固定到 `more-itertools v10.5.0`，在独立副本中注入 `take()` 多取一项的回归。守护进程并行定位源码、搜索相关声明和执行首次测试。首次测试报告 37 个失败、3 个错误和 1 个跳过。DeepSeek 根据输出提出补丁，沙箱在新的工作副本中应用补丁并复跑同一套 817 项测试，结果为 816 项通过、1 项跳过。在线流程共完成 7 个 Agent 节点，耗时 11.12 秒。 [上游版本](https://github.com/more-itertools/more-itertools/tree/v10.5.0) · 任务树（本地离线归档 `ccfa-workfiles/checks/repair-online.klh689/tree.txt`） · 补丁（本地离线归档 `ccfa-workfiles/checks/repair-online.klh689/repair.patch`） · 事件记录（本地离线归档 `ccfa-workfiles/checks/repair-online.klh689/events.jsonl`）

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

并发上限为 2 时，感知策略比 FIFO 提前 1.63 秒完成关键节点，比 Python asyncio 总耗时低 20.2%。并发上限为 4 时，Python asyncio 总耗时最短。感知策略比该基线多用 0.72 秒和 54.6 MiB 峰值 PSS。 WSL2 数据（本地离线归档 `ccfa-workfiles/checks/repository-perf.json`）

### openEuler 24.03 LTS SP3

| 配置 | 并发上限 | 总耗时（s） | 关键节点完成（s） | 排队 P99（ms） | 峰值 PSS（MiB） |
| --- | ---: | ---: | ---: | ---: | ---: |
| Python asyncio 子进程 | 2 | 3.31 | 3.25 | 1820.78 | 73.7 |
| AgentOS FIFO | 2 | 3.71 | 3.63 | 1496.23 | 117.7 |
| AgentOS 感知 | 2 | 2.99 | 2.18 | 1471.80 | 117.7 |
| Python asyncio 子进程 | 4 | 2.01 | 1.94 | 0.01 | 101.2 |
| AgentOS FIFO | 4 | 2.40 | 2.28 | 0.07 | 164.1 |
| AgentOS 感知 | 4 | 2.29 | 2.19 | 0.42 | 165.0 |

3 vCPU 的 openEuler 虚拟机使用从上游提交 `4998a257373f36e91edef7324572ed8df10f39d1` 导出的仓库。在 2 Worker 下，感知策略比 FIFO 提前 1.45 秒完成关键节点，总耗时比 asyncio 低 9.7%。两个环境都显示并发槽紧张时，提前启动关键路径节点能减少等待。任务图只有五个节点，4 Worker 已能容纳初始就绪任务，重排的空间缩小。AgentOS 与 asyncio 的差值包含隔离进程、工作区快照和调度开销，本实验把它们作为端到端总成本测量。 openEuler 数据（本地离线归档 `ccfa-workfiles/checks/openeuler-native/repository-perf.json`） · 运行日志（本地离线归档 `ccfa-workfiles/checks/openeuler-native/repository-perf.log`）

![WSL2 和 openEuler 的任务总耗时及峰值 PSS](figures/scheduling.png)

## 上下文与缓存

四个 Worker 读取相同的约 1 MiB 文本，素材取自仓库测试源码并做重复扩展。三轮比较记录封存文件的载荷与进程树内存。 数据（本地离线归档 `ccfa-workfiles/checks/context-perf.json`）

| 方式 | `memfd` 载荷（B） | 峰值 PSS（MiB） | 总耗时（ms） |
| --- | ---: | ---: | ---: |
| 独立块 | 4,194,304 | 72.3 | 829.12 |
| 共享块 | 1,048,576 | 69.2 | 786.87 |
| 共享加压缩 | 223,117 | 69.9 | 787.84 |

压缩大幅减少了封存载荷，三个条件的进程峰值 PSS 相差约 3 MiB。测试 Worker 启动时会物化收到的字节。

用 DeepSeek API 初次发送上下文、等待缓存，再发送相同或改动的前缀。相同前缀请求的 2,526 个输入 token 中有 2,304 个缓存命中，初次请求和改动前缀请求均为 0。三个请求的 TTFT 分别为 481、4,694、967 ms。这是一组三请求的缓存功能对照，延迟保留为服务端实际观测。 模型用量（本地离线归档 `ccfa-workfiles/checks/cache-usage.json`） · [DeepSeek 缓存说明](https://api-docs.deepseek.com/guides/kv_cache/)

## 故障混合负载

用 4 个 Worker 执行 16 个真实测试任务。注入组额外加入一次异常重试、超时、CPU 超额和内存超额，各组执行三轮。两组各自的 48 个正常测试任务均成功。注入后总耗时中位数从 3.41 秒上升到 4.19 秒，正常节点的 READY 到完成 P99 从 3.32 秒上升到 4.10 秒。单独的故障恢复对照中，从第一次 Worker 退出到该节点完成重试为 268 ms。 混合负载数据（本地离线归档 `ccfa-workfiles/checks/stress-perf.json`） · 恢复数据（本地离线归档 `ccfa-workfiles/checks/repository-perf.json`）

## openEuler 高 PSI 对照

在同一台 3 vCPU 虚拟机中，固定感知调度排序、4 Worker 上限、每个任务 192 MiB 和同一份仓库。每轮用 8 个 Agent 执行 `tests.test_more` 和 `tests.test_recipes`。单独施加 CPU 和内存压力，每个开关条件运行三轮，并交替两组的执行次序。CPU 压力来自同级 cgroup 中 6 个忙循环进程。内存压力来自同级 cgroup 反复触页的 112 MiB 分配，软限额为 64 MiB，硬限额为 256 MiB。开始计时前，目标 PSI 达到至少 25%，另一维低于默认准入阈值 10%。CPU 和内存组实测目标维的委派 scope `some avg10` 分别为 **76.59%–86.91%** 和 **59.15%–68.67%**。 [Linux PSI 文档](https://docs.kernel.org/accounting/psi.html) · [cgroup v2 内存控制](https://docs.kernel.org/admin-guide/cgroup-v2.html) · 采样与计数原始数据（本地离线归档 `ccfa-workfiles/checks/openeuler-native/psi-perf-final.json`）

| 压力 | PSI 准入 | 最大并发 | 总耗时中位数（s） | READY 到完成 P99（s） | 测试任务成功 | Worker OOM kill |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| CPU | 关闭 | 4 | 3.23 | 3.23 | 24/24 | 0 |
| CPU | 开启 | 2 | 4.14 | 4.20 | 24/24 | 0 |
| 内存 | 关闭 | 4 | 2.40 | 2.46 | 24/24 | 0 |
| 内存 | 开启 | 1 | 7.47 | 7.63 | 24/24 | 0 |

默认阈值在两组都降低了最大并发。内存策略等待现有任务结束后再准入，后续任务排队时间累积，P99 升幅更大。每组 P99 由 24 个成功任务按最近秩计算，对应当组最慢一项。该轮所有 scope 的 `oom` 和 `oom_kill` 计数增量均为 0。高 PSI 对照证明了限流生效，在这批未触及 OOM 的任务上代价是更长的尾延迟。

![高 PSI 时准入开关对任务 P99 和工具并发的影响](figures/psi.png)

## 单 Worker 的同级 Agent 通信

在 openEuler 和 WSL2 上分别比较默认阻塞接收和 `--yield-on-receive`。两组均使用 `examples/peer_review.json`、FIFO、1 个 Worker、96 MiB 调度预算和每个 Worker 96 MiB cgroup 硬限额。整个实验 scope 的内存硬限额为 160 MiB。每种模式运行五次，交替执行次序。

| 平台 | 阻塞接收完成 | 让出 Worker 后完成 | 阻塞组结束耗时中位数 | 让出组完成耗时中位数 |
| --- | ---: | ---: | ---: | ---: |
| openEuler 24.03 LTS SP3 | 0/5 | 5/5 | 2.222 秒 | 0.291 秒 |
| Ubuntu 22.04 WSL2 | 0/5 | 5/5 | 2.467 秒 | 0.740 秒 |

阻塞组的 Coder 等到超时，Reviewer 随后启动时已无法回复。让出组每轮依次启动 Coder、Reviewer、Coder、Reviewer，同一时刻最多存活一个 Worker。每轮恰好发送和接收三条消息，两个 Agent 都只计一次尝试。阻塞组的耗时是失败结束的时间。双平台各有 22 项回归通过，包含单 Worker 续跑和没有发送方时的超时。 openEuler 原始数据（本地离线归档 `ccfa-workfiles/checks/peer-yield.mtgmXG/openeuler/comparison.json`） · WSL2 原始数据（本地离线归档 `ccfa-workfiles/checks/peer-yield.mtgmXG/comparison.json`）

## 按需让出与真实仓库复验

在 openEuler 24.03 LTS SP3 发行版内核上，用三 Agent 工作流复现 more-itertools v10.5.0 的 `take()` 回归，由 Author 传递候选补丁，Reviewer 在临时副本里应用补丁并运行 `tests.test_recipes`，最后交换复验结果和确认。候选补丁由预设规则生成。所有成功轮均运行了该模块的 176 项测试。每个配置和模式各运行 20 次，轮换三种模式的执行顺序。每档配置中，三种模式共用 FIFO、Worker 上限、内存预算和接收超时。每个 Worker 的硬限额是 192 MiB。1 Worker 档的总调度预算和 scope 硬限额分别为 192 MiB 和 320 MiB，2 Worker 档分别为 384 MiB 和 512 MiB。

| Worker 上限 | 接收模式 | 完成轮数 | 成功轮 P95（ms） | 每轮让出次数中位数 | 每轮切换耗时中位数（ms） |
| --- | --- | ---: | ---: | ---: | ---: |
| 1 | 阻塞 | 0/20 | — | 0 | 0 |
| 1 | 每次让出 | 20/20 | 815 | 2 | 104 |
| 1 | 按需让出 | 20/20 | 976 | 2 | 101 |
| 2 | 阻塞 | 20/20 | 642 | 0 | 0 |
| 2 | 每次让出 | 20/20 | 781 | 3 | 156 |
| 2 | 按需让出 | 20/20 | 652 | 0 | 0 |

切换耗时统计从请求让出到 Worker 退出并保存进度，以及从重新派发到完成接收的时间。成功轮 P95 采用最近秩，1 Worker 阻塞组的失败结束 P95 是 3,815 ms。1 Worker 时，两种让出模式每轮都需两次切换，按需模式的 P95 在本轮更高。2 Worker 时，发送方能够并发执行，按需模式免除了每轮三次切换，P95 相较每次让出降低 16.6%。所有轮次的 scope OOM kill 增量为 0。openEuler 与 WSL2 各通过 24 项回归，覆盖发送方由等待依赖转为就绪时的重新判断。 openEuler 原始数据与实验配置（本地离线归档 `ccfa-workfiles/checks/peer-on-demand.PFMxww/openeuler/comparison.json`） · [基准入口](../benchmarks/peer_wait.py)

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
