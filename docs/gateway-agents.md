# Gateway Agent 接入指南

抖库只使用 `analysis_mode = "gateway"`，新采集请求通过 MCP 创建。Agent 接收用户请求并完成 AI 校正和分析。后台 Worker 在本地处理媒体和写入知识库，不持有会话。

## 运行边界

```mermaid
flowchart LR
    U["用户：分享文本 + 灵感"] --> G["当前 Agent"]
    G -->|"MCP：capture_douyin"| Q["SQLite 任务队列"]
    Q --> W["本地 Worker"]
    W --> K{"作品类型"}
    K -->|"视频"| D["专用浏览器获取媒体地址，下载工具保存媒体"]
    D --> T["ffmpeg + 配置的 ASR/OCR 后端"]
    K -->|"图文"| P["Playwright 下载原图"]
    P --> O["逐图 OCR"]
    T --> E["待 AI 处理事件"]
    O --> E
    E --> G
    G -->|"当前 Gateway 模型：消耗 token"| C["逐字稿校正 + 结构化分析"]
    C -->|"MCP：提交结果"| W
    W --> V["Markdown + SQLite 索引 + Git"]
    V --> F["已完成事件"]
    F --> G
    G --> U
```

本地执行且不消耗 AI token：链接解析、下载、音频提取、ASR、OCR、任务队列、Markdown、
索引和 Git。视频逐字稿校正、作品分析以及 Gateway 给用户组织回复时使用
当前 Agent 模型并消耗 token。原视频和原图不会发给模型；模型只收到文字、OCR 和元数据。

## 调用边界与多客户端

本指南适用于通过 MCP 使用抖库的外部 Agent。仓库维护规则见[根 AGENTS.md](../AGENTS.md)，通用自助接入入口见 [docs/agents](agents/README.md)。应用生成的 Vault AGENTS.md 约束知识库文档，三者职责分别维护。

外部 Agent 默认使用 `tools/list` 返回的全部 MCP 工具，按用户任务和已有授权完成查询、采集、分析、博主、收藏与合集导入、专题、提醒、重分析及维护，不设置查询或采集角色白名单，不逐项重复询问已授权操作。

本项目源码由 Codex 维护。外部 Agent 对仓库只读，不修改源码、项目配置、测试、依赖或 Git 状态，不在其中创建配置、技能、脚本、日志或临时文件。生效配置和工作目录放在仓库外，STDIO 从仓库外独立 runtime 的 wheel 安装启动，并禁止写入 Python 字节码；不使用源码 editable 安装。

接入时复用已确认的配置、版本 17 状态库和已登录的专用浏览器 Profile，确认全部工具和共用规则实际加载；不能仅保存一个不会被读取的文件。全部工具开放不改变任务归属和工具参数要求，目录划分及提示词也不提供服务端鉴权或任务排他领取。

多个 Agent 接入时，每个客户端使用独立 `gateway` 标识，保存 `channel`、`conversation_id`、`message_id` 和 `reply_target`，并约定各自处理的任务和会话。只处理分配给自己的事件，其他事件跳过且不确认；提交前调用 `get_job` / `get_analysis_context` 重读最新阶段，成功处理或交付后再确认。轮询需逐页扫描未确认事件，即使整页属于其他客户端也继续翻页；重启、失败重试与游标处理见下文“事件接续”。

当前 `list_job_events` 只有游标、未确认和数量参数，会返回混合路由事件；`acknowledge_job_event` 只接收事件 ID。`gateway_context` 用于回传路由，不能据此宣称服务端已实现按 Agent 授权或任务排他领取。同一任务由一个明确的执行者处理，避免重复提交；其他客户端仍可使用全部工具处理自己的任务。

## MCP STDIO 配置

