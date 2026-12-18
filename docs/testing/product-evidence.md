# 商品资料检索与原文回查

商品资料导入后按说明书章节、FAQ 条目和规格表行切分。检索在当前账号可读的店铺、站点、SKU 和活动版本内进行，CPU BGE 可结合属性别名及子问题补查。进入答复的引用还须支持对应事实、对象和适用条件。可答部分先展示，缺项单独标明。GPU 重排默认关闭。

历史 CPU BGE 回放记录中，两套指定夹具分别为 54/54 与 48/48，最终轮 88 条引用通过独立 HTTP 回查。54 题夹具由 44 道可答题、8 道无答案题和 2 道拒绝题组成。该结果对应指定合成资料、问题和原文模板，覆盖召回、选引和权限回查。新资料的泛化和真实模型自由生成需要分别测量。

## 规格复用与复核截断

- `PRODUCT_SPEC_FACT_REUSE_ENABLED` 默认开启。已核验的规格事实可以参与后续问答。复验时要把同一部件的改写、同名不同部件、相反条件和失效版本分开，分别记录答案与原文链接。[规格核验](../../backend/rag/product_spec_fact_reuse.py)
- `PRODUCT_REVIEW_LENGTH_RECOVERY_ENABLED` 默认关闭。开启后，符合长度截断条件且仍有时间预算时，复核可重新请求完整结果。截断的半份回执不能直接作为最终依据。复验时同时记录正确引用、错引、漏引、额外调用和耗时。[复核与重试](../../backend/rag/product_candidate_admission.py)

上面的历史成绩不能用于推算这两个开关的增益。新对照需固定候选、模型和问题，再分别切换设置。

## 复跑资料

- [资料清单](../../tests/fixtures/product_evidence/manifest.json)、[合成原文](../../tests/fixtures/product_evidence/sources/)、[冻结 54 题](../../tests/fixtures/product_evidence/frozen.jsonl)和[独立开发题](../../tests/fixtures/product_evidence/development.jsonl)。
- [48 道合成题](../../tests/fixtures/product_evidence/generalization-t1/questions.json)和[评分规则](../../tests/fixtures/product_evidence/generalization-t1/rubric.md)。
- [检索四组对照之一](../../tests/fixtures/product_evidence/results/C.json)、[扩展后候选基线](../../tests/fixtures/product_evidence/query-expansion/both.json)和[重排候选](../../tests/fixtures/product_evidence/rerank/frozen-candidates.json)。专项脚本可读取这些冻结输入，运行结果写入各自的本地输出目录。

测试目录中的说明书与 FAQ 是合成商品原文，评分规则、候选和偏移供脚本复跑。更新题集应创建新版本，原清单和原文的字节哈希用于复验。

### 复跑边界

- [重排顺序](../../tests/fixtures/product_evidence/rerank/gpu/questions.json)仅保留 Q13、Q14、Q29 的候选 ID 顺序。固定回放可验证排序、漏项及原文回查，无法据此测算在线 GPU 速度。
- [R3 历史冻结集](../../tests/fixtures/product_evidence/generalization-t1/r3/)还固定了当时的检索源码摘要。当前公开版本的 `product_chat_search.py` 与 `product_evidence.py` 已变化，原开发集与迁移集检查会报告 `freeze mismatch`。复现历史分数需配套源码。
- 更换查询策略后先在新目录记录结果。历史对照输入用于复算，不要用这轮输出覆盖。

## 导入、启动与核对

先按 [部署文档](../deployment/README.md#bge-与商品资料)安装并缓存 BGE。以下命令在仓库根目录用 PowerShell 操作独立测试库。

```powershell
$python = '.\.venv\Scripts\python.exe'
$env:AD_OFFLINE_ACCEPTANCE = '1'
$env:APP_STARTUP_MODE = 'business'
$env:DIAGNOSIS_MYSQL_ENABLED = '0'
$env:PYTHON_DOTENV_DISABLED = '1'
$env:LLM_PROVIDER = 'mock'
$env:JWT_SECRET = & $python -c "import secrets; print(secrets.token_urlsafe(32))"
$demoDir = New-Item -ItemType Directory -Path ("logs/product-demo-" + [guid]::NewGuid().ToString("N"))
$demoDb = Join-Path $demoDir.FullName 'demo.sqlite3'

& $python -m scripts.product_evidence import --db $demoDb --manifest tests/fixtures/product_evidence/manifest.json --seed-demo
& $python -m scripts.product_evidence activate --db $demoDb --shop-id evidence-main --marketplace-id US --sku METRO-500 --version v1
$env:DIAGNOSIS_SANDBOX_DB_PATH = $demoDb
& $python -m uvicorn fast_server:app --host 127.0.0.1 --port 5010
```

本机使用合成账号 `product-evidence-owner` 登录，测试口令为 `local-product-evidence-fixture`。在会话中发送 `商品资料：evidence-main US METRO-500 接触饮料的内胆是什么材质？`，打开引用核对分块及原文。

保留旧引用，使用同一 SQLite 文件执行上面的激活命令，将 `--version` 改为 `v2`。旧分块 GET 应返回 404，新提问使用当前活动版本。会话历史仍可查看该问题，失效引用显示提示。[原文与历史契约](../api/README.md#商品资料检索与原文)

独立四组检索对照可运行 `python -m scripts.product_evidence evaluate --output logs/product-evidence-eval`。再执行 `python -m scripts.verify_product_evidence --run logs/product-evidence-eval --output logs/product-evidence-http` 核对授权、原文和版本。用新的输出路径可以保留上次结果。
