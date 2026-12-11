# AgentOS

AgentOS 是一个 Linux 用户态多 Agent 运行时。每个任务实例有自己的 Agent 控制块，记录父 Agent、依赖、运行状态、重试次数、资源预算、上下文引用和 Worker PID。调度器通过独立进程执行任务，接收结果后更新依赖图并唤醒后续任务。

## 从一个目标启动多 Agent

配置过默认模型后，可以在 Linux 下直接输入目标。AgentOS 从 `${XDG_CONFIG_HOME:-$HOME/.config}/agentos/model.json` 读取 `base_url`、`model` 和 `api_key`，文件权限设为 `600`。也可以用 `AGENTOS_MODEL_BASE_URL`、`AGENTOS_MODEL` 和 `AGENTOS_MODEL_API_KEY` 临时覆盖对应设置。默认凭据只用于配置中的 API 地址。

```bash
python3 -m agentos goal '分别分析 Unicode 标签的大小写和兼容字符问题，汇总修复建议' \
  --context-file examples/labels.py --policy aware --model-slots 2 --live --events goal.jsonl
python3 -m agentos pstree goal.jsonl
```

使用 DeepSeek 官方服务时，API 前缀为 `https://api.deepseek.com`，模型名可填 `deepseek-flash`。

规划 Agent 生成一到四个分支及其依赖。运行时为每个分支启动独立 Worker，只向该 Worker 传递它引用的上下文块。分支分别回传结论、原文证据和待确认事项，Worker 会核对每条引文是否出现在对应的上下文块里。最后一个 Agent 汇总分支结果，输出到终端。执行限额沿用运行时的资源管理机制。`--context-file` 可重复指定，接受合计不超过 64 KiB 的 UTF-8 文本。目标和所选上下文会发送到配置的模型服务。

自定义 JSON 工作流也可以使用 `model` 和 `delegate` 操作，通过 `args.goal` 指定目标。这两种操作都计入 `--model-slots`。`model` 读取分配的文本块和依赖结果，返回文本。`delegate` 进一步生成依赖图。任务可用 `context_indices` 选择继承的块，索引从 0 开始，空列表表示不接收继承块。

`delegate` 派生的分支及汇总任务继承父任务的 CPU、内存、超时和重试设置，每个任务独立执行限额。规划和分支报告优先请求 JSON 模式。若模型端点明确拒绝 `response_format`，运行时去掉该参数重新请求一次，再校验 JSON 输出。

## 明早验收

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

在已有可写委派目录的 Linux 主机上，运行 `bash scripts/check-cgroup.sh /path/to/delegated`。实际业务运行时可传 `--cgroup-root /path/to/delegated`，要求该目录已启用 `cpu` 和 `memory` 控制器。原生 openEuler 内核与容器用户态的验收环境应分别记录。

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

工作流 JSON 包含 `tasks`，以及可选的公共 `context` 文本块。任务至少填写 `id` 和 `op`。可用字段包括 `deps`、`args`、`retries`、`timeout`、`memory_mib`、`cpu_seconds`、`cpu_percent`、`resource`、`priority`、`append` 和 `replace`。任务失败时进程退出码为 1，工作流或运行配置错误时为 2。

## 实现

- **状态机与调度**。等待、就绪、运行、成功、失败和跳过均可从日志回放。Worker 返回的派生任务先通过依赖和环检查，再提交到运行时。FIFO 和感知策略共用 Worker 数、内存预算和模型并发约束。感知策略还参考 Linux 内存 PSI、任务优先级、直接下游数量、共享块及等待时间。
- **进程隔离与容错**。任务每次尝试都有独立 Worker 和进程组。调度器在超时后终止并回收 Worker，在预算内用原有任务输入和上下文重试。终态失败只传播到依赖分支。事件日志用于查询和复验，运行时重启后的持久化恢复尚未实现。
- **上下文和通信**。Unix 域 `SOCK_SEQPACKET` 承载最大 64 KiB 的控制包。请求参数、依赖结果和 Worker 回复超过 16 KiB 时，改用 `SCM_RIGHTS` 传递封存的 `memfd`，单个 JSON 载荷上限为 16 MiB。接收方校验文件大小和封存标志后解码。子任务继承共享块，追加或替换时只分配自己的块。上下文按活动引用回收，可用 `--no-compression` 关闭压缩。
- **范围**。默认软件维护示例使用可信内置 Worker 和 Mock 推理，`goal` 入口通过配置的模型服务执行分支。GPU KV Cache 和针对不可信程序的沙箱属于正式参赛版。
