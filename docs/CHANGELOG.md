# 变更日志

## 2026-12-18 · 后台巡检、证据与执行回执

- 计划有历史指标时保留关联，支持归档与取消归档。订单同步可携带请求键，销量区分已知、缺失和冲突未决。
- 后台巡检增加消费者健康校验、任务接管和复查轮次。业务判定单独返回，缺报、待复核和待审批可分别处理。
- 商品问答加强部件、适用条件与分项引用校验。文档列出规格复用与复核输出截断处理的开关。
- 升级后台部署时，请按[封闭运行说明](deployment/README.md#封闭运行与启动额度)为 Web 和消费者设置同一激活标识。先停写并[备份业务卷](deployment/README.md#备份与恢复)。

## 2026-12-12 · 文档导航与复跑资料

- [文档导航](README.md)按架构、接口、部署、验证和工作台演示组织。原有 API 路由保持不变。
- 测试资料和公开数据来源清单迁入 [tests/fixtures](../tests/fixtures/)。[验证指南](testing/README.md)列出了新路径和检查命令。
- 清理未被页面使用的截图和独立运行明细。固定重排测试只保留所需的三组候选顺序。

## 2026-11-26 · StorePilot 运营工作流

- 订单同步发布可追溯的销量快照，工作群订阅在订单更新或报表补齐后自动受理巡检。
- 人工批准时重查订单、报表与当前商品资料。证据过期时暂停执行，执行成功后可读回同一回执。
- 工作台加入广告搜索词诊断和可复核的标题草案。会话撤权后按当前权限读取历史、回执与复盘。
- 同机共享 SQLite 卷上的 Web 实例使用共同的账号启动额度。限速拒绝发生在业务启动之前，工作群在途额度独立管理。[部署说明](deployment/README.md#封闭运行与启动额度)

## 2026-11-16 · StorePilot 项目发布

- 发布跨境电商工作台、销量对比、只读巡检、商品资料 RAG 和本地 Listing 审批回执。
- 发布按需委派、会话隔离、SSE 进度、停止和证据回查。
- 以 `fast_server.py` 统一启动入口，锁定依赖并提供隔离验收。仓库分发精选截图、合成样本和公开数据来源清单。


以下为 StorePilot 工作台发布前的广告助手历史记录。

## [22.0.0] - 2026-07-11

### 新增
- **重要性裁剪滑动窗口**：backend/memory/importance.py
  - 纯规则评分（1-10分），不调 LLM
  - 含数字/指标/操作的对话高分，"好的谢谢"低分
  - build_important_window 替代原 build_sliding_window
- **对话记忆向量库 v2**：backend/memory/conversation_memory.py
  - 实体+状态提取：入库时自动抽取出计划名/指标/决策存入 metadata
  - ChromaDB 独立 collection，与知识库分离
  - LLM 按需调用 search_conversation_memory 工具检索历史
  - 遗忘机制：30 天 TTL，每次检索前自动清理过期数据
- **元认知引导**：search_conversation_memory 工具描述含自查提示
- **因果推理层**：backend/rag/causal_reasoning.py
  - 检测因果问题（为什么/原因/导致）
  - 多路展开（原因分析+数据支撑+优化建议）
  - 按因果重要性排序输出
- **中文 Embedding 函数**：backend/rag/chinese_embedding.py
  - 基于 jieba 分词 + 哈希 TF-IDF
  - ChromaDB EmbeddingFunction 协议兼容
  - 无需联网下载模型

### 重构
- **代码结构拆分**：multi_agent.py（36KB/8类 → 15行兼容入口）
  - sub_agent.py / agent_factory.py / competition.py / orchestrator.py
  - pipeline.py / agent_pool.py / tool_registry.py
- **配置统一**：backend/config/config.py 改为 pydantic-settings
  - 所有 os.getenv() 汇总到一处
  - 类型自动校验（PORT= int, DEBUG= bool）

### 修复
- BOM 清理：48 个 .py 文件移除 U+FEFF
- 循环导入：orchestrator ↔ agent_pool 依赖链解开
- database.py 建表不全：补齐 8 张缺失业务表（ad_plans/alerts/…）
- SubAgent 缺少 ToolRegistry import
- AgentPool 缺少 PipelineCoordinator import

## [21.0.0] - 2026-07-10

### 重构
- 根目录清理：20 个散文件 → 2 个入口 + scripts/ + tests/

## [20.0.0] - 2026-07-10

### 新增
- 混合搜索（向量+BM25）：rag_knowledge.py 重写
- 网络知识爬虫：web_knowledge.py
- 上下文管理 v2：context_window.py

[后续版本同现有 CHANGELOG...]
## v23.0.0 (2026-07-11) — BGE Embedding 升级

### 变更
- **重写 chinese_embedding.py**：从 jieba+hash TF-IDF（伪256维）替换为 **BAAI/bge-small-zh-v1.5**（真实512维中文语义模型）
  - sentence-transformers 离线加载，首次运行需联网下载模型
  - query 自动加 BGE 检索前缀，提升检索准确率
  - 全局单例模式，避免重复加载
- **升级 rag_knowledge.py → v7**：
  - ChromaDB 使用 BGEEmbedding 作为正式 embedding 函数
  - 新增 
ecall() 方法（向量+BM25+RRF 多路召回），供 causal_reasoning 使用
  - 新增 _rrf_fusion() RRF 融合算法
  - BM25 使用 sklearn TfidfVectorizer，支持中文分词 + bigram
- **修复兼容性**：
  - conversation_memory.py → 改用 BGEEmbedding()
  - data_cleaner.py → 适配新的 search() 返回格式

### 破坏性变更
- ChromaDB 集合维度 256→512，已有数据已清空重建
- ChineseEmbedding(dim=256) 不再可用，改用 BGEEmbedding()

### 效果
- 语义检索质量大幅提升：bge-small-zh-v1.5 在中文语义相似度任务上 SOTA
- BM25 关键词检索补充向量检索的盲区
- RRF 融合两路结果，召回更全面


## v23.1.0 (2026-07-11) — Bug 修复

### 修复
- **memory_manager.py**：build_important_window 未导入导致 NameError，添加 from backend.memory.importance import build_important_window
- **agent.py**：optimize_context() 改为返回 (msgs, summary) 元组，chat() 和 chat_stream() 仍当列表拼接引发 TypeError。改为解包 optimized_msgs, _ = optimize_context(messages)
- **orchestrator.py**：TOOL_DEFINITION 被错误放入 query_data 的 required 数组，导致 DeepSeek API 400 Invalid schema。移出 required 并作为独立工具加入 sub_agent_tools
