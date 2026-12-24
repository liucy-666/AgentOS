# Telecom 双方回放

本实验观察两方需要交替更新同一移动服务状态时，有限工作槽能否支撑完整的交接过程。执行输入为固定版本的 50 个英文 Telecom 任务。模型不会在运行中生成新动作。

## 获取数据与执行

```bash
make -j2
bash scripts/fetch-traces.sh
build/agentbench telecom --workers 1 --memory-mib 512 --policy adaptive --concurrency 4
```

缓存中的 `telecom.json` 来自 [τ²-bench 英文任务](https://github.com/sierra-research/tau2-bench/blob/9daa383b5fe51615248e320759c86a9e100ba5fa/data/tau2/multilingual/en/telecom_tasks_en.json)。[下载脚本](../scripts/fetch-traces.sh)按固定 Git 对象 ID 校验输入。

## 一条任务如何回放

1. [Telecom 状态实现](../benchmarks/telecom.c)读取初始化动作、电话号码、参考动作和环境断言。按发起者变化划分连续操作，在用户端补一次状态栏检查，在客服端补一次按号码查询。
2. [回放器](../benchmarks/trace.c)生成 `user` 和 `assistant` 两个 `peer_exchange` 任务，两者通过 `handoff` 通道交替传递状态。每个任务预留 256 MiB，单任务时限为 30 秒。
3. 每一段动作由 C 工作进程执行。后一段检查收到的轮次，继续更新状态。检查项覆盖移动数据、服务状态、网速、流量充值、欠费和 MMS。出现未支持的动作或断言会使回放失败。
4. 调度器核对消息轮次和最终断言。汇总报告将运行失败、调用数量和断言数量分列，便于识别缺失输入、交接异常或状态更新错误。

## 单轮验收值

| 指标 | 预期 | 解释 |
| --- | --- | --- |
| `offered` / `completed` / `failed` | 50 / 50 / 0 | 全部工作流完成 |
| `worker_launches` / `messages` | 125 / 125 | 每一段执行和交接各一次 |
| `calls` | 320 | 220 个参考动作，加上每题 2 个诊断动作 |
| `assertions` | 89 | 所有环境断言都满足任务要求 |
| `peak_slots` | 1 | 对应上面的单工作槽命令 |

`--repeat N` 会重复整套语料，计数按轮数累计。`yields` 会受任务交错顺序影响。50 个任务通过表示已知参考动作在 C 版状态模型上满足断言，不能用作在线模型解决新任务的准确率。

## 复现资源对照

```bash
bash scripts/compare-telecom.sh build/telecom-compare
```

请使用新的目录。打开 `build/telecom-compare/results.html`，先比较 `completed`、`failed` 和 `assertions`，再比较 `p95_ms` 和 `throughput`。记录运行机器与资源设置。[调度说明](adaptive.md)给出了主动制造并发上限为 1 的小型复现。旧的 `telecom*.html` 和 `telecom*.csv` 仅供追溯迁移前的实验。
