# Service mixin 协作 API

`DouyinWikiService` 由 `service.py` 与六个 mixin 共同组成。方法按调用边界命名：

- 被其他 Service 文件调用的方法使用无前导下划线的协作名。
- 仅定义文件内使用的辅助方法保留 `_`；构造函数等 Python 特殊方法不受此约定影响。
- `*_locked` 表示原有锁前提，重命名不改变获取锁的责任。
- 协作方法并不自动成为 Web、CLI 或 MCP 接口；外部接口仍由各适配层显式定义。

`process_*` 调度入口、资料发布和证据处理等跨 mixin 操作使用协作方法。调用
`persist_entry_documents_and_bundle_locked` 前须持有 `entry_operations_locked()`；
不持锁的调用方使用 `persist_entry_documents_and_bundle`。Worker 发布资料还会在
SQLite 写事务中校验租约，避免已失去任务所有权的执行者覆盖新结果。

资料发布先在事务内写入完整 SQLite 投影，再调用文档写入回调，读取并构造返回值后提交 SQLite。
`VaultWriter.entry_publication()` 为每次普通资料写入分配独立编号，在
`.douyin-wiki/file-publication/` 记录文档、索引、关联页和日志的原内容及待写版本。
调用方将编号作为 `publication_id` 传给数据库方法，与此次修改在同一事务更新
`index_metadata.entry_publication_id`。同一 Vault 的操作锁串行处理恢复和发布，保留最近一次
提交编号即可。重启或其他进程取得操作锁后，编号相同就保留新文件，其他情况恢复旧文件。
已提交的灵感重试由 `add_inspiration_locked` 按完整内容去重。
`write_entry_documents(..., commit_message=None)` 返回修改路径，
让调用方在 SQLite 提交成功后统一执行 Git 提交。创建中的系统提醒保留其数据库状态，
不随资料重写重新插入。

作品页的自动生成区用 HTML 注释标出，起始标记内保存正文校验值。旧资料首次更新时，用另一个
数据库连接读取上次提交的条目，匹配此前生成的正文。仅替换可唯一识别的正文，保留前后批注。
手工导入页若没有 `machine_data_path` 和 `analysis_version`，也不匹配上次生成的正文，
首次内容更新会将原文整体移到新生成区后的「原有正文」下。之后更新只替换生成区。
收藏只改相关属性和机器侧车的更新时间。若无法可靠合并，更新返回 `source_conflict`，
Web 返回 409，`source_path` 和 `pending_path` 均相对 Vault。待更新稿在恢复目录外，事务回滚不删除它。
发布中断期间若有人编辑，恢复时尝试将可识别的批注带到正确版本，不能合并时保留冲突副本。
维护任务按作品分别提交过期状态、关联和媒体变更。遇到 `SourceConflictError` 时，回滚这次写入并跳过该作品余下的维护步骤，继续处理其他作品。
返回的 `source_conflicts` 列出作品 ID、原文件和待更新稿的相对路径。维护报告也列出两份文件，方便核对。
维护任务更新过期状态、关联、封面及媒体状态时也记录提交编号。过期媒体先移入恢复目录，
提交后再移入系统废纸篓，提交前中断则移回原处。

媒体恢复每次领取都使用独立的下载目录。Worker 和下载工具都持有目录锁，后台只清理能取得该锁的
残留。媒体恢复和专题笔记在修改文件前，将原文件及待写版本记录在
`.douyin-wiki/file-publication/`。下次取得条目操作锁时，抖库根据 SQLite 中的结果判断本次写入
是否已提交。回滚发现文件在发布后又被修改时，将修改后的版本保存在
`.douyin-wiki/file-publication-conflicts/`，随后恢复原文件。

MCP 和 Web 保存笔记都接受可选的 `request_id`。同一专题用相同标识、标题、正文、笔记类型和待查问题重试时返回原笔记，
该标识对应的笔记 ID 会一起保存在知识库文件中，重建后也可继续重试。
保存新笔记时，程序只读取已存在的手写笔记，将读到的修改同步到数据库。
这些已有文件不参与替换或回滚，编辑器在保存期间写入的内容会保留在原处。

创建专题、调整来源或刷新来源版本时，`Database.topic_publication()` 使用同一个连接写入
专题记录和 `entry_publication_id`，并在提交前写完专题页、机器数据和专题总索引。
如果进程退出，下次取得条目操作锁时按提交编号恢复文件。旧版日报追加来源后若只更新了数据库，
用同一日报重复追加时会核对专题机器数据和总索引，补写缺失的变更。

