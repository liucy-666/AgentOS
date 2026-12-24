# AgentOS 0.4.0 用户指南

面向一台 Linux 主机上的一个用户。AgentOS 管理工作流、进程、预算和消息，底层仍由 Linux 内核管理 CPU、内存和命名空间。它没有多租户认证、跨主机调度或共享公网接口。请让本地控制套接字和状态库只对本人可读写。

## 一次性运行

在 Linux 仓库根目录安装。使用 Python 3.10 或更高版本，确认解释器提供 `os.memfd_create`，系统允许 Unix 域套接字和进程间描述符传递。Windows 可以先进入 Ubuntu WSL。虚拟环境与 SQLite 状态目录放在支持 Unix 权限的 Linux 文件系统。仓库和实测产物可以留在挂载盘上。

```bash
python3 -m venv "$HOME/.venvs/agentos"
source "$HOME/.venvs/agentos/bin/activate"
python -m pip install .
agentos doctor
agentos run examples/team_review.json --workers 1 --memory-mib 96 --policy fifo --peer-wait on-demand
```

`agentos doctor` 报告 `bwrap` 可执行文件路径。设置 `AGENTOS_CGROUP_ROOT` 后，`cgroup_root` 还列出目录是否存在、是否可写、已启用的控制器和 `sandbox_ready`。未设置时该字段为 `null`。自检只读取配置，不会启动沙箱。

安装已有 wheel 时可将 `pip install .` 换成 `pip install /path/to/agentos_runtime-0.4.0-py3-none-any.whl`。运行包只依赖 Python 标准库和 Linux 系统接口。第三方框架仅用于对照实验。

预期三个任务均为 `SUCCEEDED`，`lead` 先收到 `reviewer`，再读取之前到达的 `tester` 消息。加 `--live` 看状态转换，加 `--events` 指定一个新文件保存事件。一次性运行退出后没有常驻服务。

## 常驻服务

不执行外部程序时可直接运行 `agentosd --workers 2`，与下文的双 Worker 示例保持一致。运行自定义工具或检查仓库需要 bubblewrap、可用的用户命名空间和可写的 cgroup v2 委派。临时服务可在有创建 systemd scope 权限的终端启动。

```bash
bash scripts/with-cgroup.sh "$HOME/.venvs/agentos/bin/agentosd" --workers 2 --memory-mib 512
```

若系统级 scope 要求管理员认证，且用户级 systemd 已获三个控制器的委派，可改用以下命令。

```bash
systemd-run --user --scope -p Delegate=yes bash scripts/with-cgroup.sh --inside "$HOME/.venvs/agentos/bin/agentosd" --workers 2 --memory-mib 512
```

已有专属可写委派子树时可运行 `agentosd --cgroup-root /path/to/delegated`。启动时会检查 `cgroup.subtree_control` 中的 `cpu memory`，工具沙箱还需 `pids`。不要传入共享的 cgroup 根目录。指定套接字或数据库路径时，父目录须归当前用户所有，且组和其他用户无访问权限（建议目录权限 `700`）。服务启动后，在第二个终端进入同一仓库并激活相同环境。

```bash
source "$HOME/.venvs/agentos/bin/activate"
agentctl status
agentctl top --once
agentctl run examples/team_review.json --workers 1 --peer-wait on-demand --policy fifo
```

`status` 显示模型名、资源预留和 `sandbox_configured`。后者检查 `bwrap` 命令、委派目录的写入和访问权限，以及委派目录下 `cpu`、`memory`、`pids` 三个控制器是否同时启用，实际执行仍可能受主机命名空间策略限制。`top` 在交互终端每秒刷新工作流与各状态的任务数。`reserved_mib` 是调度预算之和，不能当进程物理内存用量。守护进程的 `--memory-mib` 控制准入，配置 cgroup 后每个 Worker 另有 `memory.max`。需要整组硬上限时，应在上级服务或 scope 设置 `MemoryMax` 等资源控制。

要让 systemd 用户管理器在登录后启动服务，可在激活安装环境后执行 `bash scripts/install-user-service.sh`。如已获得三个控制器的用户委派，可以用 `bash scripts/install-user-service.sh --sandbox`。二选一即可。脚本写入用户配置下的 `systemd/user/agentos.service`，遇到已有文件会停止。用 `systemctl --user status agentos.service` 检查，用 `journalctl --user -u agentos.service` 查错，用 `systemctl --user disable --now agentos.service` 停用。前台实例和 systemd 实例不要同时使用同一个数据库或套接字。

