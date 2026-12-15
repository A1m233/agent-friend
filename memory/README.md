# memory · 长期记忆

本包负责把对话素材抽取成可追溯的记忆，管理事实的变更与检索，向调用方返回可用于对话的 `MemoryContext`。素材由 [Agent 引擎](../agent/src/agent/memory_feed.py)选取，模型调用通过 [llm_providers](../llm_providers/README.md) 完成。

## 装配与生命周期

从 [build_memory](src/memory/factory.py) 开始。调用方传入数据库路径和抽取用的 `LanguageModel`，取得 [Memory](src/memory/facade.py)。桌面环境由 [Bridge](../agent_bridge/src/agent_bridge/assembly.py) 装配，默认数据库位置由 [memory_db_path](../agent/src/agent/paths.py) 解析。

- `observe(fragment)` 提交素材。用返回的观察 ID 调用 `observation_status()` 区分等待、阻塞和已提交。抽取结果可以为空，查新增事实还要核对具体记录。
- `retrieve(query, persona_id=...)` 返回召回上下文。排查空结果时，先核对检索来源、人格和当前会话范围，再检查排序与预算。
- `flush()` 等待已触发的抽取，延后处理的素材仍可留在库中。使用完毕由持有者调用 `close()` 关闭后台处理器、索引与数据库。

## 从现象定位

| 要查的问题 | 实现入口 | 行为用例 |
| --- | --- | --- |
| 已收到素材，重启后是否继续抽取？ | [后台处理器](src/memory/extraction/worker.py)、[抽取器](src/memory/extraction/extractor.py) | [延后抽取与恢复](tests/test_deferred_extraction.py) |
| 用户更正或编辑原话后，旧结果还有效吗？ | [核对与提交](src/memory/extraction/reconciler.py)、[来源变更](src/memory/source_operations.py)、[存储](src/memory/store/) | [提交与来源一致性](tests/test_commit_contract.py) |
| 为什么手动搜得到，对话却没带上？ | [检索服务](src/memory/search/service.py)、[结构化记忆来源](src/memory/search/structured_source.py) | [召回范围、原文回退与排序](tests/test_search_service.py) |
| 本机是否用了向量检索？ | 工厂发现本地模型资源后可装配 [ONNX 编码与 SQLite 向量索引](src/memory/search/vector.py)。缺少模型资源时仍可按关键词检索 | [索引回填、失败与恢复](tests/test_vector.py) |
| 用户主动维护的普通事实如何生效？ | [维护入口](src/memory/maintenance/service.py)、[批次提交](src/memory/store/maintenance.py) | [记忆维护](tests/test_maintenance.py) |

从仓库根目录运行 `./scripts/test/run.sh memory/tests/test_search_service.py`，Windows 使用 `.\scripts\test\run.ps1 memory/tests/test_search_service.py`。

完整仓库中的[长期记忆专题](../docs/architecture/topics/memory.md)说明 Core、普通事实、情节和会话原文的不同来源，以及编辑、归档与永久删除的影响。追查材料如何进入一次请求时，接着看[模型可见输入](../docs/architecture/topics/prompts.md)。
