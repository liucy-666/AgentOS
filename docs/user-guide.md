# AgentOS C 版使用指南

按 [README](../README.md) 完成构建。下文命令从仓库根目录运行。已安装到 PATH 的用户可省略 `build/` 前缀。`agentos --help`、`agentosd --help` 和 `agentctl --help` 分别列出三个入口。

## 1. 从本地工作流开始

```bash
build/agentos run - <<'JSON'
{
  "context": ["ABC0123456789"],
  "tasks": [
    {"id":"read","op":"read_context","context_windows":{"0":[3,6]}},
    {"id":"finish","op":"sleep","args":{"seconds":0.02},"deps":["read"]}
  ]
}
JSON
```

`read` 读取 `012`，在 `states.read.result.sha256` 中返回摘要。`finish` 等它成功后才运行。以 `-` 作为输入从标准输入读取 JSON，也可直接给文件名。每次运行输出一个汇总对象，包括 `counts`、`states`、`peak_context`、`tokens` 和 `elapsed_ms`。

| 字段 | 规则 |
| --- | --- |
| `tasks` | 至少一个任务，含后续生成的子任务在内至多 1024 个 |
| `id`、`op` | ID 非空、唯一且不超过 100 个 UTF-8 字节。操作名见下表 |
| `args`、`deps` | 参数对象和不重复的前置任务 ID 数组。缺省分别为空对象和空数组 |
| `memory_mib` | 32 到 4096，默认 96，且不能超过池容量 |
| `cpu_seconds`、`timeout` | CPU 秒数为 1 到 600 的整数，默认 2。单次任务时限 0.05 到 600 秒，默认 5 |
| `retries`、`priority` | 额外尝试次数 0 到 5，优先级 −10 到 10，默认均为 0 |
| `cpu_percent`、`pids_max`、`io_max` | cgroup 配额。CPU 为 1 到 100，进程数为 4 到 4096。可选的单行 `io_max` 还需要 I/O 控制器 |

| 操作 | 用途 |
| --- | --- |
| `sleep`、`read_context` | 可控等待、检查上下文切片 |
| `spawn` | 用 `args.children` 一次注册一批子任务，自动加上对父任务的依赖 |
| `peer_exchange` | 按 `args.steps` 发送、接收消息或调用工具，见[双人评审](../examples/peer_review.json) |
| `tool`、`sandbox` | 在工作区副本中调用 JSON 工具或执行指定动作 |
| `delegate`、`model`、`context_summary` | 目标分解、模型调用和上下文摘要 |
| `plan`、`analyze`、`propose`、`verify`、`integrate` | [离线 Unicode 修复](../examples/unicode_repair.json)的内置步骤 |
| `repository_plan` | 启动[仓库修复流程](../examples/repository_repair.json)，后续反馈、提案和验证节点自动生成 |
| `crash`、`crash_once`、`memory_probe`、`cpu_bound` | [故障隔离用例](../examples/failure_isolation.json)，用于检验失败、重试和资源限制 |

顶层 `context` 为字符串数组。任务先按 `context_indices` 选取和排序，再用 `replace` 覆盖选中块，接着 `append` 新块，最后应用 `context_windows`。每个视图最多 128 个块，索引从 0 开始。窗口 `[start,end)` 按字节计数，边界要对齐 UTF-8 字符。子任务看到的是父任务处理后的视图。

## 2. 设置资源和保留事件

```bash
out=$(mktemp -d build/run.XXXXXX)
build/agentos run examples/team_review.json --workers 1 --memory-mib 96 \
  --policy adaptive --wall-seconds 15 --events "$out/events.jsonl" --live > "$out/result.json"
build/agentos ps "$out/events.jsonl"
build/agentos pstree "$out/events.jsonl"
build/agentos inspect "$out/events.jsonl" lead
build/agentos context "$out/events.jsonl"
```

`--events` 只创建新文件，`--live` 将事件写到标准错误。日志和结果可能包含输入内容及模型回复，分享前请检查。离线查询按事件重建状态。`inspect` 的 `worker_exits` 列出各次进程退出信息。

| 本地运行参数 | 含义 |
| --- | --- |
| `--workers N`、`--memory-mib N`、`--model-slots N` | 默认 3 个工作槽、288 MiB 预留池和 1 个模型槽 |
| `--policy fifo\|aware\|adaptive` | 本地默认 `fifo`，选择方法见[调度说明](adaptive.md) |
| `--priority-inheritance on\|off` | `adaptive` 默认开启，其他策略不支持开启。`off` 用于固定其他条件的对照实验 |
| `--peer-wait block\|always\|on-demand` | `adaptive` 默认按需让位，其他策略默认阻塞。`--yield-on-receive` 等同 `always`，不能重复指定 |
| `--memory-pressure P` | PSI 阈值，范围 0 到 100，默认 10。设为 0 可复现并发压到 1 的情况 |
| `--token-budget N`、`--wall-seconds N` | 达到已报告的令牌数或工作流时限后取消未完成任务。并发中的模型调用可能超出令牌预算 |
| `--no-compression` | 关闭块压缩，仍保留内容去重和共享 |
| `--cgroup-root DIR` | 指定已委派的 cgroup v2 目录，也可设置 `AGENTOS_CGROUP_ROOT` |