## 按工作流开启自适应调度

服务启动后，在另一个终端提交并发工作流。每个工作流可以使用最多两个 Worker，所有工作流仍共享启动服务时指定的总限额。

```bash
for i in 1 2 3 4; do
  agentctl submit examples/team_review.json --policy adaptive --workers 2 --id-only
done
agentctl top --once
```

`agentctl watch 工作流ID` 可回看每次 `admission`。其中 `limit` 是当时的全局自适应上限，`active` 是本次派发前的全局占用，`waited_ms` 为候选就绪和本工作流上次获调度两者中较晚时刻算起的等待。服务空闲时，`top` 保留最近一次自适应决策。直接调用 Python 客户端时可以用 `client.submit(workflow, policy="adaptive")`。

该策略默认启用 `on-demand`。手动指定 `--peer-wait block` 会让等待者占用 Worker，名额不足时可能等到超时。使用 Linux 的内存反馈需要可读的委派 cgroup，且本组或其祖先设置有限的 `memory.max` 或 `memory.high`。没有此条件时仍有任务预算、工作流间排序和可用的 PSI 读数。详见[调度机制及数据](adaptive.md)。

## 查看、等待与取消

```bash
agentctl validate examples/peer_review.json --workers 1 --peer-wait on-demand
id=$(agentctl submit examples/peer_review.json --request-id review-001 --id-only --workers 1 --peer-wait on-demand)
agentctl watch "$id"
agentctl ps "$id"
agentctl inspect "$id" coder
agentctl wait "$id" --timeout 30
agentctl result "$id"
```

- `validate` 检查任务依赖、上下文范围、预算以及 `peer_exchange` 通道成员与收发字段，不执行脚本或探测外部 API。`--request-id` 适合网络或终端断开后重试提交，服务端将默认等待策略和等价的别名统一处理。CLI 与 SDK 用相同请求 ID、工作流和有效参数重试时会得到同一个工作流 ID。更改工作流或预算会被拒绝。想重新执行时使用新 ID。它不会检查路径指向的文件是否改变。
- 常用在线控制命令包括 `agentctl pause WORKFLOW_ID TASK_ID`、`agentctl resume WORKFLOW_ID TASK_ID`、`agentctl kill WORKFLOW_ID TASK_ID`、`agentctl reprioritize WORKFLOW_ID TASK_ID PRIORITY`（`PRIORITY` 为 `-10` 到 `10` 的整数）、`agentctl cancel WORKFLOW_ID`、`agentctl watch WORKFLOW_ID --after N`、`agentctl wait WORKFLOW_ID --timeout SECONDS`。其中 `pause`/`resume`/`kill`/`reprioritize` 仅作用于单个任务。`wait` 的超时只结束客户端等待。`--wall-seconds` 是整个工作流的时间预算。
- `run`、`goal`、`wait`、`result` 成功返回 0，失败或取消返回 1，参数或连接错误返回 2，尚未结束的 `result` 返回 3，客户端超时返回 124，用户中断（`Ctrl+C`）返回 130。`watch` 正常读完事件流即返回 0，脚本判断成败请使用 `wait` 或 `result`。结果过大时可用 `inspect` 读取单个任务。离线 `agentos context` 返回逻辑字节数达到峰值时的存储统计。
- 套接字默认放在 `$XDG_RUNTIME_DIR/agentos`，若缺失则回退到状态目录。SQLite 默认放在 `${XDG_STATE_HOME:-$HOME/.local/state}/agentos`。切换 `--socket` 需在客户端子命令前指定。重新启动时沿用同一数据库。已有状态库在升级前宜停止服务并备份。收发消息、用户输入和模型返回可能包含私密内容，记录由本机用户自行管理。

在线 `agentctl pstree WORKFLOW_ID` 和离线 `agentos pstree EVENTS.jsonl` 均按父子派生关系缩进。行尾的 `(deps: a, b)` 列出该任务的直接依赖。静态 DAG 中没有父任务的节点也会显示依赖。

## 检查真实项目

```bash
agentctl check /path/to/project --tests tests
```

