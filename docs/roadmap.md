# Dawnray roadmap

[Contribute](../CONTRIBUTING.md) · [简体中文](#参与试用)

[Install Dawnray](../README.md#installation) to evaluate recovery in an existing application. The milestones below describe what to measure during a trial.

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

[安装 Dawnray](../README.zh-CN.md#安装) 后，请先独立运行[跨进程实验](experiment.md#评论已发出但回执丢失)，再从实际工作流里选一项操作，用模拟数据验证中断后能否恢复。我们希望开发者能在五分钟内独立完成首次验证，还需要通过试用确认这个目标是否可行。请记录从安装到首次核实成功花了多久、哪里需要帮助、改动了哪些业务代码，以及外部服务实际执行了几次。

前两周重点了解安装和运行时遇到的困难。首月关注如何保留已有的图并接入 Dawnray，第二个月比较手工核实与使用框架适配器的差异，第三个月了解持续使用、版本升级和社区贡献的情况。

请通过仓库的试用反馈表提供复现问题所需的最少信息。无需上传数据库、快照、业务文本、用户身份或密钥。公开引用案例前须征得提供者同意。