## 3. 守护进程与在线控制

一个终端运行 `build/agentosd`。默认共享 4 个工作槽、768 MiB 和 2 个模型槽，每个工作流默认使用至多 2 个工作槽，默认策略为 `aware`。服务启动时可用 `--per-workflow-workers` 调整单工作流默认值。客户端提交时可以指定 `--workers`、`--model-slots`、`--policy`、`--peer-wait`、`--priority-inheritance`、`--token-budget` 和 `--wall-seconds`。共享池总容量由服务控制。

在另一个终端提交任务。相同的 `--request-id`、工作流和配置会返回相同的 ID。若想重跑一次，请换用新的请求 ID 或省略该选项。

```bash
build/agentctl validate examples/unicode_repair.json
id=$(build/agentctl submit examples/unicode_repair.json --request-id unicode-demo --id-only)
build/agentctl watch "$id" --after 0
build/agentctl wait "$id" --timeout 30
build/agentctl inspect "$id" audit
build/agentctl pstree "$id"
```

| 命令 | 作用 |
| --- | --- |
| `status`、`top --once`、`ps [ID]` | 查看服务、资源和工作流或任务列表。终端上的 `top` 持续刷新表格。脚本请用 `top --json` 读取单次快照 |
| `validate FILE`、`submit FILE`、`run FILE` | 仅校验、提交后立即返回、提交并等待。可用 `-` 输入工作流 |
| `watch ID --after N`、`result ID`、`wait ID --timeout N` | 从指定序号之后追踪事件、立即查询结果、最多等待 N 秒 |
| `pstree ID`、`inspect ID TASK` | 查父子关系和节点详情。失败任务也可查询，详情包含 `error` |
| `pause ID TASK`、`resume ID TASK` | 暂停或恢复活动任务。暂停进程会继续占用已预留资源 |
| `reprioritize ID TASK N`、`kill ID TASK`、`cancel ID` | 调整优先级、取消单个任务、取消整个工作流 |
| `check DIR [--tests RELDIR]` | 在独立的沙箱副本中分别运行 `make all` 和 `make test`。指定测试目录时第二条命令改为 `make -C RELDIR test`，目录须在工作区内并提供 `test` 目标 |

控制套接字默认使用 `$XDG_RUNTIME_DIR/agentos/control.sock`。没有这个环境变量时，使用状态目录 `${XDG_STATE_HOME:-$HOME/.local/state}/agentos`。数据库位于状态目录的 `checkpoints-c.sqlite3`，与旧版数据库分开，不自动导入旧记录。自定义路径使用 `agentosd --socket PATH --database PATH`。直接父目录须由当前用户所有且仅本人可访问，建议权限 `0700`。客户端写成 `agentctl --socket PATH status`。

正常执行返回 0。工作流失败或取消返回 1，无效输入或请求失败返回 2，`result` 在工作流运行中返回 3。`wait` 超时返回 124，后台工作继续运行。详见[恢复语义](architecture.md)。

### 诊断和提交重试

`agentctl status` 的 `system` 字段采用 `agentos doctor` 的结构。前者反映服务进程的配置，后者反映当前终端的配置。`model` 是模型名称，`bwrap` 是主机上的可执行文件路径，未配置时分别为 `null`。布尔判断可读 `model_configured` 和 `bwrap_available`。委派目录的详情在 `cgroup_root` 对象中，未指定时为 `null`。需要路径字符串时读取 `cgroup_root_path`。诊断包括系统版本、内核、控制器和 CPU、内存、I/O 的十秒压力读数。

`submit FILE --request-id KEY` 重发相同工作流和选项时返回原 ID、当前状态和 `reused: true`。使用同一键提交不同内容会报冲突。需要识别重试时省略 `--id-only`。

### C 客户端

`make` 会生成静态库和[最小示例](../examples/client.c)。另一个程序可直接包含 [agentos_client.h](../include/agentos_client.h)，在仓库根目录编译并连接当前用户的服务。

```bash
cc -std=c11 -Iinclude examples/client.c build/libagentos.a -lcrypto -lutf8proc -lm -o build/client-example
build/client-example
```

