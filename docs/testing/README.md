# 验证指南

在仓库根目录执行命令。先按[本地启动](../../README.md#本地启动)准备 Python 3.12 隔离环境。Core 和 Full 还需要[安装 Playwright 与 Chromium](../../README.md#离线评测与浏览器演示)。

## 选择验证范围

| 目的 | 入口 | 如何判断 |
| --- | --- | --- |
| 检查文档链接、截图和固定测试输入 | [文档检查](../../tests/unit/test_public_docs.py) · [资料读取检查](../../tests/integration/test_fixture_paths.py) | 可离线运行，无需登录平台或加载模型权重 |
| 回放主要工作流 | [Core](../../scripts/run_acceptance.py) | 固定模型与隔离数据库，包含浏览器交互 |
| 增加真实公开历史数据的浏览器验证 | [Full](../../scripts/run_acceptance.py) | 先核对 Criteo 聚合库摘要、完整性和数据来源 |
| 核对原文、授权和版本 | [商品资料专项](product-evidence.md) | 按专项要求准备嵌入模型，逐条回查原文 |

```powershell
$python = '.\.venv\Scripts\python.exe'
$env:AD_OFFLINE_ACCEPTANCE = '1'
$env:PYTHON_DOTENV_DISABLED = '1'
$env:PLAYWRIGHT_BROWSERS_PATH = '0'
& $python -B -X utf8 -m unittest -v tests.unit.test_public_docs tests.integration.test_fixture_paths
& $python -B -X utf8 -m scripts.run_acceptance --mode core
```

Full 需要先按[公开历史导入步骤](../../README.md#计划历史与可计算诊断)生成本机聚合库，再运行下列命令。

```powershell
& $python -B -X utf8 -m scripts.run_acceptance --mode full
```

每轮会在 `logs/acceptance/` 下生成独立目录。先读该轮的 `report.json`，再按失败分组查阅 `stdout.log` 和 `stderr.log`。门禁成功要求进程退出码为 0、报告中 `ok` 为真且没有漏跑或跳过。固定回放只能验证对应的本地流程。真实模型质量、远端写入和部署容量需要单独评测。

## 按功能复跑

在新 PowerShell 窗口进入仓库根目录。下面的命令使用本地模拟输出。订单事实测试会真正轮询一次消费者，所以要为这个测试进程提供激活标识。

```powershell
$python = '.\.venv\Scripts\python.exe'
$env:AD_OFFLINE_ACCEPTANCE = '1'
$env:PYTHON_DOTENV_DISABLED = '1'
$env:LLM_PROVIDER = 'mock'
$env:STOREPILOT_INSPECTION_ACTIVATION_ID = [guid]::NewGuid().ToString("N")

# 计划历史与归档、销量事实、请求账本、最终回复完整性
& $python -B -X utf8 -m unittest -v tests.test_a2_plan_lifecycle tests.test_a2_order_facts tests.test_a2_order_request_ledger backend.agent.tests.test_reply_completion

# 商品问答、资料归属、切版与撤权
& $python -B -X utf8 -m unittest -v tests.test_product_evidence tests.test_task044_t2_r3_scope tests.test_task044_t2_r6_scope

# Listing 证据、并发批准、回执失败回滚
& $python -B -X utf8 -m unittest -v tests.test_listing_operations tests.test_listing_workgroup
```

若要增加 Olist 订单导入回归，先将固定 v2 的 `olist_orders_dataset.csv.zip` 和 `olist_order_items_dataset.csv.zip` 放入 `logs/ecommerce-olist-source/v2/`，保留原始压缩包。先与[导入器记录的 SHA-256](../../scripts/orders_import.py)比对，再执行 `& $python -B -X utf8 -m unittest -v tests.test_orders`。此组包含公开历史数据导入及 Amazon 接口回放，未连接真实店铺。

## 复跑输入放在哪里

| 资料 | 用途 |
| --- | --- |
| [商品资料](../../tests/fixtures/product_evidence/) | 合成原文、题目、评分依据和用来对照的历史候选 |
| [计划指标](../../tests/fixtures/plan_metrics/) | [Criteo 来源清单](../../tests/fixtures/plan_metrics/criteo-provenance.json)、两窗样本和判分依据 |
| [跨窗复核](../../tests/fixtures/ad_review/) | [窗口 SQL](../../tests/fixtures/ad_review/cross_window/window.sql)、[复算 SQL](../../tests/fixtures/ad_review/cross_window/review.sql)、[条件变体](../../tests/fixtures/ad_review/conditional_detail/)与[工作群样本](../../tests/fixtures/ad_review/workgroup/) |
| [搜索词报表](../../tests/fixtures/search_terms/) | 模拟上传、字段映射及诊断用例 |

脚本通过[统一路径定义](../../scripts/fixture_paths.py)定位资料。带有冻结摘要的输入要保留原始字节和换行。变更样本或参考结果时应建立新版本，保留原来的评分依据。

## 哪些内容留在本机

- `data/public/`、`data/plan_metrics/` 存放下载的公开原始数据和本地聚合库。
- `logs/`、`artifacts/`、`output/` 存放逐轮输出、调试记录和恢复副本。新测试若需要历史结果，只提取可公开且复跑必需的字段。
- 本地凭据放在未跟踪的环境文件中。发布截图前检查账号、店铺和访问令牌，公开演示使用合成资料。
