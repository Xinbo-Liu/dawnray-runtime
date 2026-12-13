# Dawnray roadmap

[Contribute](../CONTRIBUTING.md) · [简体中文](#参与试用)

Use [Beta 2 from PyPI](../README.md#installation) to evaluate recovery in an existing application. The milestones below describe what to measure during a trial.

| Window     | What to try                                                                                                                            | Evidence that helps decide what comes next                                                                    |
|------------|----------------------------------------------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------|
| Days 1–14  | Install from a clean environment and [restart a worker](experiment.md).                                                                | Time to first result, first confusing step, and the number of service writes.                                 |
| Days 15–30 | Replace [one graph node](../integrations/langchain/README.md) or wrap [one independent call](../integrations/langchain/middleware.md). | How much application code changed, whether the original graph persisted, and how dependent calls behaved.     |
| Days 31–60 | Try a real workflow using synthetic inputs. Compare against manual lookup.                                                             | A minimal redacted example, how permissions changed and whether a second person can reproduce the result.     |
| Days 61–90 | Repeat across restarts, review storage retention, and plan an upgrade.                                                                 | Independent projects returning for another release, recurring integration difficulties and contributed fixes. |

## What counts as adoption

Measure a first run from the first install command to a verified result. Record the Python and framework versions, whether dependencies were cached and whether assistance was needed. The initial goal is a self-guided run in under five minutes. Separately count projects that report using the package beyond the demo, public case studies with consent and contributors outside the maintainer team. Count a project only once. Package downloads and stars describe interest, not repeat use.

A smaller reproducible issue can be more useful than a broad feature request. Tell us which operation might have succeeded, which receipt was available, and whether the provider can reliably look it up. Do not send logs with private data. The runtime has no usage reporting.

## 参与试用

从 [PyPI 安装 Beta 2](../README.zh-CN.md#安装) 后，先尝试独立完成[跨进程实验](experiment.md)，再挑选一项真实工作流中的操作，用模拟数据验证故障恢复。记录安装到首次核实成功的时间、是否需要帮助、修改的业务代码以及外部操作的实际次数。目标是让开发者在五分钟内自主跑通。这个目标还需要外部试用验证。

前两周重点观察安装和运行，首月验证原图接入，第二个月比较手工核实与框架适配，第三个月跟踪重复采用、升级和社区贡献。请通过仓库的试用反馈表提供最小复现。无需上传数据库、快照、业务文本、用户身份或密钥。案例对外引用前须征得提供者同意。
