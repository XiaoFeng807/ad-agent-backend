# StorePilot · 电商运营 Agent 工作台

StorePilot 将订单、广告报表和商品资料放到同一条处理流程里。Agent 查证据、提出修改建议，运营人员核对原文后批准，服务端在写入前再次检查权限和数据版本。当前支持在本地 SQLite 中更新商品五点并保存执行回执。

[本地启动](#本地启动) · [工作台演示](docs/showcase/README.md) · [系统架构](docs/architecture/README.md) · [API](docs/api/README.md) · [验证指南](docs/testing/README.md) · [全部文档](docs/README.md)

![工作台展示三款商品的销量、巡检结果和带原文的待审批五点](docs/showcase/07-operations-approval.png)

## 一次审批，三种处理结果

假设运营人员根据近七天 **30 件**的销量拿到一份商品修改建议。点击批准时，系统重新核对这份建议用到的依据。

| 首次批准时的情况 | 处理结果 |
| --- | --- |
| 依据仍然有效 | 商品升一个版本，更新和回执一起提交。响应丢失后再次确认同一动作，可读回原回执。 |
| 订单更正后变成 **37 件** | 返回 `409`。有读权的人能看到变化原因，旧提案不会改商品。 |
| 订单读权已撤销 | 返回 `404`，隐藏受限依据。已执行动作按当前权限读回。 |

[看审批与复盘截图](docs/showcase/README.md#1-三商品巡检审批与复盘) · [看审批事务](backend/database/listing_operations.py) · [看并发及回滚测试](tests/test_listing_workgroup.py)

## 可以做什么

| 业务任务 | Agent 的处理方式 |
| --- | --- |
| 查销量和巡检 | 在授权店站和 SKU 范围内比较日期窗，区分已知零销量、缺少覆盖和订单冲突。工作群订阅可响应订单发布或补报，后台完成巡检。 |
| 商品资料问答 | 按店铺、站点、SKU 和生效版本检索，回答带可点击的原文引用。多项问题分别核验证据，缺项会单独指出。 |
| Listing 五点和复盘 | 生成附原文的待审五点。服务端批准时重新核验权限、版本和依据，审批后读回实际版本，并从原回执查看下一周期销量。 |
| 广告搜索词诊断 | 上传 Sponsored Products 报表，核对样本、商品归属和资料，再建议改标题、复核投放或继续观察。标题草案支持校验与复制。 |
| 广告 CTR 独立复核 | 主 Agent 选择直查或临时派单。取证 Worker 可并行查询指标和规则，复核 Worker 等待已核验产物，工作台实时展示进度。 |

主要组件包括 Python 3.12、FastAPI、SQLite 和 SSE。模型 Provider、BGE、Chroma 与 Docker Compose 的使用条件见[部署与配置](docs/deployment/README.md)。

## 本地启动

服务入口是 [`fast_server.py`](fast_server.py)，由 Uvicorn 启动 `fast_server:app`。仓库内的 `uv.lock` 和 `locks/` 固定了依赖版本。下面用 Python 3.12 在 Windows PowerShell 启动隔离的本地模拟实例。

```powershell
py -3.12 -m venv .venv
$python = '.\.venv\Scripts\python.exe'
& $python -m pip --isolated install --require-hashes -r locks/acceptance.txt

$env:AD_OFFLINE_ACCEPTANCE = '1'
$env:APP_STARTUP_MODE = 'demo'
$env:DIAGNOSIS_MYSQL_ENABLED = '0'
$env:PYTHON_DOTENV_DISABLED = '1'
$env:LLM_PROVIDER = 'mock'
$env:JWT_SECRET = & $python -c "import secrets; print(secrets.token_urlsafe(32))"
$demoDir = New-Item -ItemType Directory -Path ("logs/local-demo-" + [guid]::NewGuid().ToString("N"))
$env:DIAGNOSIS_SANDBOX_DB_PATH = Join-Path $demoDir.FullName 'demo.sqlite3'
& $python -m uvicorn fast_server:app --host 127.0.0.1 --port 5010
```

看到 `http://127.0.0.1:5010/api/ready` 返回 HTTP 200 后，打开工作台。回环演示账号为 `zhangsan`，口令为 `user123`。这个实例初始化示例账号和日报。商品与审批演示由下节的验收脚本另外准备。这条命令只启动 Web。自动巡检还需要[启动消费者并配置共同激活标识](docs/deployment/README.md#封闭运行与启动额度)。[本地工作台](http://127.0.0.1:5010) · [部署手册](docs/deployment/README.md)

## 离线评测与浏览器演示

在仓库根目录，用 Node.js 22+（含 npm 10+）安装 Playwright 并复跑本地隔离验收。固定回放使用合成数据，可在无模型密钥和无 BGE 权重的环境运行。

```powershell
npm ci
$env:PLAYWRIGHT_BROWSERS_PATH = '0'
npm run browser:install
& .\.venv\Scripts\python.exe -B -X utf8 -m scripts.run_acceptance --mode core
& .\.venv\Scripts\python.exe -B -X utf8 -m scripts.verify_workbench --output-dir "logs/workbench-$(Get-Date -Format yyyyMMdd-HHmmss)"
```

浏览器演示生成销量、待审批、已执行和刷新读回记录。验收过程使用临时数据库和独立的运行目录。可按[验证指南](docs/testing/README.md)检查复跑输入、查找失败日志或增加公开历史数据验证。

## 验证范围

**2026-12-18 本机回归**　Core 290/290，Full 293/293，均无跳过。Full 在 Core 基础上增加 3 项公开历史数据浏览器检查。两组使用隔离数据库，真实模型请求为 0。详见[验证指南](docs/testing/README.md)。

以往的真实 GLM 与浏览器演示覆盖了广告复核中的动态派单，以及三商品巡检、人工审批和回执读回的正例。权限变更、事务回滚和后台续跑另有固定模型与隔离 SQLite 的回归。商品资料评测单独统计检索、引用和原文回查。[展示与工程证据](docs/showcase/README.md) · [商品资料评测](docs/testing/product-evidence.md)

当前主要验证环境是本机 SQLite 与 WSL2 封闭容器。在公开演示中，销量来自 Olist 历史数据或合成订单，广告指标来自 Criteo 数据或报表夹具，商品改动写入本地测试库。真实店铺联调、跨主机故障恢复和生产发布仍待验证。[远程演示部署草案](docs/deployment/remote-demo.md)

## 计划历史与可计算诊断

在需要复跑广告历史指标案例时，将 [Criteo 固定版本公开历史](https://huggingface.co/datasets/criteo/criteo-attribution-dataset/tree/904188a63cbad78bee43cd26ff5ee4ac77903986) 中的 `criteo_attribution_dataset.tsv.gz` 放在 `data/public/criteo/`，从仓库根目录执行以下命令。导入会生成只读指标产物，核验命令从原始数据独立复算。

```powershell
& .\.venv\Scripts\python.exe -m scripts.import_criteo_metrics data/public/criteo/criteo_attribution_dataset.tsv.gz
& .\.venv\Scripts\python.exe -m scripts.verify_criteo_metrics data/public/criteo/criteo_attribution_dataset.tsv.gz data/plan_metrics/criteo.sqlite3
& .\.venv\Scripts\python.exe -B -X utf8 -m scripts.run_acceptance --mode full
```

账户绑定见 [部署文档](docs/deployment/README.md#计划历史数据部署)。
