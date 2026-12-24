# AgentOS C 版验收

## 本地执行

在 Linux 上安装 [README](../README.md) 列出的依赖，从仓库根目录执行。默认测试使用本机 Unix 套接字和回环 HTTP 服务，不需要外部模型账号。测试环境应允许创建子进程、监听本地套接字和写入临时目录。

```bash
make -j2
make test
out=$(mktemp -d build/evidence.XXXXXX)
bash scripts/accept.sh "$out"
make bench
```

[验收脚本](../scripts/accept.sh)会再次运行测试，在指定目录保存证据。`--events` 要求文件尚未存在，因此每次验收请使用新目录。`make clean` 会删除整个 `build/`，如需保留证据，请先另存。

| 证据 | 核对内容 |
| --- | --- |
| `platform.json`、`tests.txt` | 平台能力、模型配置状态和 C 测试结果 |
| `repair-summary.json`、`repair-tree.txt` | 9 个成功节点及其父子关系 |
| `repair.jsonl`、`retry.json` | `audit` 的退出码依次为 42 和 0 |
| `repair.patch`、`repair-context.json` | `git apply --check` 成功，保留上下文计数 |
| `isolation-summary.json`、`isolation-states.txt`、`isolation.jsonl` | 故障示例按预期返回 1，4 个成功、3 个失败、1 个跳过 |
| `priority.jsonl`、`priority.csv`、`priority.html` | 同一单槽工作流各执行 10 次，对照让位后的调度间隔、组长等待和总耗时 |
| `inference.jsonl`、`inference.csv`、`inference.html` | 三组离线推理路由各 10 轮，同一统计窗口核对匹配次数和路由变化次数 |
| `context-storage.json`、`peer.json` | 共享载荷与一个工作槽下的消息交接 |

`make test` 运行六组 C 测试，最后再检查独立文本工具的重复行输出。

- [运行时测试](../tests/runtime.c)覆盖非法输入、动态任务批量回滚、重试、资源限制、内存压力下的并发控制、消息顺序、检查点恢复、上下文窗口、模型前缀路由和工具授权。
- [优先级测试](../tests/priority.c)比较正反两种声明顺序，覆盖共享前驱、多方通道、暂停、取消、动态调整优先级、恢复后重新计算、连续就绪老化、其他工作流占用内存、消息环和 1,024 个任务的长链。
- [推理容量测试](../tests/inference.c)检查后端配置、并发和 KV 预留、跨工作流争用、暂停与取消、恢复与让位、模板隔离、历史淘汰、限流恢复、缺失计数和三组路由顺序。
- [工具与进程测试](../tests/tools.c)用测试启动器验证双管道背压、48 KiB 边界和超限、UTF-8 诊断、非法 JSON、PATH 查找和退出宽限期。该启动器只生成测试数据，无法验证实际命名空间隔离。
- [轨迹测试](../tests/traces.c)用小型本地数据检查 Telecom 消息交接和断言、Retail 调用与观测配对，以及最终状态不一致的情况。
- [集成测试](../tests/integration.c)检查 CSV 和 HTML 的实验参数，并启动真实服务进程验证静态库调用、等待超时后任务继续、事件回调续读、诊断字段、表格与 JSON 输出、测试目录参数、请求去重、重启、暂停、恢复、取消、失败节点查询与事件回放。本机模拟模型用来验证格式回退、证据过滤、预算耗尽后不再启动新任务、HTTP 429 后换后端重试、输出上限与缓存统计。

## 公开数据与 Linux 委派

```bash
make traces
bash scripts/with-cgroup.sh bash scripts/check-cgroup.sh
```

第一条命令在缓存缺失时联网下载固定 JSON，核对对象 ID 后回放 50 条 Telecom 轨迹和两轮各 115 条 Retail 轨迹。详见[各项指标和参考计数](baselines.md)。

第二条命令需要 systemd 临时 scope 权限和 cgroup v2 的 CPU、内存、进程数控制器。它检查 25% CPU 配额、64 MiB 内存上限及其 90% 软限额、节流记录、进程退出码和子组清理。[恢复测试](../scripts/check-recovery.sh)在新建的委派目录中启动私有服务，通过 `cgroup.events` 确认冻结和解冻。测试会额外启动一个休眠进程并将其放入受管子组，确保强制中断服务后仍有进程存活。使用同一数据库重启，检查旧进程被终止、原来的子组消失、无关子组保留，以及暂停任务能通过 `SIGTERM` 结束。`doctor` 的 `sandbox_configured` 仅表示依赖与委派检查通过。是否允许实际创建命名空间，还需要运行隔离命令确认。

## 可追溯的验证记录

[提交 634f815 的 Linux 验收](https://github.com/liucy-666/AgentOS/actions/runs/51550740316)覆盖了优先级继承的 C 测试、CLI 与 SDK 参数、幂等重试和 10 轮配对基准。见[实验数据](priority-634f815.csv)和[读数说明](baselines.md#单槽优先级对照)。前端测试用内存中的测试对象核对六个样本、定位跳转和打包脚本完整性，页面视觉效果仍需在浏览器中查看。真实 cgroup 冻结和残留进程清理通过。运行器拒绝 bubblewrap 配置回环网卡，隔离工具执行用例跳过。

[提交 6629ca3 的 Linux 验收](https://github.com/liucy-666/AgentOS/actions/runs/51540289365)另外验证了 C 客户端库、事件续读、等待超时、诊断与命令行输出。

[提交 a0602ae 的 Linux 验收](https://github.com/liucy-666/AgentOS/actions/runs/51539537986)通过了双管道、退出宽限期和实际委派恢复测试。运行器拒绝 bubblewrap 配置回环接口，真实隔离工具测试跳过。

[提交 f2e8fb9 的 Linux 验收](https://github.com/liucy-666/AgentOS/actions/runs/51519475013)在 Ubuntu 24.04 上通过编译、运行时与集成测试、离线基准、公开回放、安装和 cgroup 限额检查。Telecom 通过 89 项断言，Retail 每轮 66 个最终状态一致。该运行器限制非特权命名空间，bubblewrap 实际工具执行测试被跳过。其余测试使用本机模拟模型，未验证付费端点、完整模型修复流程和 Linux 5.15 虚拟机实验。

最新结果可在 [agentos-c 的 Actions 记录](https://github.com/liucy-666/AgentOS/actions/workflows/c.yml?query=branch%3Aagentos-c)按提交核对。请同时查看 `Verify delegated Linux limits` 日志中的通过项和跳过项。

## Windows 与 Docker Desktop

切换到 Linux 容器，在仓库根目录执行 PowerShell 命令。

```powershell
.\accept.ps1
```

[脚本](../accept.ps1)用 [Ubuntu 24.04 镜像](../scripts/Dockerfile)编译。构建阶段需要联网获取基础镜像和依赖，验收容器使用 `--network none`。结果保存到 `ccfa-workfiles\checks\agentos-c\<运行 ID>`。容器步骤覆盖离线验收，公开数据和宿主机委派检查另外执行。