- `agentos_client_new(NULL)` 选择默认套接字，也可传入路径。每次请求新建连接。使用结束后调用 `agentos_client_free`。
- `agentos_validate`、`agentos_submit` 和 `agentos_run` 接收工作流 JSON 字符串和可选的参数对象字符串。例如传入 `{"policy":"adaptive","priority_inheritance":false}` 可关闭继承。`priority_inheritance` 使用 JSON 布尔值。`agentos_run` 提交后等到终态。`agentos_request` 可发送单次请求，例如查询 `top`。
- `agentos_wait` 的超时单位为秒，0 表示无限等待。超时返回空指针，`agentos_timed_out` 为真。任务会继续执行，可用 `agentos_result` 查询或用 `agentos_cancel` 取消。
- `agentos_watch` 从指定序号之后回放。事件字符串只在回调内有效，回调返回非零值可结束监听。保存最后处理的 `seq` 即可续读。
- 返回的 JSON 字符串由调用方用 `free` 释放。空指针表示请求失败，用 `agentos_error` 取错误。拿到结果后仍需检查工作流的 `status`，包括 `FAILED` 和 `CANCELLED`。

## 4. 模型与工具

设置 `AGENTOS_MODEL_BASE_URL`、`AGENTOS_MODEL`，以及服务所需的 `AGENTOS_MODEL_API_KEY`。运行时在基础地址后添加 `/chat/completions`。也可使用本人所有、权限 `0600` 的普通文件 `${XDG_CONFIG_HOME:-$HOME/.config}/agentos/model.json`，键为 `base_url`、`model`、`api_key`。环境变量优先。`AGENTOS_MODEL_STREAM=1` 请求流式响应。可用 `AGENTOS_MODEL_BACKENDS` 提供逗号分隔的多个可信基础地址，环境变量中的密钥会用于这些地址。守护进程模式要在服务端配置模型。

`AGENTOS_MODEL_CAPACITY` 按后端指定并发上限和可选的 KV 预留预算，`AGENTOS_KV_ROUTING` 控制前缀偏好。默认开启多前缀路由。模型任务可用 `args.max_output_tokens` 显式限制输出。用 `build/agentctl status | jq .inference` 查看各后端的占用、冷却和服务端缓存命中率。详见[配置与统计口径](inference.md)。

```bash
build/agentos doctor
build/agentos goal '概括这段代码如何处理重复行，并引用原文' \
  --context-file examples/text_review.c --timeout 90 --wall-seconds 240
```

目标长度上限为 4096 字节。可重复传入最多 128 个 UTF-8 文件，连同文件名标题总计不超过 64 KiB。运行前请确认可以向所选服务发送目标、上下文、工具输出和依赖结果。调用可能产生费用。

先用独立程序验证文本去重，再选择是否接入模型。

```bash
printf 'Straße\nTest\nSTRASSE\n' | build/text-review -
```

预期 `duplicates` 为 `[[1,3]]`。在允许创建临时 systemd scope 并支持非特权命名空间的 Linux 主机上，可运行下列示例。

```bash
sample=$(mktemp)
printf 'Straße\nTest\nSTRASSE\n' > "$sample"
bash scripts/with-cgroup.sh build/agentos goal '用 duplicates 工具找出重复行' \
  --context-file "$sample" --tools examples/review-tools.json
```

[工具清单](../examples/review-tools.json)由用户指定 `description`、`workspace`、固定的 `argv` 和可选 `context_indices`。清单中的相对目录以清单所在目录为基准，直接编写 `tool` 任务时要用绝对路径。工具从标准输入读取含 `context`、`dependencies` 和 `input` 的对象，成功时以 0 退出并向标准输出写一个 JSON 对象。标准输出和标准错误分别读取，合计最多 48 KiB，超出即失败。工具以非零状态退出时，错误包含退出码和标准错误末尾最多 500 个字符，标准错误为空时取标准输出。诊断可能写入事件和数据库，请避免打印密钥。普通沙箱命令仍使用 1 MiB 合并输出限制。规划器只能选择已声明的工具。外部命令需要可用的 bubblewrap 和 cgroup v2 委派，条件不足会失败。运行时从服务进程或本地命令的 `PATH` 中查找 `bwrap`，只接受绝对目录。

## 5. 仓库修复与常驻安装

`bash scripts/demo-repository.sh` 使用 [C 示例仓库](../examples/repair)中的 `take_count` 越界错误，先定位源码并运行基线测试，再调用模型提出替换片段，默认最多验证三轮。脚本会给出临时证据目录，对通过测试的补丁执行 `patch --dry-run`。原文件不被覆盖。

需要登录后自动拉起服务时，先运行 `make install PREFIX="$HOME/.local"` 并将 `$HOME/.local/bin` 加入 PATH。执行 `bash scripts/install-user-service.sh` 会创建并启动当前用户的 systemd 服务。具备委派条件的主机可在安装时加 `--sandbox`。脚本拒绝覆盖已有单元文件。可用 `systemctl --user status agentos.service` 查看状态。
