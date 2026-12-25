# RelayOS · C11 版

RelayOS 是一个运行在 Linux 用户态的多 Agent 运行时。你可以用 JSON 描述任务、依赖和消息通道，也可以让模型根据目标生成计划。调度器在工作槽、内存和模型并发预算内执行任务，记录事件，并支持从 SQLite 检查点恢复工作流。

项目使用 RelayOS 作为产品名。仓库名仍为 `AgentOS`，C11 版在 `agentos-c` 分支开发，可执行文件使用 `relayos`、`relayosd`、`relayctl`、`relaybench` 和 `relayreport`。为兼容现有客户端和部署，C 接口、`AGENTOS_*` 环境变量、配置与状态目录沿用原名。

[运行时控制台](docs/console.md) · [使用指南](docs/user-guide.md) · [运行时设计](docs/architecture.md) · [调度策略](docs/adaptive.md) · [推理容量与 KV Cache](docs/inference.md) · [基准复现](docs/baselines.md) · [Telecom 回放](docs/telecom.md) · [验收](docs/verification.md) · [演示提纲](docs/defense.md)

## 打开本地控制台

在浏览器中打开 [console/index.html](console/index.html)，无需启动服务。默认展示三组推理路由。逐行点击 C2，查看同一个请求被送到哪个后端、是否有相同前缀以及预留多少容量。切换到「单槽评审」可以对比优先级继承。支持导入 JSONL、实时跟随、逐步回放和单文件打包，详见[演示与采集指南](docs/console.md)。

## 推理请求发给谁

先检查每个后端的并发与 KV 预算，再在负载接近的候选中优先选择有相同上下文前缀的后端。下面的离线对照使用两个逻辑后端，无需密钥。

```bash
for mode in off last on; do
  build/relaybench inference --kv-routing "$mode" --repeat 10
done
```

每组 70 次请求中，匹配到近期前缀的请求分别为 10、30 和 40 次。服务端实测的缓存命中率另行统计，离线样例中为空。后端配置、过载退让、统计口径和示例见[推理容量与 KV Cache 路由](docs/inference.md)。

## 从一个工作槽运行三个 Agent

以下命令适用于 Ubuntu 24.04。在仓库根目录执行，示例和自动化测试无需配置模型密钥。

```bash
sudo apt-get update
sudo apt-get install -y build-essential libssl-dev libcurl4-openssl-dev libsqlite3-dev \
  libutf8proc-dev zlib1g-dev git curl jq diffutils patch bubblewrap
make -j2
make test
build/relayos run examples/team_review.json --workers 1 --memory-mib 96 --policy adaptive
```

在[三人评审](examples/team_review.json)中，测试员先发送消息，组长要求先读评审员的回复。组长让出唯一的工作槽，评审员得以运行。结果中的 `counts.SUCCEEDED` 应为 3，`states.lead.result.received` 中的发送者依次为 `reviewer` 和 `tester`。

## 高优先级任务为什么还要等

[单槽评审](examples/priority_review.json)里，组长等待评审回复，评审依赖校验和取数。三个独立后台任务的优先级都高于取数。使用同一组输入，比较两次运行。

```bash
build/relaybench priority --priority-inheritance off --repeat 10
build/relaybench priority --priority-inheritance on --repeat 10
```

两组都按需让位。重点对照 `immediate_handoffs`、组长等待中位数 `lead_wait_p50_ms` 和完整工作流中位数 `p50_ms`。详见[调度规则](docs/adaptive.md)、[基准口径](docs/baselines.md#单槽优先级对照)和[一次 Linux 实测](docs/priority-634f815.csv)。

## 看一次故障重试和补丁生成

```bash
out=$(mktemp -d build/demo.XXXXXX)
build/relayos run examples/unicode_repair.json --policy aware --events "$out/repair.jsonl" > "$out/result.json"
build/relayos pstree "$out/repair.jsonl"
build/relayos inspect "$out/repair.jsonl" audit
build/relayos context "$out/repair.jsonl"
jq -r '.states.integrate.result.patch' "$out/result.json" | git apply --check
```

这个离线示例会生成 9 个任务。`audit` 首次以 42 退出，重试后成功。第一个候选方案没通过 Unicode 用例，后续任务补上大小写折叠处理。最后一条命令只检查补丁能否应用到 [labels.c](examples/labels.c)，工作区文件保持原样。

## 用守护进程提交和跟踪工作流

在第一个终端启动服务。

```bash
build/relayosd --workers 2
```

在第二个终端进入同一仓库，执行以下命令。

```bash
id=$(build/relayctl submit examples/peer_review.json --workers 1 --policy adaptive --id-only)
build/relayctl watch "$id"
build/relayctl result "$id"
build/relayctl top --once
build/relayctl top --json | jq .status.system
```

服务按用户保存事件、任务状态和消息。停止后，使用同一数据库重启即可恢复未完成的工作流。配置位置和恢复语义见[使用指南](docs/user-guide.md)。

也可以从 C 程序直接提交工作流。启动服务后运行 `build/client-demo`，查看返回的任务状态。见[客户端示例](examples/client.c)和[编译与调用说明](docs/user-guide.md#c-客户端)。

## 构建产物

| 程序 | 用途 |
| --- | --- |
| `build/relayos` | 本地运行、目标规划、环境诊断和日志回放 |
| `build/relayosd` | 常驻服务、共享资源和检查点 |
| `build/relayctl` | 在线提交、查询、暂停、恢复和取消 |
| `build/libagentos.a`、`include/agentos_client.h` | 同步 C 客户端，支持提交、等待、取消和事件回调 |
| `build/text-review` | 独立文本去重程序和 JSON 工具示例 |
| `build/relaybench` | 调度、上下文、修复和公开数据回放基准 |
| `build/relayreport` | 将基准结果转换为 CSV 或 HTML |

可用 `make install PREFIX="$HOME/.local"` 将命令、客户端头文件和静态库分别安装到 `~/.local` 下的 `bin`、`include` 和 `lib`。前三个入口共享同一个二进制文件。运行时、测试、基准程序和示例工具使用 C，构建及验收脚本使用 Make、Bash 和 PowerShell。JSON 库及授权见 [vendor/cJSON](vendor/cJSON)。

## 选择下一步

- `make bench` 执行离线基准。`make traces` 首次运行会下载固定版本的公开数据，校验后回放 Telecom 和 Retail。
- `build/relayos doctor` 检查当前配置。`goal` 需要兼容 Chat Completions 的模型服务。外部工具和[仓库修复演示](examples/repository_repair.json)还需要 cgroup v2 委派及可工作的 bubblewrap。
- Windows 用户可用 Docker Desktop 的 Linux 容器执行 `.\accept.ps1`。详见[验收步骤](docs/verification.md)。

本分支为 `agentos-c`。`docs/` 下保留的历史 HTML、CSV 和图表来自迁移前的实验。C 版结果请按[基准说明](docs/baselines.md)重新生成，比较时请区分工作流完成率和最终状态一致率。
