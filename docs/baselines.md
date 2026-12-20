# 资源受限时，哪些多 Agent 工作能按时交付

**核心结果**　在原生 openEuler 的双向审核流程中，一个 Worker 执行阻塞接收时，115 个任务全都超时。按需让出和每次让出都交付了 115 份与参考执行一致的结果。两个 Worker 时，按需让出相对每次让出将成功 P95 从 403.2 ms 降至 284.9 ms，下降 **29.3%**。在只需顺序传递结果的工作流上，Linux 直接执行、LangGraph 和 AutoGen Core 的吞吐更高。两个实验回答不同问题。

[打开离线交互报告](retail-report.html) · [公开数据处理](../benchmarks/retail_data.py) · [框架适配器](../benchmarks/retail_engines.py) · [双向实验](../benchmarks/retail_peer.py)

**跨框架双向协作对照**　[Telecom 实验](telecom.md)使用 50 道双向交互任务、统一的实际工具执行上限和多档内存硬限制。与本页 Retail 的顺序工作流不同，Telecom 让 AIOS 每个名额都能运行一个工具队列消费者，两套结果需要分开解读。

## 选什么作为主基准

选择有公开工具、可复查输入和可判定结果的任务。把运行时的交付能力和模型解决问题的能力分开记录。下表按本项目用途排列，已执行项目给出实测范围。其余是候选基准或方法依据。

