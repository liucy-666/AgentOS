# C 版基准与复现

从仓库根目录运行 `make -j2`。`build/agentbench` 每次在标准输出写一行 JSON，诊断信息写到标准错误。`build/agentreport` 校验结果后导出 CSV 或 HTML。用 `compression` 区分压缩配置，用 `trial` 区分 Retail 轮次。保留原始 JSONL，便于追查参数和分轮结果。

## 离线基准

```bash
make bench
out=$(mktemp -d build/bench.XXXXXX)
build/agentbench context --repeat 3 > "$out/results.jsonl"
build/agentbench context --repeat 3 --no-compression >> "$out/results.jsonl"
build/agentbench peer --workers 1 --memory-mib 96 --repeat 4 >> "$out/results.jsonl"
build/agentbench workflow --file examples/team_review.json --concurrency 2 >> "$out/results.jsonl"
build/agentreport csv "$out/results.jsonl" > "$out/summary.csv"
build/agentreport html "$out/results.jsonl" > "$out/summary.html"
```

| 子命令 | 工作负载 | 重点观察 |
| --- | --- | --- |
| `context` | 8 个读者共享 1 MiB 基础块，各自追加私有记录 | `logical_bytes` 和 `stored_bytes`。关闭压缩仍会去重 |
| `peer` | 双方交替发送提案、反馈和修订 | `messages`、`yields`、完成数 |
| `pressure` | 12 个进程分别尝试申请 12 到 24 MiB 内存 | 峰值工作槽、拒绝分配、子进程 CPU 时间 |
| `repair` | 离线 Unicode 工作流，包含一次重试和一次修订 | 节点完成、进程启动次数、耗时 |
| `workflow --file FILE` | 自定义工作流 | 相同输入在各组参数下的差异 |
| `repository` | C 示例仓库中的真实编译与修复 | 需要模型服务、委派的 cgroup 和 bubblewrap，可能产生费用 |
| `telecom`、`retail` | 固定语料的两方状态回放 | 断言通过数、最终状态一致数和回放完成数 |

默认采用 `adaptive`、2 个工作槽、512 MiB、并发 1、重复 1 轮。`--workers` 限制同一资源池内同时运行的任务数，`--concurrency` 限制同时推进的工作流数，`--repeat` 重复整套输入。比较策略时固定 `--peer-wait`，避免把让位策略的差异算入调度收益。`--memory-mib` 控制调度器预留容量。硬件、内核、CPU 负载和资源组配置也会影响耗时。

## 公开数据回放

```bash
make traces
bash scripts/compare-telecom.sh build/telecom-run
bash scripts/compare-adaptive.sh build/adaptive-run
```

两条对比脚本要求全新的输出目录，可在第二个参数指定数据缓存。前者对比 1 或 2 个工作槽下的 `always` 和 `on-demand`，生成 `results.jsonl`、`results.csv` 和 `results.html`。后者对两种数据集分别组合 1 或 2 个工作槽和三种策略，生成 `results.jsonl`、`report.csv` 和 `report.html`。

[下载脚本](../scripts/fetch-traces.sh)只获取 JSON，固定 [τ²-bench](https://github.com/sierra-research/tau2-bench/tree/9daa383b5fe51615248e320759c86a9e100ba5fa) 和 [τ-bench](https://github.com/sierra-research/tau-bench/tree/59a200c6d575d595120f1cb70fea53cef0632f6b) 的版本。每个文件都用 `git hash-object --no-filters` 比对预期 Git 对象 ID。默认缓存为 `build/data`，已有文件不匹配时停止。离线复跑可把校验过的缓存作为 `--data DIR` 传入。

```bash
build/agentbench telecom --data build/data --workers 1 --concurrency 4
build/agentbench retail --data build/data --trial 0 --concurrency 2
build/agentbench retail --data build/data --trial 1 --concurrency 2
```

| 数据集 | 单轮完成数 | 调用数 | 正确性检查 |
| --- | --- | --- | --- |
| [Telecom](telecom.md) | 50/50 | 320 | 89 个环境断言全部通过 |
| Retail 0 | 115/115 | 794 条历史调用和 578 条参考调用 | 66/115 个最终状态一致 |
| Retail 1 | 115/115 | 844 条历史调用和 578 条参考调用 | 66/115 个最终状态一致 |

[Retail 实现](../benchmarks/retail.c)核对工具调用与观测顺序，在同一份只读订单、商品和用户目录上分别回放历史动作和参考动作。两边独立记录修改，去掉恢复原值的记录，再比较订单和用户的净变化。`completed` 表示执行完回放并完成审计，`matching_states` 表示比较结果一致。每轮的 49 个不一致案例仍计入完成数，不能据此声称任务正确率为 100%。

## 解读指标

- `throughput` 是成功工作流数除以整批运行秒数。`p50_ms`、`p95_ms` 和 `p99_ms` 对已完成工作流按耗时排序后取相应位置。尚未开始的用例排队时间不计入单次工作流延迟。
- `within_1s` 到 `within_5s` 是各期限内完成的数量。比较按期完成比例时使用 `offered` 作分母，同时报告 `failed`。
- `worker_launches` 是实际启动的执行进程数。消息步骤可以在调度器内完成。`max_child_rss_kib` 为子进程的最大驻留集，不能代替整机峰值内存。`cache_hit_ratio` 缺少模型输入令牌统计时为空。

## 适用范围与历史数据

这些结果覆盖固定语料中的操作和状态检查。C 回放不会重新调用模型生成对话，也不复现第三方工具逐字输出。LangGraph、AutoGen、CrewAI 和 AIOS 的旧 SDK 对照实验留在[迁移前的实验记录](https://github.com/liucy-666/AgentOS/blob/f602b1cb59371dfaeeca0d2594daf89623d58128/docs/baselines.md)。本分支不安装或运行这些 SDK。`docs/` 已存的 CSV、HTML 和图表均属历史资料。

[Linux 5.15 对照脚本](../scripts/compare-linux515.sh)适用于有 KVM、QEMU、静态 BusyBox、cpio 和指定内核包的 x86-64 环境。按脚本要求提供匹配校验值的内核包、数据缓存和新输出目录。此虚拟机实验独立于默认 CI。
