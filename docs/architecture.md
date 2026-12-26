# 项目结构与处理流程

## 按日收藏与版本隔离

[数据库初始化](../src/douyin_wiki/database.py)只把空库初始化为版本 17，已有状态库须通过版本 17 的结构校验。普通启动不会迁移旧库。禁止版本 16 与 17 同时操作同一知识库。

[state_guard.py](../src/douyin_wiki/state_guard.py) 校验实体表、触发器、库标识和运行代次。任务、事件、收藏批次和明细的实体表分别为 `jobs_v17`、`job_events_v17`、`favorites_runs_v17` 和 `favorites_items_v17`。

从 16 升到 17 必须先停止旧写入者，确认没有进程占用知识库并取得独占锁。离线维护接口 [state_upgrade.py](../src/douyin_wiki/state_upgrade.py) 的 `stage` 将知识库文件和 SQLite 一致性备份保存在同一恢复点，再转换结构。只有尚未开放 17 写入且恢复点通过核验时，才能用 `rollback_unopened` 恢复。开放过写入后禁止退回 16，故障时进入只读维护，由兼容版本恢复。双版本隔离验证运行 `uv run --no-sync python scripts/verify_favorites_state_versions.py`，使用本机缓存和临时知识库。

`favorites_verification.py` 核对本机两个午夜的只读报告。`favorites_access.py` 在配置明确允许且报告合格后，按需通过 `adapters/favorites_time_browser.py` 打开临时会话副本，核对原账号。查询、停用和空闲轮询不打开浏览器。默认配置禁止按日读取，实际收藏日和可见性仍待[只读核验](design/2026-12-21-favorites-daily-sync-verification.md)。

`favorites_time.py` 配对请求游标和作品，核验跨日样本并保存两遍进度。`favorites_daily.py` 处理调度和补录。`favorites_daily_store.py` 在同一事务内核对租约、证据、时段、进度版本并写入关联、采集任务及回执。日期历史保存在状态库，单独恢复笔记无法还原。锁的顺序为专用浏览器、资料操作、状态库写事务。重试日期清点时先释放资料操作锁，再核对账号和任务版本。验收条件见[按日收藏设计](design/2026-12-21-favorites-daily-sync.md)。

## 入口与分析模式

Agent 通过 MCP 发起采集，由 `DouyinWikiService` 写入持久任务。Web 管理已有批次、任务与知识，支持从博主日报勾选已入库作品，加入新建或已有专题。CLI 保留安装、授权、运行和维护。业务 CLI 及 Web 新建采集已停用。

校正与分析只使用 `analysis_mode="gateway"`。本地 Worker 不持有会话、不调用对话模型；新视频转写后等待校正提交，再等待分析提交，静态图文 OCR 后直接等待分析。重新分析使用已保存材料。没有 provider/local 后端、Web 聊天或专题自动生成。