| 数据或工作 | 适合回答的问题 | 本项目的判定方式与范围 |
|---|---|---|
| [τ-bench 论文，2024-06](https://arxiv.org/abs/2406.12045) 与 [Sierra 公开轨迹](https://github.com/sierra-research/tau-bench/tree/59a200c6d575d595120f1cb70fea53cef0632f6b/historical_trajectories) | 订单取消、换货、退货、地址变更等有状态工具调用能否正确交付 | **已执行**。用 GPT-4o 历史调用重放零售工具。按任务 ID 比对工具响应及最终状态，统计完成率、吞吐、P95、P99、内存峰值。下面的双向协作是项目自建的调度实验。 |
| [MASSys，2026-11-21 预印本](https://arxiv.org/abs/2611.28671) | 负载和执行环境改变时，哪些方案还能交付可用结果 | 与本项目的系统评测问题最接近。借鉴其按全部提交任务计交付、按已完成任务报告质量与延迟的分法。未运行 MASSys 套件。 |
| [Agentix，NSDI 2026](https://www.usenix.org/conference/nsdi26/presentation/luo) | 模型调用排队如何影响整个程序 | 可在本地推理引擎上比较程序完成时间和请求排队。其研究对象是模型请求调度，这里的 Worker 与邮箱实验无法验证 GPU 推理提速。 |
| [新版 τ 系列](https://github.com/sierra-research/tau2-bench) | 模型与用户共同操作环境时，能否稳定执行多轮任务 | 适合下一轮使用固定模型、固定用户模拟器和官方评分器测交互质量。新版修订了部分任务，应锁定发布版本并单独建表。 |
| [BFCL，ICML 2025](https://proceedings.mlr.press/v267/patil25a.html) 与 [V4 官方榜单](https://gorilla.cs.berkeley.edu/leaderboard.html) | 并行工具选择、多轮参数传递、缺失函数和缺失参数 | 比较同一模型、同一工具定义下的调用正确率。可检验运行时是否破坏调用语义，无法只用这一分数推断资源调度质量。 |
| [SWE-bench Lite / Verified](https://www.swebench.com/) | 真实仓库中的修复能否通过官方测试 | Lite 有 300 个实例，Verified 有 500 个。已有 more-itertools 回归演示不计入这两个集合。若用 Verified，需要披露[测试与数据污染方面的已知限制](https://openai.com/index/why-we-no-longer-evaluate-swe-bench-verified/)。 |
| [OSWorld 2.0，2026-06 公开](https://osworld-v2.xlang.ai/) | 桌面上的长程跨应用操作能否完成 | 需要独立桌面环境和界面操作 Agent，本项目当前主场景是 Linux 后台任务。 |

官方 τ-bench 的交互评测包含模拟用户、策略约束、模型决策、数据库状态及部分任务的文字输出要求。这里使用已有轨迹固定模型决策，以便比较系统开销。既没有重新调用 GPT-4o 或 DeepSeek，也没有重算官方 `pass^k`。固定决策的收益是消除不同模型输出和远端排队造成的混杂。代价是无法测量重试、改写提示或实时工具反馈对模型决策的影响。

## 哪些基线真正运行了

| 层次 | 运行对象 | 实际执行边界 |
|---|---|---|
| Linux | Ubuntu 22.04 WSL2，6.6.87.2；独立 KVM，Ubuntu 5.15.0-208-generic | Python asyncio 加线程池，直接运行相同的沙箱工具，普通 `SCHED_OTHER` 任务。额外在 5.15 上复验经典 CFS。Linux 从 6.6 起向 EEVDF 过渡，不能只凭 `SCHED_OTHER` 把所有内核都称作经典 CFS。[CFS](https://docs.kernel.org/scheduler/sched-design-CFS.html) · [EEVDF](https://docs.kernel.org/scheduler/sched-eevdf.html) |
| 资源管理 | [Linux cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html)、bubblewrap | 所有基线共用限额和命名空间工具。使用的是[容器资源控制所依赖的内核机制](https://docs.docker.com/engine/containers/resource_constraints/)，未比较 Docker 或 Kubernetes 的启动开销。 |
| 框架 | [LangGraph 1.3.5](https://docs.langchain.com/oss/python/langgraph/graph-api) | 官方 `StateGraph`，两个异步节点与依赖边，编译后 `ainvoke`。 |
| 框架 | [AutoGen Core 0.7.5](https://microsoft.github.io/autogen/stable/user-guide/core-user-guide/framework/message-and-communication.html) | 官方 `SingleThreadedAgentRuntime`，两个 `RoutedAgent` 和按任务区分的 `AgentId`，通过 `send_message` 执行。 |
| 框架 | [CrewAI 1.15.54](https://docs.crewai.com/en/concepts/flows) | 官方 Flow 的 `@start`、`@listen` 和 `kickoff_async`，不启动由模型规划的 Crew。 |
| Agent 运行时组件 | [AIOS，COLM 2025](https://proceedings.colm.cc/paper_files/paper/2025/hash/fb575ab4d882a4c734641155a5f30911-Abstract-Conference.html)，[官方源码 292d98f](https://github.com/agiresearch/AIOS/tree/292d98f78c835499df18cdb6de6325bba1895862/aios/scheduler) | 适配器从固定源码加载实际的 `FIFOScheduler`、`RRScheduler`、`ToolSyscall`、线程和日志逻辑。用 AST 排除无关的 SDK、模型、存储依赖导入，接入统一工具执行器，只启动原工具队列的消费线程。两者都逐项处理工具，不测试 LLM 时间片。未复现完整 AIOS 内核、论文模型或论文加速比。 |
| AgentOS | 单机 `Runtime`，两阶段用 `aware`，策略消融用 `fifo` | 每个角色由独立 Worker 执行，额外设置每个 Worker 的 cgroup 和 rlimit。测量调度、启动、执行、结果传递和清理，不含在线守护进程的 SQLite 开销。 |

这些层可以组合使用。框架提供组织任务的 API，Linux 负责调度可运行的线程，AgentOS 还能知道正在等待的消息应该由哪个 Agent 发送。这个信息在 Worker 不够时直接决定能否继续。将按需让出与本系统的阻塞模式比较，可以直接检验这个机制。不能把自建阻塞模式的失败记到 LangGraph、AutoGen、CrewAI 或 AIOS 名下。

## 实验 A　按需让出解决什么问题

每个任务独占一个工作流，两个 Agent 通过同一通道互发消息。执行方运行历史操作并发送状态摘要，随后等待审核回执。审核方收到摘要，在独立的初始数据库上执行参考动作，比较两份状态并发回结果。只有两次消息都交付且返回摘要与本机无 AgentOS 的参考执行逐题相同才算成功。

平台为 openEuler 24.03 LTS SP3 原生内核 `6.6.0-132.0.0.111.oe2403sp3.x86_64`，KVM 3 vCPU，Python 3.11.6，bubblewrap 0.8.0。整组 CPU 配额为 2 核，内存硬限额 768 MiB，禁止交换，最多 256 个进程或线程。每个 Worker 限 192 MiB，准入总额为 192 MiB 乘以 Worker 数。每次接收超时 1 秒，任务超时 12 秒，先提交执行方。每道题轮换三种策略的顺序，单双 Worker 先后顺序交替。共 115 × 2 × 3 次执行。

| Worker | 策略 | 成功 | 成功 P95 / ms | 失败 P95 / ms | 启动次数中位数 | 切换耗时中位数 / ms |
|---:|---|---:|---:|---:|---:|---:|
| 1 | 阻塞 | 0/115 | — | 1395.6 | 2 | 0 |
| 1 | 每次让出 | 115/115 | 398.3 | — | 3 | 50.7 |
| 1 | 按需让出 | 115/115 | 423.2 | — | 3 | 50.7 |
| 2 | 阻塞 | 115/115 | 289.8 | — | 2 | 0 |
| 2 | 每次让出 | 115/115 | 403.2 | — | 4 | 101.3 |
| 2 | 按需让出 | 115/115 | 284.9 | — | 2 | 0 |

单 Worker 阻塞时，115 次执行方都因等不到回执而超时。两种让出方式都要额外启动一次进程，按需让出的 P95 高 6.3%。双 Worker 下，审核方通常已经运行，保留原进程即可收信。按需策略在 115 对任务中的 114 对耗时更短，配对中位数缩短 84.6 ms，比较对象为每次让出。与双 Worker 阻塞模式的 P95 相差约 5 ms，这一轮不足以断言谁稳定更快。整组没有 OOM kill。

切换耗时按每个工作流求和，再取中位数。每次包括申请让出至退出并进入 `WAITING_MESSAGE`，以及恢复派发至收到消息两个区间，不含等待消息本身。端到端时间包含这些区间和等待、轮询、工具执行。P95 采用最近秩，按成功与失败分开统计。

## 实验 B　相同工具链在不同框架中的成本

固定 [τ-bench 59a200c](https://github.com/sierra-research/tau-bench/tree/59a200c6d575d595120f1cb70fea53cef0632f6b) 的 `gpt-4o-retail.json`。文件包含 115 道题各 4 条历史轨迹，共 3,274 次工具调用。主表使用完整 trial 0 的 115 条轨迹、794 次历史调用，包含历史失败的轨迹。每题两个阶段依次执行，第一阶段在独立数据库上重放历史调用，第二阶段独立执行参考动作并核对状态。工具实现及数据来自原库，状态指纹取自其 `to_hashable` 和 `consistent_hash`。这两个阶段由不同框架编排，不要求进程同步互等。

Ubuntu 22.04 WSL2、Python 3.11.17。每组独立设置与实验 A 相同的整组硬限额。并发数指同时进入运行的工作流数，未要求各框架内部起相同数量的进程。双并发按 Linux、LangGraph、AutoGen Core、CrewAI Flow、AIOS FIFO、AIOS RR、AgentOS 的顺序运行，单并发反向。每个引擎每个配置执行一遍完整任务集。计时从获得并发名额开始，至结果返回结束，排在信号量之外的时间不计入单任务延迟。吞吐用成功数除以整批墙钟时间，排除框架预先初始化，包含首个任务触发的延迟加载。峰值取整组 `memory.peak`，含初始化和文件缓存。使用固定源码副本在 Linux 文件系统内运行，避免逐次从挂载盘装入模块。

| 执行方式 | 单并发 吞吐 / 秒 | 单并发 P95 / ms | 双并发 吞吐 / 秒 | 双并发 P95 / ms | 双并发 P99 / ms | 双并发峰值 / MiB |
|---|---:|---:|---:|---:|---:|---:|
| Linux 直接执行 | 4.55 | 237.4 | 8.53 | 250.4 | 269.9 | 104.1 |
| LangGraph | 4.56 | 232.5 | 8.31 | 246.4 | 259.8 | 174.0 |
| AutoGen Core | 4.52 | 236.7 | 8.37 | 250.6 | 253.1 | 111.6 |
| CrewAI Flow | 3.33 | 317.2 | 5.94 | 317.3 | 2378.5 | 446.0 |
| AIOS FIFO 工具队列 | 4.60 | 231.0 | 4.52 | 473.1 | 474.4 | 69.2 |
| AIOS RR 工具队列 | 4.55 | 235.3 | 4.61 | 457.3 | 490.1 | 69.4 |
| AgentOS | 2.77 | 382.2 | 5.33 | 398.8 | 420.1 | 120.2 |

所有 14 组各交付 115 份结果，与 Linux 参考执行逐题摘要一致，OOM kill 均为 0。**双并发下，AgentOS 吞吐比两条单线程 AIOS 工具队列高 17.8% 和 15.6%。** 单并发下，AgentOS 吞吐最低。双并发下 AgentOS 累计消耗 41.6 CPU 秒，直接执行为 26.6 CPU 秒。独立 Worker 带来额外进程启动和清理，本对照没有进一步拆分每种开销。P99 由第二慢的任务决定，不能用单次极端值排出稳定名次。

**正确性分三层。** 第一层是各引擎间的交付一致性。第二层是和历史工具输出逐字节相比，794 次中 699 次匹配。95 次 `get_user_details` 涉及的用户资料在当前数据库里使用 `state`，历史记录使用 `province`，95 个字段值全部相符，未修改原始数据迎合旧响应。第三层是重放终态与参考动作终态的一致性，七种路径均为 66/115。原档案中 trial 0 的奖励为 1 的有 71 条。数据和评分口径有差异，不用 66 或 115 代替官方答题成绩。

### 换一批轨迹并反转引擎顺序

用发布版代码和相同的资源设置，按主表双并发的逆序执行完整 trial 1。它包含同一组 115 道题的另一批历史决策，共 844 次历史调用。每组均交付 115 份与当轮 Linux 参考一致的结果，工具输出与历史记录匹配 745 次，终态与参考动作一致 66 次，OOM kill 为 0。

| 执行方式 | 吞吐 / 秒 | P95 / ms | 峰值 / MiB |
|---|---:|---:|---:|
| Linux 直接执行 | 8.68 | 235.5 | 103.4 |
| LangGraph | 8.47 | 245.8 | 156.5 |
| AutoGen Core | 8.34 | 254.1 | 111.6 |
| CrewAI Flow | 6.11 | 298.5 | 462.8 |
| AIOS FIFO 工具队列 | 4.67 | 436.1 | 71.2 |
| AIOS RR 工具队列 | 4.67 | 436.8 | 72.2 |
| AgentOS | 5.43 | 382.5 | 123.0 |

这一轮 AgentOS 比 FIFO 工具队列多交付 16.4% 的工作流，比 RR 工具队列多 16.5%，均按单位时间计算。与其余四组的吞吐差距仍然存在。两轮同时改变了轨迹和执行顺序，只能说明相对位置在这两个条件下复现，无法单独估计顺序影响。离线图表统一展示 trial 0，便于和双向协作逐题匹配。

## 实验 C　经典 CFS 与容器限额

用核对过 Ubuntu 软件索引 SHA-256 的 5.15.0-208-generic 内核，在无网络、无宿主磁盘的 KVM 虚拟机里用临时内存文件系统启动。两个路径都使用 `SCHED_OTHER`，并核对相同 cgroup 约束。在同一内核上双并发直接执行和 AgentOS 各交付 115/115，逐题摘要一致，OOM kill 为 0。直接执行为 4.49 个工作流/秒、P95 463.3 ms，AgentOS 为 2.36 个工作流/秒、P95 1146.9 ms。该内核未提供 `memory.peak`，原始记录为 null。这个比较衡量同一内核上叠加运行时的成本。虚拟机与 WSL 的用户态、文件系统和运行条件不同，不能据此估算 CFS 相对 EEVDF 的性能差距。

## 如何复跑

只想核对已经执行的实验时，解开 `AgentOS-0.3.0.zip`，在解压目录内运行 `python3 -B -m benchmarks.retail_report evidence report.html`。程序按任务 ID 核查摘要和完成率，再从逐条记录重算主表 P95 和通信切换耗时。`evidence/repeat-2/` 保存 trial 1 的反向复核。`SHA256SUMS` 可在同一目录运行 `sha256sum -c SHA256SUMS` 检查。

在 Linux 文件系统内的仓库根目录启动，使用支持 `systemd-run --scope` 与 `Delegate=yes` 的账户。需要 Python 3.11、bubblewrap、可写的 cgroup v2 控制器及 `timeout`。核心运行时无第三方 Python 依赖，跨框架实验使用单独环境。第一次运行下载两个固定源码归档并核对 SHA-256，随后可以使用缓存。每个输出目录必须是新目录。

```bash
d="$PWD/ccfa-workfiles/checks/user-runtime"
python3.11 -m venv "$HOME/.venvs/agentos-bench"
source "$HOME/.venvs/agentos-bench/bin/activate"
python -m pip install -r benchmarks/retail-requirements.txt
python -B -m benchmarks.retail --cache "$d" --out "$d/retail-2" --slots 2
python -B -m benchmarks.retail --cache "$d" --out "$d/retail-1" --slots 1 \
  --engines agentos aios-rr aios-fifo crewai autogen langgraph linux
python -B -m benchmarks.retail --cache "$d" --out "$d/repeat-2" --slots 2 --trial 1 \
  --engines agentos aios-rr aios-fifo crewai autogen langgraph linux
```

`--limit 2` 仅用于检查适配器。`--trial 0` 至 `--trial 3` 选择档案内的不同轨迹。原始 `*.jsonl` 逐项记录任务 ID、耗时、结果摘要和错误。`summary.json` 校验各框架与 Linux 参考的一致性。若任一任务缺失或不一致，入口返回非零。

在 openEuler 24.03 LTS SP3 上准备同样的源代码和两份缓存，也可让入口自行下载。只跑 Linux 参考和通信对照时不需要安装框架。

```bash
d="$PWD/ccfa-workfiles/checks/user-runtime"
mkdir -p "$d/openeuler"
python3 -B -m benchmarks.retail --cache "$d" --out "$d/openeuler/reference" --engines linux
cp "$d/openeuler/reference/linux.json" "$d/openeuler/linux.json"
bash scripts/with-cgroup.sh python3 -B -m benchmarks.retail_peer --cache "$d" \
  --reference "$d/openeuler/linux.json" --out "$d/openeuler/run"
cp "$d/openeuler/run/rows.jsonl" "$d/openeuler/run/comparison.json" "$d/openeuler/"
```

在有 KVM、QEMU、busybox-static、cpio、bubblewrap 和系统 Python 3.10 的 Ubuntu 22.04 x86-64 上复验旧内核。内核包只解包，未安装到主机。汇总报告时将各平台的证据放到同一个 `d` 下。

```bash
mkdir -p "$d/cfs"
(cd "$d/cfs" && apt-get download linux-image-5.15.0-208-generic)
bash scripts/compare-linux515.sh "$d/cfs/linux-image-5.15.0-208-generic_5.15.0-208.218_amd64.deb" "$d" "$d/cfs/v2"
python3 -B -m benchmarks.retail_report "$d" "$d/retail-report.html"
```

本机保留的证据位于 `ccfa-workfiles/checks/user-runtime/`。`retail-source.tgz` 对应主表的实测快照，`openeuler/source.tgz` 对应双向等待实验。发布前进一步加入了多人指定接收和提交去重，完整回归记录在 `openeuler-release/tests.log` 和 `wsl-release.log`。原始资料、归档及日志保留在 Git 忽略目录，交互报告内嵌逐题耗时，无需下载这些文件即可查看。
