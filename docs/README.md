# StorePilot 文档

第一次访问可以先看[巡检到人工审批的截图](showcase/README.md#1-三商品巡检审批与复盘)，或按[本地启动](../README.md#本地启动)运行模拟实例。

| 你想做什么 | 从这里开始 |
| --- | --- |
| 理解一次巡检如何跨进程完成 | [订单到回执](architecture/README.md#一条订单到审批的链路) · [任务、轮次与接管](architecture/README.md#任务轮次与接管) |
| 接入工作台或排查重试 | [订单同步](api/README.md#店铺订单sqlite) · [后台巡检与事件](api/README.md#后台巡检订阅与事件sqlite) · [审批与回执](api/README.md#工作群商品运营本地-sqlite-测试) |
| 启动和维护实例 | [环境变量](deployment/README.md#环境变量) · [Web 与消费者](deployment/README.md#封闭运行与启动额度) · [备份与恢复](deployment/README.md#备份与恢复) |
| 复现结果或核对原文 | [验证指南](testing/README.md) · [商品资料与原文回查](testing/product-evidence.md) |
| 查项目历史与演示范围 | [工作台演示](showcase/README.md) · [远程演示草案](deployment/remote-demo.md) · [变更日志](CHANGELOG.md) |

复跑所需的合成样本、固定候选和评分输入放在 [tests/fixtures](../tests/fixtures/)。运行日志、数据库与个人配置保留在各自的本地环境。