后续拆分文件时，应同时核对定义、跨文件调用、测试及字符串形式的 mock 名称。

## 检索与索引切换

`KnowledgeIndexer.read_snapshot()` 在 SQLite 读事务中检查索引版本。索引兼容时，常规检索不占用资料写入锁。全文匹配、向量比较、命中片段和条目在同一连接中读取。专题先刷新来源版本，再在该读事务内读取启用的条目，空范围直接返回空结果。查询期间其他进程提交的改动从下一次查询开始可见。

版本不兼容时，先释放旧快照，再取得 `entry_operations_locked()`，复查并按需重建。重建开始时写入 `rebuilding`，最后写入实际模型签名。退出操作锁前先读取签名以确定新的快照。中断后下一次读取会重新检查，避免同一次检索使用两个版本的向量。

维护仍持有资料操作锁。在更新过期状态后创建一次 `relation_index()`。仅关联变化时将 `relations` 和 `publication_id` 传给 `Database.upsert_entry()`，与文档发布一起提交。省略 `relations` 保留原关联，空列表清除现有关联。

## 合集批次与知识关系

`DouyinWikiService.collections` 是独立的 `CollectionService`。MCP 使用完整 Service 门面，Web 保留已有批次与知识关系管理，业务 CLI 已停用。Service 方法包括：`capture_douyin_collection`、`get_collection_inventory`、`set_collection_work_selection`、`confirm_collection_import`、`retry_collection_import`、`get_collection`、`list_collections`、`list_collection_imports`。清点适配器在构造参数 `collection_adapter` 注入；后台任务仍由 `process_claimed_job` 路由，不创建额外常驻服务。

`entry_documents_intact(entry)` 是跨 Service 文件及 Controller 共用的资料完整性检查；旧私有入口保留兼容。确认在 `BEGIN IMMEDIATE` 中核对所有所选作品、已有条目和活动 capture 的 `processing_key()`，再一起写入运行项关联及父任务状态。复用子任务不改写其 Gateway、批次来源或通知上下文。

发布清点检查点及最终知识投影时，校验当前租约、清点世代、mix_id 和稳定账号；新一轮不能被迟到结果覆盖。合集文档发布持有 `entry_operations_locked()` 和 Vault 锁，在 SQLite 写事务与 `reversible_writes()` 中一起更新索引、侧车及关系。事务成功后才提交 Vault Git；文件写入失败恢复原文件和数据库。

`Database.capture_parent_ids()` 和 `batch_child_ids()` 以运行表关系为准。完成、失败、取消或恢复子任务后刷新全部关联父任务及合集知识索引；取消保护计算仍活动的父任务及独立等待任务。`CollectionService.refresh()` 继续使用父任务和子任务的更新时间比较，不能用迟到汇总恢复已取消或删除的父任务。

`DouyinWikiService.capture_sharing` 在作品锁内、媒体处理前检查解析后的作品 ID。`join_if_active()` 持有条目操作锁和 SQLite 写事务，校验原 Worker 租约，保留等待任务的请求、Gateway 和 ID，并把收藏、合集及博主关联原子地改指执行任务。已经有媒体检查点的执行任务继续使用自身材料；完整条目仍优先复用。活动查重排除等待记录，避免批次再次关联到等待记录。

等待关系保存在任务 artifacts 的 `shared_capture_job_id`，新库查询结果也保留该字段。当前 schema 16 原生创建，旧版状态库不迁移。执行任务发布条目前，在其有效租约内合并仍有效等待者的灵感；释放租约后的结果同步不再执行媒体或分析。Worker 刷新、Service 查询和完成刷新均恢复持久等待关系，用 `Database.update_job()` 发布等待者终态及其原 Gateway 事件，取消或删除的等待者不复活。

Gateway 协议1和2的任务查询均保留结果中的 `shared_capture_job_id` 与 `shared_job_status`；简短回执不能过滤掉执行任务 ID，否则等待者所在 Agent 无法继续查询实际任务。

合集确认事务先记录 `monitoring`，随后刷新通过 `Database.update_job()` 发布真实终态。即使没有子任务，也会生成包含最终汇总的完成事件并替代待选择事件；确认后进程中断可由下一次刷新接续。未确认的部分清单可通过公开重试接口进入新清点世代，已确认或完整清单遵守原有重试边界。