Gateway 的可选 `gateway_protocol` 默认 `1`，新调用优先显式使用 `2`。协议 2 使用分阶段上下文、OCR 投影、增量校正、证据引用和简短状态，独立于 `analysis_version=2`。`gateway_sources.py` 处理材料及原始范围，`gateway_protocol.py` 构造 schema、材料版本和回执；`service_analysis.py` 检查阶段、版本及并发状态，展开引用后校验原始材料。原稿、OCR、校正稿和标准分析持久存储不变，编号不进入 Vault。调用顺序见[Gateway 指南](gateway-agents.md#紧凑协议gateway_protocol2)。

```mermaid
flowchart TD
    entry[MCP 请求] --> service[Service 创建持久任务]
    service --> queue[SQLite 队列]
    queue --> worker[Worker 领取任务并续租]
    worker --> kind{任务类型}
    kind -->|手动批量导入| inventory[清点，等待选择与确认]
    inventory --> children[创建或复用采集子任务]
    kind -->|博主日报 / 按日收藏| scheduled[按各自的时段和条件筛选作品]
    scheduled --> children
    children --> queue
    kind -->|单条视频 / 图文| media[下载与本地文字提取]
    media --> agent[保存材料，等待 Gateway 校正与分析]
    agent --> publish[Worker 写入 Vault 与检索投影]
    publish --> done[完成状态与持久事件]
    done --> reply[Agent 回复原会话]
```

视频优先通过专用 Playwright Profile 获取媒体地址，再由下载工具保存；失败时回退到页面下载。音轨只由 Qwen3-ASR 转录，使用 Silero 判断静音、ForcedAligner 计算时间，流式识别窗口最多 600 秒，主对齐窗口最多 180 秒，展示段默认最多 30 秒。源样本与字符归属完整；异常预测的有界重新对齐仍保持原文和严格时间检查，不能返回部分成功结果。视频抽帧与静态图文由 OCR 后端识字；`auto` 优先 RapidOCR，初始化不可用时使用 Vision。已知旧 ASR 配置字段在内存中转换为当前识别设置，不迁移旧业务数据；新库保存的材料支持正常恢复。详情见根目录 README。

单条作品先由 `adapters/share.py` 提取编号与明确的路由类型。仅含查询参数编号的链接保持类型未知，`service_capture.py` 在作品锁内读取已有媒体元数据，或通过图文适配器的专用浏览器确认该编号的结构化作品数据；推荐作品和仅含封面的数据不作为类型证据。确认后保存 `resolved.source_kind_confirmed`，再选择视频或图文流程。旧检查点没有确认标记时同样核对，重试沿用原任务；失败识别不调用视频下载器。直接详情链接和已确认的短链路由继续使用原路径。

封面、博主预览图、头像和图文图片由代码单独下载。这些请求只允许 `douyinpic.com`、`byteimg.com`、`pstatp.com` 及其子域名，只使用 HTTP/HTTPS 默认端口，不自动跟随重定向，每次跳转前重新检查地址；最终响应必须声明 `image/*` 类型且内容非空。视频、音频、分享链接和浏览器打开页面时的请求不使用这组主机限制。元数据补全和页面回退命令显式关闭 yt-dlp 的缩略图写入、嵌入和转换。

不超过 180 秒的音轨无需锚点切分。长音轨的主对齐切点优先选择句间停顿中点；少量识别文字配长静音时，识别仍读取完整音轨，只按完整 VAD 扫描裁去对齐输入两端的长静音，并恢复文件绝对时间。局部修复最多尝试四次，按模型尝试计数，一次预测可修复多组异常词；30 秒锚点过短时扩展至 60 秒，重复词异常可用保留词时间定位原文短上下文。所有实际替换词继续经过原有时间和原文检查，其他局部异常词不覆盖已有有效预测。当前识别记录标记为 `qwen3-anchored-alignment-v2`。

停顿中点不符合时间限制时，在停顿与合法时间范围的交集内选点；名义切点前后 15 秒、两侧窗口不超过 180 秒及数词保护继续执行。一次局部预测中的主词组必须通过检查；附加组缺少邻词或无法衔接时保留原状态，留给后续预测，不丢弃主组的有效修复。严格模式只有全部异常词修复且整段校验通过，才返回完整对齐结果。

`alignment_failure_policy="retain_window"` 可在当前窗口完整识别后，对 `gross_repair`、`anchor_token_missing`、`anchor_distance`、`disordered`、`overflow` 保留整个真实识别窗口，继续读取和识别后续窗口；整条音轨处理成功后才返回逐字稿。`timestamp_precision="window"` 连同窗口范围和原因经过原稿、校正稿、Gateway、证据、检索、资料侧车及阅读器；服务端从原材料推导，Agent 不能把它改成精确时间。任务完成时带提示，资料正文也保留可读提示。缺该配置的已有安装继续使用 `fail`；首次 `init` 的新配置启用有限降级。音频损坏、识别不完整、覆盖异常、非有限或负时间、完全无法匹配或存在歧义的锚点等不降级。原有 80ms 越界和 2000ms 修正检查不放宽。

识别与对齐的完整窗口按音频内容和相关模型/配置分别保存到工作目录，原子写入并校验摘要后复用；不发布部分逐字稿。对齐失败另存 `alignment_failure-*.json`，记录真实识别窗口、对齐输入范围、错误原因与可用的词位置、预测时间或锚点距离；严格失败和有限降级均保留，诊断写入失败不替代原处理结果。帧提取和 OCR 在转写前独立保存，使用媒体内容及提取配置校验重试材料。资料保存、事务和 Worker 租约约束不变。

新视频由当前 Gateway Agent 直接校正后继续入库，普通 ASR/OCR 疑点只记录，不新增人工复核步骤。用户选定的视频直接处理，不因时长暂停；转写不设置整条音轨的总时长上限，仍按最多 600 秒的窗口逐块处理。公开的复核 / 确认状态及 `resolve_review` / `approve_job` 工具继续兼容，已存在的兼容任务按[实际状态和授权](troubleshooting.md#任务停留状态)处理。授权失效和 Gateway 提交错误仍按对应任务状态处理。

## 文件职责

以下模块路径相对于 `src/douyin_wiki/`，另标路径的构建脚本除外。

| 文件或目录 | 职责 |
| --- | --- |
| `cli.py`、`mcp_server.py`、`webapp/` | CLI、MCP 和本机 Web 入口 |
| `worker.py`、`runtime.py` | 队列调度、租约续期、失效任务恢复、代码更新检测 |
| `service.py`、`service_*.py` | 服务入口与七个职责模块，分别处理采集、分析、批量导入、资料、专题废纸篓、资料废纸篓和维护 |
| `database.py`、`vault.py` | SQLite 持久状态与索引；Markdown、侧车和 Vault Git |
| `source_document.py`、`file_publication.py` | 保留作品页批注，检测编辑冲突，根据同一事务中的提交记录恢复文件 |
| [仓库根目录的 hatch_build.py](../hatch_build.py)、`build_info.py`、`runtime.py` | 构建清单、进程加载时的构建编号和 Worker 源码变化检测 |
| `favorites.py`、`favorites_models.py`、`favorites_store.py` | 收藏清点、选择、幂等派发和批次汇总；数据契约及批次持久存储 |
| `collections.py`、`collection_models.py`、`collection_store.py` | 合集清点、逐条选择、原子确认、批次状态和持久合集关系 |
| `batch_capture.py` | 收藏、博主和合集共用的作品身份及活动任务查重 |
| `daily_reports.py`、`daily_report_store.py`、`daily_report_render.py`、`daily_report_file.py` | 管理博主日报的订阅、补抓、内容汇总和会话通知，保存与恢复 Vault 中的日报 |
| `topic_changes.py` | 为启用来源分别计算原文与分析的内容摘要，对照最近一次或指定的正式复盘 |
| `evidence.py` | 校验引文里的完整数字和字符，按时间、图片或正文定位原话，供分析、检索、时间标注和专题比较共用 |
| `capture_sharing.py` | 短链解析后的活动采集复用、持久等待者、批次关联重指及结果同步 |
| `tags.py` | 标签、别名与资料关联；沿用数据库事务和解析约定 |
| `analysis_rules.py` | Gateway 校正 / 分析的提示版本、内容标签规则和数量上限 |
| `adapters/favorites.py` | 收藏清点的 Profile 锁、账号保护、目录与指定夹分页、去重和检查点；全部模式的 DOM 作品读取 |
| `adapters/favorites_api.py`、`adapters/favorites_browser.py` | 原始收藏 JSON 与稳定 ID 解析；网页原生只读请求、响应关联、重试预算和监听生命周期 |
| `adapters/collection.py`、`adapters/collection_api.py`、`adapters/collection_browser.py` | 专用 Profile、稳定账号保护、合集原生 GET、原始 JSON 与串行分页检查点 |
| `adapters/` | 抖音解析与下载、Qwen3 / OCR 媒体处理、向量和系统提醒适配 |
| `webapp/version.py` | Web 版本常量；`app.WEB_VERSION` 继续导出，包入口延迟加载 `create_app` / `run_web` |
| `search.py` | 证据分块、FTS 与向量检索、资料关系 |
| `web_auth.py`、`auth_guidance.py` | Web 授权会话与 macOS 授权引导 |
| `operation.py`、`web_operation.py` | 任务展示、授权状态与维护操作 |
| `config.py`、`setup.py` | Gateway 配置、安装检查与 LaunchAgent；不再使用对话模型密钥 |
| `models.py`、`errors.py` | 数据契约与稳定错误类型 |
| `localization.py`、`time_utils.py` | 面向用户的状态文案；时间解析、时区和显示转换 |

## 状态与数据

`DouyinWikiService.initialize()` 与 `initialize_runtime()` 先由 `Database.initialize()` 检查状态库版本，再进入 Vault 初始化、文件迁移及 Git 操作。数据库仍在取得 SQLite 写锁后再次检查版本；不受支持的状态库在任何 Vault 文件和目录被修改前拒绝。

用户 Vault 与源码仓库分离。Vault 保存不可变原始记录、可更新资料页、机器侧车和媒体；`.douyin-wiki/state.sqlite3` 保存任务、事件、授权会话及检索投影，没有聊天表。重建知识索引不等于恢复全部操作历史。

专题笔记的历史来源和资料关系可以引用已合法删除的资料。重建根据已完成的废纸篓日志识别这些引用；彻底删除前将精简身份凭据保存到 `wiki/.data/deleted-entries/<entry_id>.json`，不保留正文或媒体。历史关系留在侧车，目标不存在时不写入 SQL 关系表；当前专题来源仍须存在，未有合法删除证据的缺失或损坏资料仍拒绝重建。重新采集同一资料时移除旧的永久删除凭据。该可选目录兼容现有 Vault，无 schema 变更。

专题版本按启用条目的 ID 排序，分别计算转写（优先校正稿）、OCR 与图文正文、定位信息和结构化分析的 SHA-256 校验值。收藏、标签、个人灵感、更新时间和来源顺序不参与比较。正式复盘将 `material_hash`、`analysis_hash`、行动建议的 `actions_hash` 和可核对引句的 `quote_hashes` 保存到已有 `source_revisions`，随笔记与侧车一起重建。旧笔记缺少原文或分析记录时返回 `legacy`。仅缺少行动建议记录时仍比较其他字段，从下一篇正式复盘开始追踪行动建议。

正式复盘还将引句连同前后文的校验值保存到 `quote_context_hashes`。比较时分别核对引句和语境，忽略空白和时间差异。两条短引句的前后文不同，就保留两边材料。同一来源的原文有改动，且引句仍在、前后文有变或旧复盘缺少语境记录时，列为待复核。分歧仍需有双方可查的记录，程序不会根据前后文差异推断分歧。

正式复盘与普通备忘共用 `kind="note"`。`topic_artifacts` 表用 `note_type` 区分两类笔记，用 `open_questions_json` 保存待查问题。笔记文件和专题机器数据记录 `note_type` 与 `open_questions`，重建时相互校验。缺少这些字段的旧笔记沿用原有比较行为，按正式复盘读取，待查问题为空。升级无需改写原笔记。笔记顺序按创建时刻比较，以兼容从 Markdown 恢复的北京时间和新建记录的 UTC 时间。

带 `request_id` 创建专题时，由编号生成专题 ID，初始参数的摘要存入专题机器数据和 `research_topics.creation_digest`。该字段允许为空，以兼容旧专题。重试只核对初始参数，返回当前专题，包括后来追加的资料和复盘。保存复盘时用 `expected_revision` 核对启用来源，用 `expected_review_id` 核对编辑问题时所依据的最新复盘。详见 [Service 协作 API](service-collaboration-api.md)。

`get_topic` 在条目操作锁内读取同一批启用来源和笔记。默认按最近的正式复盘比较，传入 `baseline_id` 可指定本专题的一次正式复盘。普通备忘不影响比较，也不改变待查问题。复盘承接的问题与材料分析中的问题分别返回。比较时只核对能在当前材料里定位的引句，分析变化、过期、无法核实和重复线索各自列出。分歧需要已有待核实记录，且两方都能按资料和观点 ID 找到未过期的原话。语义上的判断由 Agent 结合研究问题完成。[专题变化的返回字段](gateway-agents.md#追踪专题变化)

合集使用 `collections/collection_works` 保存知识关系，`collection_runs/collection_run_items` 保存批次世代、选择及子任务关联。博主运行项通过 `child_job_id` 关联子任务。`Database.capture_parent_ids()` 与 `batch_child_ids()` 查询真实关联，复用 capture 保留原 Gateway 上下文。确认先用 `CaptureOptions.processing_key()` 检查所有候选的有效处理选项，再在一个写事务中发布子任务；短链后来解析出的重复请求保留 ID 和 Gateway，进入持久等待状态，批次关联指向执行任务。取消保护依据其他活动父任务及独立等待者，完成刷新覆盖全部相关入口。

取消批次先按原 `creator/favorites/collection_context.parent_job_id` 撤销其共享等待记录，再依据实际父任务关系决定是否停止执行者；共享结果刷新不会恢复已取消的记录。等待者单独重试在同一状态更新事务中移除 artifacts 和 result 的旧执行者关联，普通重试保留检查点。Web 保留等待记录自身状态和请求，用实际执行者展示阶段、进度、授权范围及跳转入口；进行中与需要用户操作筛选依据当前共享执行状态。

合集清点只读取指定合集，不遍历博主的其他作品。稳定账号来自自身主页，Cookie 指纹只检测会话变化，不作为持久账号 ID。成员和顺序仅在完整读取后更新；部分发现另行标记。`collections/<首次名称>_<mix_id>/index.md` 与 `.data/collection.md` 保存可恢复关系，不保存账号、Cookie 或运行历史。用户删除、恢复和知识重建按作品 ID 重新关联，详情见[合集导入](collections-import.md)。

同一作品采集使用作品锁；条目修改使用跨进程操作锁。Worker 发布资料时在数据库写事务内校验租约，再写文档与检索投影。重新分析、恢复媒体等耗时操作在最终发布前重新读取当前条目，保留期间产生的用户修改。首次采集在最终发布的操作锁内也会重新按作品查找条目；若期间从废纸篓恢复了同一作品，按重新采集合并，保留恢复出的收藏、灵感、保留策略、创建时间和文档路径。若恢复出的资料与本次采集分属不同目录（根目录与博主文件夹），不合并、不改动恢复的资料，删除本次新下载的媒体和封面，任务以 `capture_restore_conflict` 失败，可重试。相关调用约定见 [Service 协作 API](service-collaboration-api.md)。

博主日报使用现有 Worker。订阅保存每日时间、时区和下一次截止时刻。到期后，Worker 在同一 SQLite 事务中记录日期、各博主任务、订阅会话与下一期时间。补抓按原时段合并作品及子任务，并保留每次复用已有资料的决定。采集状态变化、转写校正、条目入库或重新分析、移入废纸篓和恢复都会触发对应日期的重新汇总。删除导入展示历史时，在同一事务中保留日报所需的来源与作品引用。发布期间，`.douyin-wiki/daily-publications/` 记录目标文件和写入进度。Worker 重启后会继续发布原文件。被替换的文件保存在 `.douyin-wiki/daily-revisions/`，供仍打开旧文件的编辑器完成保存。读取日报时会立即核对该期，后台空闲轮询每次核对一期。能够合并的批注写回原日报，冲突内容另存为批注备份。订阅会话的日报就绪事件和日报状态在同一事务中提交。[博主日报使用说明](gateway-agents.md#博主日报)

定期维护由独立 LaunchAgent 调度，Worker 启动时补偿错过的维护。维护处理知识过期、孤立页面和媒体保留。临时媒体按条目 `media_policy.keep_keyframes` 保存快照清理：为 `true` 时只保留作品 `assets/<id>/frames/`，其余视频、音轨和检查点移入系统废纸篓；旧条目缺标记仍清理整个素材目录。`keep / discard` 的整体策略保留，删除整条资料仍将帧一起移入资料废纸篓。Web 只监听本机回环地址。

`frames` 清单、`frame_manifest_version` 和媒体策略经机器侧车保存并可重建。阅读接口只列出当前作品真实存在的图片，不返回绝对路径；旧资料仅按可信文件名恢复时间，无法验证的时间显示未知。网页 `/api/library/search` 复用已有文字检索和向量索引，先按作者、类型、标签、来源、收藏批次或专题启用来源限定条目，再排序。没有本地语义模型或查询失败时返回带提示的关键词结果；空专题不扩大范围，只读 Markdown 的语义索引覆盖限制在界面说明。


手动收藏批次按作品保存 `selection_explicit`。增量清点比较同账号、同范围的更早批次，只继承手动明确选择或已确认批次选择；本批首次清点冻结 `_baseline_work_ids`，详情读取不补写数据库。收藏范围由 MCP 新建参数确定，Web 只管理已有批次。

共享采集比较媒体保留策略和临时媒体的关键帧设置，详见[处理选项](service-collaboration-api.md#gateway-与停用边界)。等待者保留原请求和 Gateway 上下文，材料读取和校正 / 分析提交使用 `result.shared_capture_job_id` 对应的执行任务。

### 检索与资料关联

检索分析观点时，`source_quote` 和片段中的“原文”来自当前资料。程序按观点声明的位置回查转写、画面文字、图片文字或图文正文，允许空白差异，保留资料里的原始写法。无法定位时只显示分析内容，`source_quote` 为空。这项核对在读取时执行，旧索引也适用。提交分析时，数字连同小数点、正负号和百分号等符号一起核对，避免将“1.2 小时”误认成“12 小时”。

检索和专题变化共用 `evidence.py` 定位引句。先按原文和标点逐字定位，多个片段符合时优先选择覆盖所引时刻的段落。时间范围和精度取自实际命中的片段，避免忽略标点后又选中相邻的另一句话。引句只覆盖半句时，`source_context` 另列同一句中的前文和后文，各自带时间范围。每侧最多延伸到一个相邻段落，段间隔须在 0 至 1,500 毫秒内，遇到句末标点或分号停止。每侧保留靠近引句的 160 个字符，超长时标记 `truncated`。上下文不改变引句的时间、原文指纹或已有 AI 概括。

`search.py` 按片段内容分别建立全文索引和语义向量。灵感独立成段。作品标签只允许命中该作品的摘要记录，返回时标明匹配的是标签。旧的 `chunks.purposes_text` 列仍在，新索引将它留空。片段不再重复加入灵感、作品标题或内容类型。标题和类型只出现在作品摘要记录。返回全文检索结果时，标题和类型使用与索引查询相同的分词和匹配规则，单独标明命中的属性。

`embedding_signature` 以 `v3` 开头，同时包含实际模型与维数。旧库首次检索、建立新的资料索引或执行维护时，程序会按需重建索引。已有 Markdown 与原始媒体无需重做。`chunk_vectors` 表保存可重建的向量缓存。它与片段在同一事务写入，片段删除时自动删除对应缓存。为兼容已有读取方，仍保留 `embedding_json`。512 维向量的额外二进制数据每个片段占 2 KiB，每篇摘要另存两份用于计算资料关联的向量，此外还有 SQLite 表与索引开销。

文字索引按中文与英数字的边界分词，例如“用Docker运行MaxKB时”可分别查到 Docker 和 MaxKB。`index_metadata.lexical_version` 单独标记分词版本。旧库首次初始化时从现有片段重建一次全文索引，保留片段编号和已有向量。

严格全文匹配要求所有检索词都出现，避免一个常用词占满候选结果。普通中文查询的宽松匹配用相邻双字查找候选，再检查候选正文中是否有主题词或多组不重叠的双字。例如“手机技巧”仍可匹配“手机拍照技巧”，但“高铁退票手续费”仅匹配“支付手续费”时，“手续”和“续费”共享一个字，只算一组。语义模型仍可独立找回不同措辞的内容。

单独搜索英文词，或查询同时含有至少两个连续汉字和英文词时，文字检索按完整名称匹配，统一全角、半角和大小写。识别范围是含英文字母且长度至少为 3 的英数字词，以及 Q4 这样的两位字母数字组合。AI 等两字母词仍可直接查找。混合查询放宽匹配时至少保留一个名称。未命中任何名称的作品，仅语义相近时只供网页作为弱匹配浏览。单独搜一个英文词且没有文字命中时，仍允许语义检索找回中文译法。

查询按范围每批读取至多 512 个向量，用 NumPy 计算余弦相似度。除复核宽松匹配的候选正文外，程序在排序后读取选中的片段和对应条目。缺少语义模型时，字符向量仅用来调整文字命中的排序，避免无关文字因哈希碰撞被引用。用户补充灵感时，同一作品中内容相同且模型未变的片段复用旧向量。从 Vault 完整重建时重新计算全部向量。

每周维护一次读取作品摘要的关联向量，复用原有资料间相似度输入与判定阈值。灵感仍能影响整篇资料的关联。关联变动只更新条目、关联记录与文档，保留片段和提醒。评测方法和适用范围见[检索评测](retrieval-evaluation.md)。

## 开发验证

首行仅用于准备独立开发环境。已有所需依赖时直接运行后两行，不同步现用环境。

```bash
uv sync --locked --extra dev --extra embeddings
uv run --no-sync ruff check src tests
uv run --no-sync pytest -q -m 'not live'
```

`tests/conftest.py` 提供临时 Vault 与假适配器；`tests/support/web.py` 共用 Web 夹具、离线媒体适配器和带 Origin 的客户端，供正式测试及八个浏览器脚本调用。完整离线集有用例直接注入 `sentence_transformers`，因此验证环境也需 `embeddings` extra；该测试模拟模型初始化失败，不下载真实模型。浏览器回归使用隔离上下文和模拟网络。真实抖音冒烟需显式启用 `live`，前置条件见 `tests/test_live_smoke.py`。测试按接口、领域和恢复行为组织，不能因文件最初来自某轮审查就删除仍有效的回归用例。

真实博主日报清点用例需要显式设置 `DOUYIN_WIKI_RUN_LIVE=1` 和 `DOUYIN_WIKI_DAILY_LIVE_CASE`。后者指向 JSON 文件，包含带时区的 `window_start`、`window_end`，以及至少两位不同博主的 `profiles`。每项提供直接打开博主主页的 `url` 和独立核对的本期视频 ID 字符串列表 `video_ids`，无更新时填空列表。整组样本至少包含一条已人工核对的当期视频。用例在临时目录复制浏览器会话，核对账号、主页结果和半开统计时段，然后清理副本。

正式服务由仓库外独立 runtime 的 wheel 安装提供。开发和浏览器验证使用隔离工作区与临时 Vault。
安装步骤见 [README](../README.zh-CN.md#发行与升级)。运行 `uv build` 后，核对源码包和 wheel 中的
`_build.json`，确认清单与实际 Python 文件、Swift 资源、模板、样式、脚本及字体逐一匹配。
从源码包构建 wheel 会沿用原提交信息。缺少 Git 和原清单时，提交号与工作区状态为 `null`，
构建编号以 `source` 开头，仍可按文件摘要比较。

安装验收在仓库外的临时环境安装 wheel 及锁定的测试依赖，复制 `tests/` 与 `pyproject.toml`，
在副本运行 `python -m pytest -q tests/test_build_info.py tests/test_publication_transactions.py`。
确认实际导入路径位于临时环境。用例覆盖模拟采集、校正、分析、检索、收藏、媒体恢复以及进程中断。
检查 `/api/system/health` 的 `web.build.build_id`、`worker.build.build_id` 和 MCP `doctor` 的
`build.build_id`。Worker 编号来自最近一次心跳，需同时检查心跳是否有效。长连接进程保留
启动时的编号。Worker 仍单独比较 Python 文件摘要，检测运行期间的代码变动。
