# AgentOS

AgentOS 是一个 Linux 用户态多 Agent 运行时。每个任务实例有自己的 Agent 控制块，记录父 Agent、依赖、运行状态、重试次数、资源预算、上下文引用和 Worker PID。调度器通过独立进程执行任务，接收结果后更新依赖图并唤醒后续任务。

**0.4.0 单机版**　[用户指南](docs/user-guide.md) · [自适应调度实测](docs/adaptive.md) · [交互对比](docs/adaptive.html) · [原版 Telecom](docs/telecom.md) · [Retail 实测报告](docs/retail-report.html) · [基准选择与复现实验](docs/baselines.md) · [架构](docs/architecture.md)

## 从一个 Worker 运行三个 Agent

需要 Linux 和 Python 3.10+。从仓库根目录安装到独立环境。以下工作流不需要模型密钥。

```bash
python3 -m venv "$HOME/.venvs/agentos"
source "$HOME/.venvs/agentos/bin/activate"
python -m pip install .
agentos run examples/team_review.json --workers 1 --memory-mib 96 --policy fifo --peer-wait on-demand
```

示例中，测试员先提交消息，组长要求先读评审员的回复。组长让出唯一的 Worker，评审员得以运行。组长恢复后按指定顺序读取两条消息。预期 `counts` 中有 3 个 `SUCCEEDED`。

用 `agentos run examples/team_review.json --workers 1 --policy adaptive --live` 试用自适应调度。它默认按需让出 Worker，并根据内存余量、消息依赖和等待时长分配名额。多个工作流要共享调度器，请向同一个守护进程提交，使用 `agentctl submit 文件名 --policy adaptive`。原有调度方式及默认值保留。

实际项目可以在已获得 cgroup v2 委派、安装 bubblewrap 的 Linux 上启动常驻服务。下列命令使用 systemd 临时 scope，需要本机有创建该 scope 的权限。

```bash
bash scripts/with-cgroup.sh "$HOME/.venvs/agentos/bin/agentosd" --workers 2
```

在另一个终端激活同一个环境后，执行 `agentctl check /path/to/python-project`。程序在隔离副本中并行检查 Python 语法和运行 unittest，失败会返回非零退出码。`agentctl top` 查看资源，`agentctl ps` 查看已提交任务。详细示例见[用户指南](docs/user-guide.md)。

## 常驻服务和在线控制

在 Linux 的项目根目录运行 `python3 -m agentos.daemon`，再用另一个终端提交任务。安装项目后也可直接运行 `agentosd` 和 `agentctl`。

```bash
python3 -m agentos.daemon
```

```bash
python3 -m agentos.control submit examples/unicode_repair.json
python3 -m agentos.control watch WORKFLOW_ID
python3 -m agentos.control pstree WORKFLOW_ID
python3 -m agentos.control inspect WORKFLOW_ID audit
```

在线命令包括 `pause`、`resume`、`kill` 和 `reprioritize`。通过 `submit --workers`、`--model-slots`、`--token-budget` 和 `--wall-seconds` 设置工作流预算。守护进程默认把事件和检查点写到用户私有的 SQLite 数据库，重启时复用已完成节点的结果。 [设计说明](docs/architecture.md)

## 真实仓库修复演示

在具备 cgroup v2、systemd、bubblewrap、Git 和可用模型配置的 Linux 环境中，从项目根目录启动演示。脚本检出 `more-itertools v10.5.0`，在单独的副本中注入一个 `take()` 越界回归，启动临时守护进程并提交修复任务。

```bash
bash scripts/demo-repository.sh
```

源码定位、失败测试和候选补丁验证由独立 Worker 执行。测试通过后，脚本输出任务树和证据目录，保存补丁与在线事件。 [演示配置](examples/repository_repair.json) · [验证报告](docs/verification.md)

## 从一个目标启动多 Agent

配置过默认模型后，可以在 Linux 下直接输入目标。AgentOS 从 `${XDG_CONFIG_HOME:-$HOME/.config}/agentos/model.json` 读取 `base_url`、`model` 和 `api_key`，文件权限设为 `600`。也可以用 `AGENTOS_MODEL_BASE_URL`、`AGENTOS_MODEL` 和 `AGENTOS_MODEL_API_KEY` 临时覆盖对应设置。默认凭据只用于配置中的 API 地址。

```bash
python3 -m agentos goal '分别分析 Unicode 标签的大小写和兼容字符问题，汇总修复建议' \
  --context-file agentos/_example_labels.py --policy aware --model-slots 2 --live --events goal.jsonl
python3 -m agentos pstree goal.jsonl
```