两个进程在独立临时副本中分别执行 `python3 -m compileall -q .` 和 `python3 -m unittest discover -s tests`。命令非零会导致任务失败。工具使用沙箱内的系统 Python，不能访问项目的 `.venv` 或网络。需要项目依赖时请先确认目标系统 Python 已提供这些包。区分通过、零用例及跳过时要阅读测试摘要。原始目录不会收到输出文件。每个任务在启动时单独制作副本，需要一致输入时应使用固定检出版本。

## 让自己的应用接入

```bash
printf 'AgentOS\nhello\nAGENTOS\n' > /tmp/agentos-lines.txt
python examples/text_review.py /tmp/agentos-lines.txt
```

[这个例子](../examples/text_review.py)的第一个角色对每行调用 `strip().casefold()`，第二个只读取前者的输出并给出重复行号，预期 `duplicates` 为 `[[1, 3]]`。将 `op` 设为 `tool` 并提供绝对路径 `args.workspace`、命令数组 `args.argv` 和可选 `args.input`。每个工具在独立副本运行，标准输入是一份 JSON，含 `input`、`dependencies`、`context`。进程应以 0 退出并向标准输出（`stdout`）打印一个 UTF-8 JSON 对象。标准错误（`stderr`）中的诊断日志与 JSON 解析隔离，标准输出与标准错误合计上限仍为 48 KiB。任意安装在宿主系统且挂入沙箱的解释器都能使用这套协议。

Python 调用直接使用 `from agentos.client import Client`。`Client().run(workflow)` 返回含状态的结果对象。异步提交可用 `key = Client().submit(workflow, workers=1, peer_wait="on-demand")`，再按需调用 `events(key)`、`wait(key)` 或 `cancel(key)`。SDK 为同步接口，每次调用建立独立的本地连接。

双向协作可以在 `peer_exchange` 的步骤中执行 `{"action":"tool","args":{...},"from_peer":true}`，最近收到的值按发送者 ID 放进 `dependencies`。发送时用 `value` 指定内容，或用 `from_tool` 指定非空字段名列表，从前面最近一次 `tool` 或 `sandbox` 的结果中选取字段。消息上限 32 KiB，`recv.from` 选择发送者。普通工作流没有声明消息步骤时，调度器只按 `deps` 等待上游终态。

## 自然语言目标

服务进程从本地用户的 `${XDG_CONFIG_HOME:-$HOME/.config}/agentos/model.json` 读取 `base_url`、`model`、`api_key`。建议设置文件权限为 `600`，组和其他用户不能有任何权限，密钥不随安装包分发。也可在启动前使用 README 里的环境变量。`agentctl status` 的模型字段只显示模型名。确认允许发送内容后再运行下面的命令。

```bash
agentctl goal '找出标签归一化的边界条件并给出修改建议' --context-file agentos/_example_labels.py --wall-seconds 180 --token-budget 6000
```

两种 `goal` 命令都允许重复传入 `--context-file`，最多 128 个文件。UTF-8 文件内容与每个文件的 `File: 文件名\n` 头部合计最多 64 KiB。模型分支收到子任务和完整的原始目标，附件仍按规划器选中的索引传递。规划、分析和汇总都会访问配置的模型服务。Token 预算按服务已报告用量执行，已在途的请求仍可能计费。常驻服务重启时已确认的消息和工具步骤从检查点继续，尚未确认的外部请求可能再次执行。具体保证见[架构说明](architecture.md)。

### 允许规划器调用工具

在仓库根目录执行以下命令。示例要求常驻服务已配置模型、bubblewrap 和委派的 cgroup。单次运行时可将 `agentctl` 换成 `python3 -m agentos`，并用 `--cgroup-root` 指定委派目录。

```bash
printf 'One\nTwo\n one\n' > lines.txt
agentctl goal '查找忽略大小写和首尾空格后的重复行，列出行号' --context-file lines.txt --tools examples/review-tools.json
```

省略 `--tools` 时只生成模型分支。提供[工具清单](../examples/review-tools.json)后，规划器可按名称选用工具，后续分支和汇总能读取工具返回的 JSON 对象。清单中的 `workspace` 相对于清单目录解析，`argv` 固定，`context_indices` 从 0 开始，默认不直接传入附件。自定义工作流可把同样的清单写入 `delegate.args.tools`，此时工作目录要用绝对路径。

只授权可信工具。工具从标准输入读取模型提供的 `input`、指定的 `context` 和上游 `dependencies`。模型可以在输入中转述已读内容，工具应把输入当作数据处理。工具输出会发送到模型服务。
