# StorePilot 文档

第一次运行请从[本地启动](../README.md#本地启动)开始。想直接看一笔巡检如何形成待审草案和执行回执，可以先看[工作台演示](showcase/README.md)。

| 想了解什么 | 阅读入口 |
| --- | --- |
| 订单发布后，谁负责巡检、审批和回执 | [系统架构](architecture/README.md) |
| 如何调用 HTTP 接口、读取 SSE 和处理重试 | [接口契约](api/README.md) |
| 如何配置环境、检查就绪、备份和恢复 | [部署手册](deployment/README.md) · [远程演示草案](deployment/remote-demo.md) |
| 如何复跑离线测试、核对数据来源 | [验证指南](testing/README.md) · [商品资料与原文回查](testing/product-evidence.md) |
| 有哪些公开演示和版本变化 | [工作台截图](showcase/README.md) · [变更日志](CHANGELOG.md) |

复跑所需的合成样本、固定候选和评分输入放在 [tests/fixtures](../tests/fixtures/)。运行日志、数据库与个人配置保留在各自的本地环境。