`VaultWriter.write_collection(profile, works, entries)` 使用真实 entry 路径生成链接，`load_collections()` 验证侧车后用于知识重建。持久 `collections/collection_works` 与运行 `collection_runs/collection_run_items` 分开；重建不会恢复全部操作历史。实现及调用示例见[合集导入](collections-import.md)。

## Gateway 与停用边界

所有作品校正、分析与重新分析由 Gateway 完成。`get_analysis_context` 和提交方法保留原公开参数、协议 1 / 2、阶段和材料版本校验；Worker 继续等待提交并在租约内发布。`CaptureOptions.processing_key()` 比较 `retention`，并在临时媒体长期保留关键帧时增加该标记；`keep / discard` 下帧标记不改变行为，旧授权字段仍序列化但不影响共享，不改变整个模型的相等语义。新建请求由 `resolve_capture_options()` 解析可选的 `keep_keyframes` 并保存配置快照，批次子任务继承已保存的选项，不能在处理时用当前配置重新解释。

`generate_topic_artifact(topic_id, kind, *, provider=None)` 的异步 Service 签名保留，但在读专题或调用模型之前抛 `FeatureDisabledError`。专题笔记通过 `save_topic_note` 逐字保存，查询返回 `topic / artifacts` 字段仍保留，笔记 `kind="note"`。聊天执行器、数据库表和模型连接已删除。

`save_topic_note` 与 `POST /api/topics/{topic_id}/notes` 接受 `note_type` 和 `open_questions`。普通备忘传 `memo`，不推进比较起点。正式复盘传 `review`，需要至少一篇启用来源，省略问题列表时沿用最近一次复盘的待查问题，传 `[]` 清空。未传类型的旧调用沿用原有的正式复盘行为。新调用应明确传入类型。

修改待查问题时，`expected_review_id` 传编辑前最近一次正式复盘的编号，尚无复盘时传 `""`。省略时保留旧调用行为。Service 在操作锁内依次判断请求是否已保存、来源版本是否变化、最新复盘是否匹配。复盘编号不符时抛出 `ReviewConflictError`，Web 返回 409，附 `latest_review.id` 和 `latest_review.open_questions`，不写入笔记。

`get_topic(topic_id, baseline_id=...)` 与 `GET /api/topics/{topic_id}?baseline_id=...` 只在当前专题的正式复盘中选择。省略时按保存时间选择最近一次。指定备忘、其他专题的笔记或不存在的编号时，Service 抛出 `ValueError`，Web 返回 400。选择只影响本次读取，不会写入专题版本。保存备忘或复盘都不改变 `topic.source_revision`。

`create_topic`、`set_topic_sources` 的可选 `report_date` 在条目操作锁内核对当期已入库作品。指定日期后，后者读取最新专题，只追加未加入的选项，保留原有顺序和启用状态。省略日期保持完整替换。`get_topic` 在原字段之外返回 [`changes`](gateway-agents.md#追踪专题变化)。`save_topic_note` 可传 `expected_revision`，先核对 `request_id` 是否已保存，再校验当前启用来源版本，避免把旧草稿标记成基于新资料的笔记。

`create_topic` 与 `POST /api/topics` 可传唯一的 `request_id`（1 至 200 个字符）。同一编号和创建参数再次提交时返回当前专题，保留后续修改。同一编号换用其他参数会被拒绝。若专题在废纸篓中，先恢复再重试。省略编号时每次新建。

## 专题废纸篓

`TopicTrashMixin` 通过 `trash_topic` 保存专题、来源选择及笔记快照，将专题目录移入 `.douyin-wiki/trash/topics/<trash_id>/`，再删除数据库中的专题投影；来源文章及其媒体不参与删除。`restore_trashed_entry`、`permanently_delete_trashed_entry` 和原有批量方法按废纸篓编号兼容分派专题操作；混合恢复先恢复文章，再恢复专题，保留来源关联。原文章废纸篓目录及格式不变，不增加数据库 schema 或 MCP 工具。

操作持有 `entry_operations_locked()`；文档索引发布单独取得 `locked()`，避免重复取得不可重入的文件锁。删除与恢复阶段写入持久日志，`recover_entry_trash_operations_locked()` 同时接续专题操作。恢复时过滤已经不存在的来源并返回提示，笔记原文保留。