使用 DeepSeek 官方服务时，API 前缀为 `https://api.deepseek.com`，模型名可填 `deepseek-flash`。

规划 Agent 生成一到四个分支及其依赖。运行时为每个分支启动独立 Worker，只向该 Worker 传递它引用的上下文块。模型分支同时收到原始目标和子任务，分别回传结论、原文证据和待确认事项，Worker 会核对每条引文是否出现在对应的上下文块里。最后一个 Agent 汇总分支结果，输出到终端。执行限额沿用运行时的资源管理机制。`--context-file` 可重复指定（最多 128 个文件），合计不超过 64 KiB UTF-8 文本（含每个文件自动附加的 `File: <文件名>\n` 头部）。目标和所选上下文会发送到配置的模型服务。

两种 `goal` 命令都可通过 `--tools examples/review-tools.json` 授权规划器按需调用沙箱工具，见[使用示例](docs/user-guide.md#允许规划器调用工具)。

自定义 JSON 工作流也可以使用 `model` 和 `delegate` 操作，通过 `args.goal` 指定目标。这两种操作都计入 `--model-slots`。`model` 读取分配的文本块和依赖结果，返回文本。`delegate` 进一步生成依赖图。任务可用 `context_indices` 选择继承的块，索引从 0 开始，空列表表示不接收继承块。

`delegate` 派生的分支及汇总任务继承父任务的 CPU、内存、超时和重试设置，每个任务独立执行限额。通用 `spawn` 派生任务则按运行时全局准入预算校验各自声明的资源上限。规划和分支报告优先请求 JSON 模式。若模型端点明确拒绝 `response_format`，运行时去掉该参数重新请求一次，再校验 JSON 输出。

## openEuler 容器验收

在 Windows 上启动 Docker Desktop，然后打开 PowerShell。

```powershell
cd D:\OS
powershell.exe -NoProfile -File .\accept.ps1
```

脚本使用已拉取的 openEuler 24.03 LTS SP3 官方镜像，容器以无网络模式运行。每次执行会打印一条 `Evidence` 路径，其中保存测试结果、两份运行摘要、JSONL 事件和生成的补丁。

| 验收项 | 应看到的结果 | 证据文件 |
| --- | --- | --- |
| 平台 | openEuler 24.03 LTS SP3 用户态，Linux cgroup v2 与 PSI 可读取 | `platform.json` |
| 派生、等待与重试 | 修复流程 9 个任务成功，`audit` 首次进程退出码为 42，第二次成功 | `repair-tree.txt`、`retry.json` |
| 软件维护场景 | 首轮候选未通过 Unicode 回归，运行时派生修复并通过 4 条用例，最终导出补丁 | `repair-summary.json`、`repair.patch` |
| 故障隔离 | 4 项成功、3 项故意失败、1 项因依赖失败跳过。独立任务正常收尾 | `isolation-states.txt`、`isolation.jsonl` |
| CPU 与内存限制 | CPU 探针在达到 1 秒 CPU 预算后被内核终止，96 MiB 分配被 64 MiB 地址空间上限拒绝 | `isolation-summary.json`、`isolation.jsonl` |
| 上下文复用、写时复制与压缩 | 8 个合成 Agent 的 memfd 载荷从 8,462,336 字节降至 1,122,304 字节，共享加无损压缩为 7,124 字节 | `tests.txt`、`context-storage.json` |

存储对照使用相同的逻辑输入和刻意重复的 1 MiB 公共文本，读取内核返回的 memfd 文件长度。该结果衡量载荷存储量。Worker 取用内容时会物化字节，进程内存峰值、模型 KV Cache 和真实推理性能需要另外测量。

### cgroup v2 限额

默认每个 Worker 用 Linux `RLIMIT_CPU` 和 `RLIMIT_AS` 落实 CPU 时间与地址空间硬限额。容器默认以只读方式暴露 cgroup 层级。本机可在 Ubuntu WSL 的可写层级复验独立 cgroup 的配置、PID 归属、实际 CPU 节流和退出清理。脚本完成后会移除本次临时 cgroup。

```powershell
wsl.exe -d Ubuntu-22.04 --exec bash scripts/check-cgroup.sh
```

在已有可写委派目录的 Linux 主机上，运行 `bash scripts/check-cgroup.sh /path/to/delegated`。对以 systemd 启动的 Linux 主机，也可用以下命令创建临时委派 scope，覆盖沙箱和进程数量控制。工具沙箱要求启用 `cpu`、`memory` 和 `pids`。

```bash
bash scripts/with-cgroup.sh python3 -B -m unittest discover -s tests -v
```

## 运行和查询

在 Linux 项目根目录用 Python 3.10 及以上版本运行。以下日志路径每次执行应为新文件。

```bash
python3 -m agentos run examples/unicode_repair.json --policy aware --live --events repair.jsonl
python3 -m agentos ps repair.jsonl
python3 -m agentos pstree repair.jsonl
python3 -m agentos inspect repair.jsonl audit
python3 -m agentos context repair.jsonl
python3 -m benchmarks.context_storage
```

工作流 JSON 包含 `tasks`，以及可选的公共 `context` 文本块。任务至少填写 `id` 和 `op`。可用字段包括 `deps`、`args`、`retries`、`timeout`、`memory_mib`、`cpu_seconds`、`cpu_percent`、`pids_max`、`io_max`、`resource`、`priority`、`context_indices`、`context_windows`、`append` 和 `replace`。任务失败时进程退出码为 1，工作流或运行配置错误时为 2。

### 同级 Agent 在线评审

启动守护进程，再在另一个终端提交演示。Coder 会发送方案，Reviewer 回传评审意见，Coder 随后补交例子。两个任务的 Worker 在协作期间同时运行。

```bash
# 终端一，保持前台运行
agentosd --workers 2 --per-workflow-workers 2
```

```bash
# 终端二，激活相同环境后执行
id=$(agentctl submit examples/peer_review.json --workers 2 --policy fifo --id-only)
agentctl watch "$id"
agentctl result "$id"
```

可用 `python3 -m agentos run examples/peer_review.json --workers 2 --policy fifo` 运行同一个演示。工作流在 `channels` 中声明同一工作流内的成员。在线提交会在写入 SQLite 前校验任务、依赖图、上下文以及 `peer_exchange` 通道成员与收发字段。守护进程支持 `--memory-pressure PERCENT` 和 `--no-compression`。前者设置感知策略使用的 CPU、内存和 I/O PSI 阈值。

用同样的 1 个 Worker 和 96 MiB 调度预算可以对照两种接收方式。默认模式下 Coder 会等到超时。加上 `--yield-on-receive` 后，等待方保存进度并释放 Worker，两者可以交替完成。在线提交也接受这个开关。

```bash
python3 -m agentos run examples/peer_review.json --workers 1 --memory-mib 96 --policy fifo
python3 -m agentos run examples/peer_review.json --workers 1 --memory-mib 96 --policy fifo --yield-on-receive
```

可用 `--peer-wait on-demand` 开启按需让出。双人通道可推断发送方，多人通道可在 `recv` 步骤指定 `from`。发送方已经就绪但受资源限制，且释放等待方后它就能准入，才让等待方退出 Worker。`--peer-wait block` 使用阻塞接收，`--peer-wait always` 与 `--yield-on-receive` 等效。`agentctl submit` 同样接受这三个模式。

真实仓库对照使用 more-itertools 的回归复现、补丁传递与沙箱复验。Linux 上可运行下面的命令，结果包含每轮事件、完成率、P95 和切换耗时。

```bash
python3 -B scripts/prepare-repair-demo.py
out=$(mktemp -d /tmp/agentos-peer-wait.XXXXXX)
bash scripts/with-cgroup.sh python3 -B -m benchmarks.peer_wait \
  --workspace ccfa-workfiles/checks/more-itertools-case --out "$out/results"
```

## 实现

- **状态机与调度**。Worker 返回的派生任务先通过依赖和环检查。FIFO 和感知策略共用 Worker 数、内存预算和模型并发约束。感知策略参考 Linux PSI、传递依赖深度、优先级、前缀亲和及等待时间。
- **进程隔离与容错**。每次尝试使用独立 Worker 和进程组。工具 Worker 可使用 bubblewrap 和独立 cgroup，输入为只读快照，修改留在隔离工作区。守护进程提交 SQLite 检查点和生命周期事件。终态失败只传播到依赖分支。
- **上下文和通信**。Unix 域 `SOCK_SEQPACKET` 承载最大 64 KiB 的控制包。请求参数、依赖结果和 Worker 回复超过 16 KiB 时，改用 `SCM_RIGHTS` 传递封存的 `memfd`，单个 JSON 载荷上限为 16 MiB。接收方校验文件大小和封存标志后解码。子任务继承共享块，追加或替换时只分配自己的块。上下文按活动引用回收，可用 `--no-compression` 关闭压缩。
- **模型前缀与指标**。模型请求先序列化共享上下文，再拼入任务目标和依赖结果。`AGENTOS_MODEL_BACKENDS` 接受逗号分隔的独立 API 地址，守护进程在空闲后端中优先选择历史匹配前缀最长的一个。事件记录端点返回的 token 数和缓存命中，流式输出还能记录 TTFT。