按[自助配置步骤](agents/self-setup.md)读取客户端实际版本与配置机制，再将[STDIO 启动契约](agents/integration-contract.md#stdio-启动契约)映射为原生配置。现有入口 `douyin-wiki-mcp` 保持；通用启动方式使用已安装的 Python、`-B -m douyin_wiki.mcp_server`、仓库外工作目录和显式的 `DOUYIN_WIKI_CONFIG`。

共用规范不规定某个客户端的配置文件或字段，也不在仓库保存生效配置。接入 Agent 自己发现和转换格式，开放服务返回的全部工具；不能把一份特定客户端示例当作所有 Agent 的配置。服务当前只支持 STDIO，其他传输能力不足时记录限制，不修改源码补适配层。

普通启动不迁移旧状态库，旧 provider/local 分析配置也不会自动切换。接入 Agent 不自行删除旧库或同步现用环境。Web 能管理已有批次、任务和知识，不能代替 Agent 分析或唤醒已结束的对话。业务 CLI、Web 新建采集、聊天、模型设置及专题自动生成均已停用。

以当前 `tools/list` 为准。直接连接的客户端升级后重新连接并读取最新工具、instructions 和规则。使用[本机连接管理程序](local-mcp-upgrades.md)时保留客户端连接，由程序重新初始化服务、校验工具和说明，并在兼容时切换子进程。四个运行入口应使用同一独立 runtime，启动模板见[接入契约](agents/integration-contract.md#stdio-启动契约)。

## Agent 必须执行的工具顺序

查询已有任务用 `list_jobs`，可按状态筛选。用户提交作品时，按以下顺序处理。

1. 调用 `capture_douyin`。`inspirations` 逐字传递，不得改写；同时传入
   `gateway_context`，至少包含 `gateway`，尽量包含 `channel`、`conversation_id`、
   `message_id` 和 `reply_target`。
2. 采集调用迅速返回 `job_id` 后，用进度消息告知用户，并继续执行同一任务。
   按下文[状态读取与等待规则](#当前任务内持续执行)查询简短状态或持久事件，下载或转写未结束时等待后再检查；
   不用完整任务记录反复轮询。`job_id` 是中间回执，不能因此结束任务或要求用户再发一次检查指令。
3. 视频进入“待 AI 处理”且阶段为“逐字稿校正”后，调用
   `get_analysis_context`。当前 Agent 根据原话上下文和对应 OCR 直接修复识别错误、同音字和断句；
   无依据的金额等保留原表述，不得摘要、删句或补写内容。只调用一次
   `submit_transcript_correction`，原始 ASR 和修改记录会保留。
   图文不会出现此阶段，而会直接进入“内容分析”。
4. 新任务校正后直接进入内容分析，不调用独立复核模型，也不要求用户逐条校对。若历史任务仍显示
   “需要人工复核”，仅在用户明确要求继续该任务时调用 `retry_job`，不可自动重跑历史任务。`resolve_review` 仅用于兼容旧复核流程。
5. 进入“内容分析”后，再次读取上下文，严格按本次 `analysis_schema` 一次完成分类和
   分析，并调用 `submit_gateway_analysis`。视频原话、图文正文、OCR、AI 推断和用户灵感不得混写；
   事实、数字、日期、参数与方法尽可能写成带时间戳或 `image_index` 的 `knowledge_atoms`。
6. 收到“已完成”或“已完成（有提示）”后，把一句话、AI 推断、提醒候选和原作品
   链接回复到 `gateway_context` 指向的原会话；需要补充结果详情时，按回执的 `entry_id` 读取一次 `get_entry`。
7. 每个事件成功处理或投递后调用 `acknowledge_job_event`。确认操作是幂等的。未确认的最新可操作
   事件会保留，可在 Gateway 重启后继续处理；同一任务已经过时的旧事件会自动标记为 superseded。

默认持续执行到完成（含提示）、失败、取消或确实需要用户输入。已授权的视频直接按正常流程处理，不按时长增加确认步骤。
缺少后台回投能力不妨碍在当前对话内检查状态和回复结果；只在对话结束后仍需继续处理时使用自动接续机制。

`get_analysis_context.media_provenance.asr` 的 `confidence_status` 表示分数可用性：
`unavailable` 为没有分数，`partial` 为部分字幕有分数，`available` 为每段都有分数；
均不代表已验证的正确率。`confidence_note` 是非阻塞说明。不要因缺少分数、低分、数字或识别歧义
创建人工复核疑点；当前 Agent 应根据上下文和对应 OCR 保守校正。OCR 未出现对应内容不等于冲突，
两个来源相同也不保证正确。历史未解决疑点只在用户明确要求继续时重试。

## 紧凑协议（gateway_protocol=2）

服务保留默认协议 1，新调用优先显式选择整数 `2` 使用紧凑传输。它与分析结果的
`analysis_version=2` 是两个独立字段。状态查询可以单独使用 `get_job(..., gateway_protocol=2)`，
只需核对该工具的 schema 支持 `2`；这不要求校正和分析改用协议 2。校正和分析采用紧凑传输前，检查 MCP tool input schema：`get_job`、
`get_analysis_context`、`submit_transcript_correction`、`submit_gateway_analysis` 应都有
可选 `gateway_protocol`，枚举为 `[1,2]`，默认 `1`。旧服务没有该能力时使用完整旧流程，
不得用真实提交试探支持情况，也不能把增量补丁按协议 1 重放。

| 阶段 / 工具 | 协议 2 的材料与行为 |
| --- | --- |
| `get_analysis_context`，`phase=transcript_correction` | 完整原稿 `transcript`、OCR 投影、正文、逐字灵感、`correction_schema` 和材料版本；不检索既有知识 |
| `submit_transcript_correction` | 完整检查原稿，只提交有改动段的 `{id,text}`；`[]` 表示已检查且无需修改，也会生成完整校正稿并进入分析 |
| `get_analysis_context`，`phase=analysis` | `sources` 是分析输入正文，含有效校正稿、OCR、图文正文与定位；附既有知识和紧凑 `analysis_schema`，不重复发送全文副本 |
| `submit_gateway_analysis` | 接收紧凑 schema；可用编号恢复证据原文，也可使用显式引文；经原始材料校验后由 Worker 入库 |
| `get_job` 与两个提交回执 | 简短状态、`result` 摘要与链接、路由、错误及确认原因；不携带 `artifacts`、全文或 schema |

两次提交都必须带本阶段读取的 `context_revision`。校正成功后重新读取分析上下文，不能
因 `status` 相同而复用校正阶段版本。相同快照重读、重连可重建相同版本；材料、阶段或
任务更新后旧版本失效。版本绑定材料，不提供身份授权或排他领取；事件归属规则照常执行。

`sources` 每项为 `{kind,text,locations}`，同一 OCR 文字可以带多个实际位置。
位置中的 `source_ref` 在当前任务版本内有效：音频 `a:<segment_id>:<unit_index>`、
OCR `o:<observation_index>:<line_index>`、正文 `p:<unit_index>`。下标从 0 开始，
图片 `image_index` 仍从 1 开始。音频句子使用所属 ASR 段的实际时间，不能把单元位置当成更精确的句子时间。

`chapters[].evidence[]`、`knowledge_atoms[]`、`reminders[]` 可填写非空 `source_refs`。
服务端分别恢复 `quote` 与证据类型、`quote/provenance` 与定位、`source_quote`。
引用应有序、无重复、同类且连续；音频可跨相邻段，OCR 只能在同一原始 observation 内跨行，
正文可跨连续段落。不能跳过正文、跨图片或将音频/OCR 混成一组编号；混合来源继续用显式引文格式。
若同时提供引文、来源或定位，须与恢复结果一致；省略这些字段时由编号推导，不要填默认 `audio` 或 `null` 占位。
`provenance/evidence_type` 可省略，但出现时必须是对应来源枚举，不能为 `null`；紧凑 schema 不提供这两个字段的默认值。

非推断知识原子必须有编号，或有非空显式引文与合法定位。推断仍用
`atom_type=inference`、`provenance=ai_inference`，不能附编号。视频正文仅用于理解与提醒，
不能作为视频章节或知识原子证据；图文没有 chapters 时间轴，图片证据须有实际 `image_index`。
来源可定位不代表支持论断，Agent 仍须按原材料判断；既有知识不能充当本作品证据。

OCR 投影只去除附近精确重复字幕，并合并 60 秒内重复画面文字；原始字符、出现位置与后半片独有内容保留，
同文不会跨图片删除。没有全片 6000 字、20 条或图片数量截尾。客户端容量不足时报告限制，
不能遗漏后半片或图片完成分析；不改变 ASR/OCR 后端与采样方式。

同一个 OCR 原始记录内，两个保留行之间的有效内容会一并保留，避免去重后出现无法补齐的引用缺口。连续指原始文本不跳过有效字符，并非编号必须逐个加一；空白和标点由服务端恢复。断点错误会指出前后引用和可用的下一编号。

来源标记 `timestamp_precision="window"` 时，整段只有粗略识别窗口时间。使用其实际起止范围说明定位，不按句子位置推算更细时间；服务端会重新推导章节、知识原子、提醒和检索证据的精度。配乐歌词、旁白不自动等同于作者发言，不确定说话者时说明限制，保留原始转写。

以下示例中的任务、ID 与版本均须来自当前上下文；示例事实不能直接用于实际作品：

```json
{"job_id":"实际 job_id","gateway_protocol":2}
```

```json
{"job_id":"实际 job_id","gateway_protocol":2,"context_revision":"当前校正上下文的版本","corrections":[],"producer":"my-agent"}
```

```json
{"job_id":"实际 job_id","gateway_protocol":2,"context_revision":"当前分析上下文的版本","producer":"my-agent","analysis":{"title":"实际作品标题","knowledge_atoms":[{"id":"atom-1","statement":"从原文判断的实际事实","source_refs":["a:0:0"]}]}}
```

错误沿用 `invalid_job_state` 信封：`details.reason=context_revision_required` 表示缺版本，
`context_revision_mismatch` 表示版本失效，`invalid_source_ref` 表示引用格式、范围或字段冲突。
格式错误修正后可用仍有效的版本重新提交；版本失效必须重读当前阶段。错误只带必要路径、编号或当前版本，
不重传完整材料。成功后重放按阶段限制拒绝；丢失回执时先用紧凑 `get_job` 判断是否已推进。

等 Agent 的有效阶段 `next_tool=get_analysis_context`；已入队或处理中为 `list_job_events`；
完成后为 `null`，不要反复取完整材料。历史待确认任务的 `reason/duration_minutes`、授权 `auth_scope` 与
错误说明保留。等待授权时，`result.next_command` 提供本机登录命令，`result.retry_tool` 和
`result.retry_arguments` 提供授权后的 MCP 调用。`favorites_context/creator_context/collection_context`
的父任务和 `batch_silent` 保留；静默子任务
照常完成校正分析，成功处理或投递后才确认事件，不因紧凑回执自动确认。

紧凑协议减少应用往返正文，不保证固定计费 token 节省。实际用量取决于客户端如何保留历史和使用缓存；
真实客户端选择的协议、工具能力、材料版本与执行记录写在仓库外，不能只凭服务端已实现就记录已启用。

## 兼容协议示例（默认 gateway_protocol=1）

以下是 MCP 工具参数的最小示例。`job_id`、片段 `id` 和原会话路由须替换为刚读取的实际值；
视频先读 `get_analysis_context.phase`，图文和重新分析若直接返回 `analysis` 就跳过校正。
这里的示例文本只说明字段结构，不能直接当作作品分析结果提交。

```json
{"share_text":"https://www.douyin.com/video/7689429622975314067","inspirations":[],"gateway_context":{"gateway":"my-agent","channel":"chat","conversation_id":"conversation-123"}}
```

上面是 `capture_douyin`。协议 1 的视频 `submit_transcript_correction` 使用原始逐字稿中的全部实际 ID，
每项 `text` 必须保留完整内容；未修改的片段也必须显式回传原文。缺段、重复 ID、未知 ID
都会拒绝；仅当原稿为空时允许 `corrections=[]`。进入 `analysis` 后不可再次提交校对。
并发提交遇到任务已更新时，重新读取上下文和阶段，不要盲目重放旧结果。旧客户端仍可传 `review_issues`，但仅作为校正说明保留，
不会暂停新任务。不要为新任务填充该参数。旧格式例：

```json
{"id":"agent-0","start_ms":0,"end_ms":41870,"raw_text":"待核实的完整原句","reason":"专有名词待核实","suggestions":["完整候选原句"]}
```

`Service` 直调需要 `TranscriptCorrection` / `ReviewIssue` 实例，MCP 工具包装层会校验并转换 JSON：

```json
{"job_id":"实际 job_id","corrections":[{"id":0,"text":"完整校正后的第 0 段原话"}],"producer":"my-agent","model":"当前模型"}
```

分析请求应以本次 `get_analysis_context.analysis_schema` 为准。以下 `other` 类型的
`content_card.notes` 是字符串数组；若改用 `recommendation`，`criteria` 也必须是数组。
没有可核验证据时保持 `knowledge_atoms`、`chapters` 等为空，不能伪造事实或时间戳：

```json
{"job_id":"实际 job_id","producer":"my-agent","model":"当前模型","analysis":{"analysis_version":2,"title":"示例标题","one_liner":"示例一句话","relevance_to_inspiration":"","takeaways":[],"content_type":"other","facets":[],"content_card":{"kind":"other","notes":[]},"chapters":[],"knowledge_atoms":[],"actions":[],"open_questions":[],"reminders":[],"tags":[],"concepts":[],"entities":[],"contradictions":[]}}
```

`tags` 只根据本篇的中心内容生成，不提供或参考已有标签清单。通常两个，最多三个；
中心不够时可少写或为空。第一个写具体中心对象，第二个写所讨论的问题、方法或判断，
第三个只用于另一个同等重要的中心。中心对象可以是 FDE、Data Agent 等专名，
但顺带提到的产品、类比和例子不能作为标签，也不要用“AI”等背景词凑数。
新分析提交时去除首尾空白、丢弃空标签并按原顺序去重，仍超过三个就拒绝；
这个限制也适用于 `submit_analysis`，旧资料读取与索引保持兼容。
落库仍解析用户已经确认的合并别名，不做语义近似归类。

“需要登录授权”表示采集使用的浏览器需要登录或验证码。本机 Worker 通常已经
显示 macOS 授权引导；用户完成登录后，抖库会验证授权并自动重试相同授权通道中仍然暂停的任务。
Gateway 应先调用 `get_auth_status` 和 `get_job` 复核最新状态，不要反复打开浏览器或重复调用
`retry_job`。

**状态字段约定（程序判断用机读码）**：MCP/`get_job` 同时返回英文机读码 （`status` / 事件里的状态）和中文展示字段（`status_label`、`state_label`、`stage_label` 等）。Agent 轮询与分支判断必须用英文机读码（如 `awaiting_agent_analysis`、历史 `needs_review`）；面向用户回复时只用中文 label，不要用中文 label 做相等判断。若用户选择稍后处理、引导超时或本机弹框不可用，再按任务中的 `auth_scope` 提供手工登录步骤：
优先在仓库外工作目录、沿用服务配置环境运行 `<PYTHON_EXECUTABLE> -B -m douyin_wiki auth douyin`，完成视频主路径、图文、博主、收藏和合集共用的专用浏览器授权。
`<PYTHON_EXECUTABLE> -B -m douyin_wiki auth video` 为 yt-dlp 回退路径准备系统浏览器 Cookie。授权成功且任务仍暂停时，用 `result.retry_arguments` 调用 `retry_job`。
不得要求用户提供 Cookie；状态接口也不会返回 Cookie 值。

已有授权覆盖继续处理时，可用 `approve_job` 恢复库内的 `waiting_confirmation` 任务。为已有资料追加灵感用 `add_inspiration`，逐字传递用户文字。`add_purpose` 是兼容旧客户端的别名。

提醒候选不会自动写入 macOS。用户任务或已有授权覆盖创建提醒，且时间已解析为绝对时间时，调用
`confirm_reminder` 并传 `confirmed=true`，不因工具名包含“确认”再次询问。缺少具体内容或时间时才补充输入；重复调用会返回同一个系统提醒 ID。

对已有资料调用 `reanalyze_entry` 或 `reanalyze_all` 时会直接复用校正逐字稿和 OCR，事件从
“内容分析”开始，不需要再次校正，也不会触发下载、ASR 或 OCR。默认跳过 v2 条目，
只有显式 `force=true` 才重新生成。

## 博主选择式批量采集

用 `list_creators` 列出已建档博主，`get_creator` 读取指定博主资料，`list_creator_works` 查看已发现的作品及入库状态。补导 `import_creator_works` 和同步 `sync_creator` 可传 `retention` 和 `keep_keyframes`。省略 `retention` 时采用临时保留，不继承上一轮策略。新建子任务保存本批处理选项，重试继续复用。

用户提交博主主页或该博主任意作品时，先调用 `capture_douyin_creator`，并逐字传递博主灵感。清点失败时，只有确定链接不是博主主页才提示更换链接；短链临时失败和临时网络错误提示可以重试。数据库连接或写入失败不是临时网络错误，不因此提示可以重试。短链没有得到作品 ID、重定向次数过多或作品 ID 不一致时，不提示可以重试，也不提供重试；单条采集和合集、收藏子任务遇到这三类短链错误同样不可重试，`retry_job` 返回状态错误，批次的「重试失败项」会跳过它们。日报任务失败仍返回原始错误。
本地 Worker 完成主页清点后，父任务进入“待选择作品”：

1. 调用一次 `get_creator_inventory` 读取全部作品，并在同一条回复中展示固定编号、封面、标题、
   视频/图文类型、时长和发布时间。只有超大清单且用户明确接受分页时才传 `page/limit`。
2. 根据用户已给出的范围、类型、时间或标题条件直接选择作品，用稳定编号或作品 ID 调用
   `set_creator_work_selection`，分别写入“已选入库”与“未入库”。决定保存在 SQLite，不能只记在
   对话上下文里。选择与确认共用操作锁，并在同一事务里确认任务仍是待选择后再改决定；写回只合并选择摘要。
   批次已经确认时这次调用失败，已建立的子任务保留。
3. 还有“待入库”作品时先按已有条件完成选择。汇总待入库、已选入库、未入库和已入库数量后直接执行导入，不重复确认已给出的选择。
   清单不完整时，已有授权覆盖部分导入即可传 `accept_partial=true`；否则补充这项会改变范围的决定。
4. 调用 `confirm_creator_import` 后才会建立采集子任务。子任务沿用视频/图文的校正与分析流程；
   当事件含 `creator_context.batch_silent=true` 时完成 AI 工作但不逐条刷屏，等待父任务汇总。
5. 用户要重新采集之前跳过的作品时，调用 `import_creator_works`。

用户任务包含博主同步时调用 `sync_creator`，不重复询问已授权的同步目标。它会完整重新清点并只把新增作品放入新一轮
选择清单；没有新增时返回“同步完成：没有发现新作品”。一次性同步只执行本轮。用户要求制作每日视频简报时，使用博主日报订阅。
每个博主的新增资料都写入独立的 `creators/<博主名_短ID>/` 目录，旧资料保持原位并由博主索引链接。

## 博主日报

用户可以对 Agent 说「每天 08:30 检查这几个博主的新视频，合成一篇日报」，并附上主页链接。每个 Vault 有一份订阅。用 `configure_creator_daily_report(sources, daily_time, gateway_context)` 提交完整名单，支持主页、主页分享短链和已有博主 ID。只给出名字时，可从 `list_creators` 匹配库内博主。首次省略时间时使用 09:00，时区取自抖库配置，默认北京时间。

用 `get_creator_daily_report_schedule()` 查看名单、时区和下次执行时间。增减博主时先读取当前名单，再提交调整后的完整名单。省略时间会沿用已有设置，传入 `sources=[]` 停止后续定时抓取，往期日报仍可阅读。

Worker 按视频在抖音的发布时间筛选。每期从上一期截止时刻开始，到本期计划时刻之前结束，恰在截止时刻发布的视频进入下一期。首期从前一天的同一时刻开始。暂停后再启用时，若下一期仍是上一期的次日，窗口仍从上一期截止时刻开始，把检查时刻改晚也不会空出中间时段。若启用当天就是上一期的次日，但新的检查时刻已经过去，下一期会排到再后一天，窗口仍从上一期截止开始。暂停跨过一天或多天再启用时，不补已经错过的那些天。计划时刻落在夏令时跳过的钟点时，该期截止改用跳过之后的第一个有效时刻，正文里的统计时段写这个实际时刻。秋季重复的钟点用第一次出现。Mac 睡眠或 Worker 停止后，恢复运行时按错过的日期分别补抓。日报按博主列出原视频和已入库要点，尚待 Agent 分析的视频先引用带时间码的转写或画面文字。没有更新、主页读取失败、发布时间缺失和部分清单在正文中分别说明。

订阅启用期间，主页分页不连续、作品类型无法核实或网络暂时中断时，Worker 会在 15 分钟、1 小时、4 小时后依次补抓，最多三次。每次都检查这位博主在原日报时段内的作品，保留已经发现的视频和对应采集任务。该期曾复用的资料如果被移入废纸篓，日报会标明资料不可用；用户恢复后，笔记链接会重新出现。等待补抓期间，日报状态为 `monitoring`，正文与来源记录的 `next_retry_at` 提供下次补抓时间。需要再次补抓时，可对该期的博主任务调用 `retry_job(job_id)`。已有采集任务使用不同处理选项时，日报会标出对应视频，并继续处理其他视频。该任务入库后，日报会补上笔记链接。

主页返回的作品总数互相矛盾时，空列表会显示为检查未完成。翻页时需要重新登录，已核实的视频仍列在原期日报，登录后继续采集。旧版废纸篓记录暂时无法读取时，后台会保留本次发现的视频，等能核实删除记录后再创建采集任务。

日报默认保存在 `wiki/syntheses/博主日报/YYYY-MM-DD.md`。用 `get_creator_daily_report()` 读取最近一期，或传入 `report_date="YYYY-MM-DD"`。返回的 `markdown` 是生成的日报正文，`path` 是当前文件的 Vault 相对路径。如果移动或删除了文件，`path` 返回 `null`，接口仍提供最新正文。把原文件移回原路径后，抖库会继续更新它。可以在正文前后添加个人批注。发生无法合并的并发保存时，冲突内容会保存在同目录的批注备份里。若原路径已有其他笔记，或直接改过生成的正文，下一次内容更新会另存带“抖库”编号的文件，保留原笔记与批注。

Web 左侧「工作 → 博主日报」显示订阅状态、下一次检查时间和各期正文。任务详情中的「查看本期日报」会打开对应日期。

日报返回的 `topic_candidates` 列出当期已入库的作品，包含 `work_id`、`entry_id`、标题、作者、发布时间和原作链接。用 `work_id` 区分同名作品，加入专题时提交对应的 `entry_id`。待分析作品入库后才可选择。告诉用户有哪些候选，按用户选定的作品操作，不默认把整期加入专题。用户也可以在网页日报正文里勾选作品，再到顶部的「选入专题」确认。

- 新建时使用 `create_topic(title, entry_ids, report_date="YYYY-MM-DD", request_id=本次创建编号)`。首次提交前生成唯一编号。回执丢失时用原编号和原参数重试，返回已创建专题的当前状态。另建同名专题需换新编号。
- 加入已有专题时使用 `set_topic_sources(topic_id, sources=[{"entry_id": "dy-…"}], report_date="YYYY-MM-DD")`。只传所选作品，日期取自该期回执。重复提交同一作品只保留一份，已停用的来源需要在专题内单独启用。日期或作品不匹配时整批拒绝，重新读取日报后核对。
- 省略 `report_date` 时，`set_topic_sources` 继续按完整清单替换来源。不要用省略日期的调用追加日报作品。

返回值还包括各博主任务和 `awaiting_analysis_job_ids`。转写期间即使已有画面文字，日报仍显示处理中。提交转写校正、完成分析或重新分析资料后，日报会更新。在 Web 删除导入展示历史后，该博主的内容仍可阅读，来源记录的 `job_id` 为空，`archived_job_id` 保留原编号。

订阅带有 `gateway_context` 时，每期日报首次可读且完成清点或结束补抓后，原订阅会话会收到一次 `result.event_type=creator_daily_report_ready` 事件，包括所有视频都复用了其他会话任务的情况。客户端用事件中的 `report_date` 调用 `get_creator_daily_report`，取得当前路径和正文，交付整篇日报后确认事件。`creator_daily_scan_status` 事件用于跟进单个主页的清点、授权与补抓。后续转写校正和重新分析会更新同一篇日报。

## 合集选择式批量采集

用户提交合集分享文案或 `/collection/{mix_id}` 链接时，调用 `capture_douyin_collection` 并传递原会话 `gateway_context`。清点不下载视频，短链即使继续导航到第一集也保留原合集范围。合集短链或尚未展开的短链返回 408、429 或 5xx 时，解析失败并保留 HTTP 状态，用户可以稍后重试。

1. 等父任务进入 `needs_selection`，调用 `get_collection_inventory` 读取全部清单；不传 page/limit 时不会截成第一页。展示名称、读取是否完整、作品编号及实际数量。
2. 根据已有范围调用 `set_collection_work_selection`，`decision` 为 selected 或 skipped，ordinals、work_ids、all_works 三选一。用户明确要求全部入库时使用 `all_works=true`；部分导入先跳过其他可导入作品。编号为本轮 ordinal，不一定等于集数。
3. 每件可导入且尚未入库的作品都有决定后，调用 `confirm_collection_import`。已有授权覆盖完整清单时直接执行；部分清单需要已有授权覆盖 `accept_partial=true`，否则补充这项范围决定。重复确认不会重复创建任务，选项冲突会拒绝整批。
4. 本地 Worker 和当前模型继续完成各 capture 的转写、校正、分析与入库。`collection_context.batch_silent=true` 的新子任务不逐条刷屏；复用任务保留原 Gateway 路由与通知行为。等待其他 Gateway 时父任务仍为 monitoring，不能提前回复整批成功。
5. 用父任务查询汇总成功、已有、失败和取消；失败项调用 `retry_collection_import`。未确认且 `complete=false` 时也可用该工具重新清点，仍存在作品的明确选择保留，新作品待选择；已确认或完整清单需要再读取时创建新批次。

短链解析后才识别出重复请求时，等待记录仍保留原任务 ID 与 Gateway，状态为 `monitoring`；结果的 `shared_capture_job_id` 指向执行任务，`shared_job_status` 给出执行状态。协议1和2均保留这两个字段。读取上下文和提交校正、分析使用执行任务 ID，等待记录不产生第二次待分析事件。终态与完成通知沿用各自原会话。全部已有资料或全部跳过的批次也会生成正常完成事件。

取消批次同时撤销原批次上下文所属的等待记录，被撤销的记录不再接收完成通知，其他请求仍需要的执行任务可以继续。等待记录跟随执行者失败后，可通过 `retry_job` 独立重试；入队及下载中的回执会清除旧 `shared_capture_job_id/shared_job_status`，保留原任务 ID 与 Gateway。重试后查询当前任务，再根据新的共享关系接续。

`get_collection/list_collections` 查询持久知识关系，`list_collection_imports` 查询操作历史。合集索引引用已有资料目录，清理批次历史不会删除知识关系。详细参数及验证边界见[合集导入](collections-import.md)。

## 检索与引用

`search_knowledge` 与 `search_topic` 保留原参数和返回字段。新结果通过 `source_type` 标明来源。先看命中字段 `match_field`，再用 `original_url` 和定位信息回查。老版本缺少这些字段时可用 `get_entry` 核对原始材料。

| `source_type` | 含义 | 引用时如何处理 |
| --- | --- | --- |
| `original` | 校正逐字稿、视频画面文字、图文图片文字或作品正文 | 查看 `source_quote`、`provenance` 与 `source_locator`，检查上下文及识别准确性 |
| `analysis` | AI 归纳的摘要、观点、收获或行动 | 引文可辅助核对。模型归纳不能直接作为作者原话 |
| `inspiration` | 用户写的灵感，可能附用户指定的句子或起止时间 | 只能说明用户记录了什么。要引用作品，另找原文 |
| `metadata` | 标题、标签或作品类型 | 用来找到资料，无法单独证明作品中的说法 |

`source_locator.field` 指向 `get_entry` 返回的材料字段。逐字稿可带 `segment_id` 和起止毫秒。图片文字的 `index` 是 OCR 记录的数组下标，从 0 开始，向用户展示的图号用从 1 开始的 `image_index`。知识原子的 `id` 指向分析记录，需结合 `provenance` 核对引文。时间精度为 `window` 时只引用给出的时间窗口。

检索结果的 `source_quote` 和专题变化中的 `quote` 可能只覆盖半句。遇到 `source_context` 时，把 `before.text`、引句、`after.text` 按顺序连读，检查是否漏掉了否定、前提或例外。例如“没有提醒它”和“检查数据，就可能漏检”分在两段时，单独引用后一段会改变因果关系。引用跨段内容时保留各段的 `start_ms`、`end_ms` 和 `timestamp_precision`。前文或后文可能缺省，标有 `truncated=true` 或仍无法判断原意时，用 `get_entry` 查阅完整逐字稿。AI 概括与原文冲突时，按原文说明差异。

`match_method` 区分全文匹配、直接包含、标签和语义匹配。`fts_relaxed` 表示只匹配了部分文字。找到相关主题后仍需核实材料能否回答问题，依据不足时明确说明缺少什么。`score` 与 `confidence` 用于排序。`inspirations` 是整篇资料的附加信息，单凭它不能判断命中了灵感。比如财经视频附有“冰岛极光路线”灵感时，检索可以找回这篇资料。只有灵感命中时，应说明视频材料中未找到相关证据。

## 收藏与专题

按日收藏需要版本 17 的状态库，默认关闭。用 `get_favorites_daily_sync(day?)` 查询本地进度。用户明确要求后，才用 `configure_favorites_daily_sync` 配置订阅或用 `sync_favorites_day` 补录一天。传递实际的 `gateway_context`。服务自行核对本机读取许可、[两个午夜的只读报告](design/2026-12-21-favorites-daily-sync-verification.md)和原账号。MCP 不接收报告、密钥或强制通过参数。首次登记前查询可能显示未验证。证据不足时报告「收藏日期未验证」，不要用手动批次模拟按日结果。原对话结束后能否自动接续尚未实测，转写完成后只能标为「待 AI 处理」。

`inventory_complete` 只表示该次清点完成。遇到 `awaiting_analysis_job_ids` 时报告「待 AI 处理」，按原任务归属和协议 2 接续校正与分析。核对 `entry_id`、笔记和检索结果后再报告已入库。未在原对话结束后验证客户端自动接续前，不承诺无人值守。

手动收藏导入通过 `scan_favorites` 开始清点，可传 `folder_ids`、`include_images`、`directory_only`、`keep_keyframes` 和原会话 `gateway_context`。用 `get_favorites_import` / `list_favorites_imports` 读取批次，`set_favorites_selection` 保存选择，`confirm_favorites_import` 按已有授权确认，`retry_favorites_import` 按状态重试。没有新建 Web 表单或额外扫描模式参数；Web 保留已有批次管理。收藏子任务的 `favorites_context.batch_silent=true` 只抑制逐条完成消息，校正和分析仍须完成。

用 `list_topics` 查找已有专题。专题研究先用 `search_knowledge` / `get_entry` 读取资料，通过 `create_topic` / `set_topic_sources` 保存范围。专题内只用 `search_topic` / `get_topic` 的当前启用来源回答。没有证据时明确说明，不回退全库。用户要求保存或已有授权覆盖保存时，用 `save_topic_note(..., confirmed=true)` 逐字保存笔记。首次提交前生成一次 `request_id`，在回执丢失或其他需要重试的情况下复用该标识。专题没有自动成果生成，Web 也不提供 AI 聊天。

### 追踪专题变化

用户问「和上次相比有什么变化」时，先读 `get_topic(topic_id)`。上次指最近一次正式复盘。用户指定历史复盘时，从 `artifacts` 中找到对应的 `note_type="review"`，再调用 `get_topic(topic_id, baseline_id=该复盘的id)`。查看历史、搜索和保存普通备忘都不会移动默认起点。旧笔记仅供了解之前的判断，其中的引述必须在当前启用来源里重新核对。

保存时明确选择笔记类型。旧客户端省略 `note_type` 时沿用升级前的行为，系统将其视为正式复盘。

| 用户意图 | `save_topic_note` 参数 | 对下次比较的影响 |
| --- | --- | --- |
| 记录想法、阅读顺序或普通笔记 | `note_type="memo"` | 保留上次复盘和待查问题 |
| 保存本次正式复盘 | `note_type="review"`，附 `expected_revision`。改动待查问题时另传 `open_questions` 和 `expected_review_id` | 以当前启用来源作为新起点，保留历史复盘 |

| 返回字段 | 使用方法 |
| --- | --- |
| `changes.status`、`baseline_id` | `compared` 表示可与该复盘比较。`no_baseline` 表示尚未保存正式复盘，`legacy` 表示旧笔记缺少内容记录。后两种情况说明原因，只整理当前证据。 |
| `review_questions` | 所选复盘单独记录的待查问题。逐项列出能回答它的新引句，资料不足时保留问题。旧笔记可能仅在正文中写了问题，也要回看正文。 |
| `added`、`modified`、`reanalyzed`、`excluded_count` | 分别是新进入范围的资料、原文或定位变化、仅分析变化和已退出范围的数量。刚加入专题的作品可能早已发布。 |
| `new_evidence`、`repeated` | 先挑能改变判断的引句，再按问题合并相似观点。短引句相同时，先检查前后文中的条件和否定词。相同 AI 概括对应不同原话时，新引句仍列入 `new_evidence`，同时在 `repeated` 中提示概括相同。 |
| `conflicts`、`needs_review`、`questions` | 这些是当前仍待核实的分歧、过时或缺乏可定位引句的资料，以及来源分析中留下的问题。它们可以早于本次比较。 |

只用 `search_topic` 补查当前启用来源。区分 `quote` 原话和 `statement` 概括，引用作品链接、转写时间范围或图片序号。标为 `window` 的时间只给近似范围。分歧先核实是否同一对象、条件和时期，列出两边的原话。单方缺失或比较条件不同时说明证据不足。没有相关证据时直接说明，不用全库补齐。

把比较草稿先交给用户。用户要求保存正式复盘或已有授权时，传 `note_type="review"`、`expected_revision=topic.source_revision` 和本次 `request_id`。来源版本已变化时重新读取、核对并更新草稿。同一次保存回执丢失时复用原请求。

没有改动待查问题时，省略 `open_questions` 和 `expected_review_id`，保存时自动沿用最新问题。改动时用 `open_questions` 传完整列表，全部解决时传 `[]`。`expected_review_id` 取编辑前未指定历史起点的 `get_topic(topic_id)` 返回的 `changes.baseline_id`，首次复盘传 `""`。即使对照更早的复盘，也要以最新问题为准。遇到复盘冲突时重新读取，核对双方改动后再保存。

### 共享采集任务

共享适用于单条、博主、收藏与合集。共享要求媒体保留策略 `retention` 一致。临时保留时还须核对是否长期保留关键帧（`keep_keyframes`）。合集在 `options` 内传入这两个选项。详见[处理选项比较规则](service-collaboration-api.md#gateway-与停用边界)。`result.shared_capture_job_id` 指向实际执行者，`result.shared_job_status` 是其状态。按执行任务 ID 读取和提交材料，同一执行者由已约定的 Agent 处理；等待者保留自身任务 ID、灵感与原会话通知，不能对等待记录重复分析。

## 事件接续

### 当前任务内持续执行

Agent 收到 `job_id` 后保持当前任务运行，使用 `get_job` 和 `list_job_events` 检查进度。
先核对 `get_job` 的 input schema：支持 `gateway_protocol=2` 时，所有状态查询都显式传入 `2`，
只读取简短状态、阶段和回执；这个选择独立于校正、分析所用的协议。默认协议 1 会返回包含逐字稿和 OCR 的完整任务记录，
不用于反复轮询。旧服务不支持简短状态时，以持久事件为主要等待入口，必要时才读取完整任务以核对状态或恢复阶段，
不向旧服务传入不支持的参数。只有进入校正或分析阶段时才读取完整的阶段上下文。
任务尚未进入可操作阶段时使用客户端的等待能力，并逐步延长检查间隔，避免无间隔重复调用。
待校正或分析时读取最新上下文并提交，完成后在当前对话直接回复结果。当前对话没有 `reply_target`
不等于不能回复；仅填写实际可获得的路由字段，不猜造会话或消息平台标识。

没有新事件不代表任务已结束，仍需核对任务状态。`completed`、`completed_with_warnings`、`failed` 和 `cancelled`
都是终态，即本轮处理已经结束；回复对应结果并按事件确认规则处理本任务的事件后，停止该任务的轮询和自动接续。
用户取消的任务不自动调用 `retry_job` 恢复。确实缺少用户输入时报告所需输入并暂停跟进。
遇到客户端执行时长或轮数限制时，优先交给已有的自动接续机制，避免把再次手动触发作为正常使用步骤。

### 对话结束后的自动接续

`list_job_events` 是持久事件游标，不是内存通知。它支持 `after_event_id`、只返回未确认事件，
并携带原始 `gateway_context`。没有 `gateway_context` 的任务不会进入投递队列。写入事件本身不会启动 Agent，Web 也不能唤醒已结束的对话；
只有需要在对话结束后继续处理时，才由客户端提供自动续跑、会话心跳、定时任务或事件桥。
会话心跳是在会话空闲后自动发起下一轮检查的客户端功能，与 Worker 的运行状态记录不同。
调度归客户端管理，不作为普通采集的接入前提。优先复用客户端已有机制，可选择：

- 在支持后台任务续跑时，把 `job_id` 交给 Gateway 自身的后台任务；
- 使用客户端的会话心跳或定时任务调用 `list_job_events`；
- 使用无模型的 MCP 客户端分页调用 `list_job_events`，再由 Gateway 的事件桥
  唤醒一次 Agent。

#### 客户端原生自动接续

使用前两种方式时，将指定 `job_id` 与实际可用的原会话绑定，沿用上述简短状态查询、事件归属和终态停止规则。
核对客户端能恢复指定任务并交付结果即可，无需另配常驻监控器、脚本或定时器。会话心跳与自动续跑可能调用模型，
是否消耗 token 以客户端实际执行方式为准。

#### 自建事件桥（可选）

最后一种方式的“事件桥”属于 Agent 的部署配置，不由本项目自动安装。以下步骤和伪代码只适用于选择自建事件桥的实例，
不作为客户端原生自动接续的前提。该桥的空轮询只调用本地 MCP 工具、不调用模型；有可操作事件时才唤醒 Agent：

1. 配置上面的 MCP STDIO server，并让 Agent 能访问 `list_job_events`、`get_job`、
   `get_analysis_context`、提交、复核和 `acknowledge_job_event` 工具。
2. 仅在选用自建桥时，配置仓库外的无模型 MCP 客户端，沿用同一服务启动环境逐页调用
   `list_job_events(after_event_id=cursor, unacknowledged_only=true, limit=100)`。
   每轮从 `cursor=0` 开始，按整页最后一个事件的 ID 推进；即使本页事件全部属于其他客户端，
   也继续翻页，直到返回空数组。工具空页返回 `[]`，不能用“stdout 是否为空”判断。
   只唤醒分配给当前 Gateway/会话的事件，并按 `gateway_context` 路由到原会话。
   不要只依赖“输出变化”触发：处理或交付失败时保留未确认，按失败次数有界重试并退避，
   同时继续扫描本页其他事件及后续页。每轮和重启后重新从头扫描，
   不跨轮持久化 `after_event_id` 高水位，以免跳过早先失败的未确认事件。
   事件用于 ID 和路由；业务分支读取 MCP `get_job` 的英文 `status` 与
   `get_analysis_context.phase`，不要将中文 label 与内部状态码比较。
3. Agent 处理每个事件前按上述状态读取规则查询任务，核对任务仍处于该事件对应的可操作阶段；
   仅在当前任务需要 AI 处理时调用 `get_analysis_context` 读取最新 `phase` 和 schema，终态事件直接处理结果。
   `awaiting_agent_analysis`
   可能先后对应 `transcript_correction` 和 `analysis`，状态相同也要处理新事件。
4. 按当前阶段调用工具，成功提交或成功交付原会话后才确认事件。提交或交付失败时保留未确认，
   供下一轮及重启后重试；不要先确认。以事件 ID、job ID 和 phase 识别重复投递，
   但仍在提交前重读当前阶段，已推进的阶段不再重复提交。这是可重试投递，不保证恰好一次执行。
   过时事件会标记 `superseded`，默认监控只返回仍可操作的未确认事件。

以下是自建事件桥的伪代码；`read_job_status` 按上述 schema 检查选择简短状态或兼容读取，实际唤醒与消息投递 API 由客户端提供：

```text
every polling interval:
    cursor = 0
    while true:
        events = mcp_without_model.list_job_events(
            after_event_id=cursor, unacknowledged_only=true, limit=100
        )
        if MCP failed or events is not an array: retry with backoff; return
        if events is empty: break
        cursor = events[-1].id  # advance past the whole page, including skipped events
        for event in events:
            if event is not assigned to this Gateway/conversation: continue
            if event is waiting for its retry backoff: continue
            try:
                job = read_job_status(event.job_id)
                if event is obsolete for job: continue
                if job requires AI:
                    context = mcp.get_analysis_context(event.job_id)
                    process current context.phase, preserving batch_silent
                else:
                    process current job result; deliver to event.gateway_context unless batch_silent
                mcp.acknowledge_job_event(event.id) only after successful processing/delivery
                if job.status in {completed, completed_with_warnings, failed, cancelled}:
                    stop following this job; keep other jobs and shared scheduler running
            on processing, delivery or MCP failure:
                leave event unacknowledged; schedule bounded retry with backoff; continue
```

Hermes 可按实际版本选择[持续目标](https://hermes-agent.nousresearch.com/docs/user-guide/features/goals)、
[会话心跳](https://hermes-agent.nousresearch.com/docs/user-guide/features/heartbeat)或
[定时任务](https://hermes-agent.nousresearch.com/docs/user-guide/features/cron/)。分别核对当前任务执行、空闲后的自动唤醒和结果投递，不能因缺少某一种回投方式就认定客户端无法持续执行。

自动接续只跟进指定任务，任务完成（含提示）、失败或取消并交付结果后停止该任务的跟进；
不停止其他任务或客户端共用调度。状态没有变化时不反复通知用户。
客户端确实无法在对话结束后恢复时如实报告限制，不将其写成所有桌面客户端都必须手动检查。

自建事件桥使用上述伪代码调用 MCP 进行无模型分页扫描，在仓库外运行并沿用服务配置。
兼容命令 `douyin-wiki gateway monitor-events` 在没有未确认事件时
不输出任何内容，有事件时固定返回最早的 100 条；它只作单页探测，不能代替完整分页扫描。
选用 Hermes 时可用 `hermes mcp test douyin-wiki` 检查 MCP；只有使用 Hermes cron 接续时才检查相应定时任务：

```bash
hermes cron list
hermes cron runs --limit 10
```

## 推荐 Gateway 系统指令

可把以下内容加入负责此知识库的 Agent 指令：

```text
使用 tools/list 返回的全部抖库 MCP 工具，按用户任务和已有授权执行，不逐项重复审批。
抖库源码由 Codex 维护，本 Agent 对仓库只读；所有配置、技能、脚本、日志和临时文件放在仓库外。
复用已确认的配置、版本 17 状态库、专用浏览器 Profile 和独立运行环境。直连升级后重连，托管兼容升级保留客户端连接。
用户提交抖音作品时调用 capture_douyin；灵感没有提供时不强求，有提供时必须逐字传递。
只处理分配给当前 gateway/会话的事件，其他事件跳过且不确认；提交前重新读取任务和阶段。
capture 时保存实际可获得的 gateway/channel/conversation/message 路由，不猜造缺失字段。
收到 job_id 后用进度消息告知用户，继续等待并检查状态或事件，不结束任务、不要求用户再发检查指令。
先核对 get_job 的 schema；支持 gateway_protocol=2 时所有状态查询显式传 2，与校正和分析所用协议独立。
默认完整 get_job 不用于反复轮询；旧服务以持久事件为主要等待入口，必要时兼容读取完整任务。
视频直接按正常流程处理，不按时长增加确认或提示。
新调用优先显式选择 Gateway 协议 2；默认 1 仍保留，提交携带当前阶段 context_revision。
共享等待记录按 result.shared_capture_job_id 读取和提交实际执行任务，保留原 ID 与原会话通知。
任务进入“待 AI 处理”后，视频先校正逐字稿，图文直接按返回的 schema 分析；
不得改写灵感，不得把 AI 推断当作作品原话。历史任务按用户目标和已有授权处理，不重跑无关任务。
“需要登录授权”时先调用 get_auth_status 和 get_job，等待本机授权引导完成并复核最新状态；
只有自动引导未完成时，才根据授权范围提示用户运行 auth video 或 auth douyin，授权成功后再重试。
完成后把原作品链接、摘要、灵感关联、时间戳或图片编号证据和提醒候选发回原会话。
成功处理每个 job event 后确认该事件。
当用户要求保存某个博主时，调用 capture_douyin_creator，先展示清单并把用户的选择逐项写入；
所有作品选中或跳过后调用 confirm_creator_import；同步属于用户任务时调用 sync_creator。
用户已给出作品选择、同步范围或其他操作目标时直接调用相应工具，不因确认工具名称再次询问。
持续执行到完成（含提示）、失败、取消或确实需要用户输入；收到终态并交付结果后停止该任务的跟进，取消后不自动重试。
只有需在对话结束后继续时才使用客户端自动接续机制；原生自动接续无需额外常驻监控器，自建事件桥单独配置。
```

## 调试

`run_maintenance` 默认预览过期标记、孤立页面检查和媒体清理。已有授权涵盖实际执行时才传 `apply=true`。

分析输入错误返回 `invalid_analysis`，`details.errors` 给出字段路径、原因及数量/长度限制；按提示修正后向同一待分析任务重新提交。已有引用、状态和材料版本错误保留原错误码。协议 1 保留历史要点规范化，超过 5 条时在回执中提示截断；协议 2 明确拒绝超过 5 条。

在仓库外工作目录沿用实际 runtime 和 MCP 配置环境运行 `douyin-wiki doctor`、`auth status` 或 `web status`。单页兼容探测使用 `douyin-wiki gateway monitor-events`；完整事件扫描使用 MCP `list_job_events` 分页。

核对安装版本时，读取 MCP `doctor` 的 `build.build_id`，与网页「系统设置」的网页、后台构建编号比较。
构建不一致时，先核对 Worker 心跳和[连接方式](#mcp-stdio-配置)。托管连接按[升级流程](local-mcp-upgrades.md)检查切换结果。

作品页写入返回 `source_conflict` 时，
保留手写内容，向用户说明 `details.source_path` 和 `details.pending_path` 两个相对知识库的路径，
避免反复提交同一个冲突或直接替换原文件。

任务状态用 `get_job(job_id, gateway_protocol=2)`，进入可处理阶段才用 `get_analysis_context` 读取材料；共享记录先检查执行任务 ID。业务 CLI 已停用，不以旧 CLI 提交命令诊断 Gateway。

如果任务已完成但 Gateway 没有回复，先看未确认事件中是否保留了正确的
`conversation_id`/`reply_target`。如果任务停在“待 AI 处理”，说明本地媒体处理已经
完成，等待 Gateway 调用校正或分析提交工具，而不是 Worker 故障。
