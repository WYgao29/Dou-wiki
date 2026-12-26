# 项目文档

从[中文 README](../README.zh-CN.md) 或 [English README](../README.md) 开始安装和运行。产品定位见[产品说明](../PRODUCT.md)，功能变化见[更新日志](../CHANGELOG.md)。

## 使用与接入

| 需求 | 入口 |
| --- | --- |
| 配置已有服务，让 Agent 在当前会话完成任务 | [MCP 自助接入](agents/README.md) · [简明步骤](agents/quickstart.md) · [接入契约](agents/integration-contract.md) |
| 采集、校正、分析、查证和接续任务 | [Gateway Agent 指南](gateway-agents.md) · [紧凑协议](gateway-agents.md#紧凑协议gateway_protocol2) · [事件接续](gateway-agents.md#事件接续) |
| 订阅博主更新、从日报选入专题并比较复盘 | [博主日报](gateway-agents.md#博主日报) · [追踪专题变化](gateway-agents.md#追踪专题变化) |
| 管理手动批次 | [收藏导入](favorites-import.md#手动导入) · [合集导入](collections-import.md) |
| 查询按日收藏 | [按日查询](favorites-import.md) · [核验与启用条件](design/2026-12-21-favorites-daily-sync-verification.md) |
| 处理授权、等待和失败任务 | [排障指南](troubleshooting.md) |

按日收藏覆盖全部新收藏的视频，含未分组作品。按日读取默认关闭。启用或补录前需要两个午夜的实测报告，清点结束后还要区分待 AI 处理和已入库。手动导入仍按清单选择和确认。

## 开发与维护

| 需求 | 入口 |
| --- | --- |
| 核对仓库边界、模块职责和测试命令 | [仓库维护入口](../AGENTS.md) · [项目结构与处理流程](architecture.md) · [开发验证](architecture.md#开发验证) |
| 检查状态库兼容性与升级条件 | [按日收藏与版本隔离](architecture.md#按日收藏与版本隔离) · [升级和回退设计](design/2026-12-21-favorites-daily-sync.md#65-升级隔离旧进程与回退) |
| 安装发行包、升级独立运行环境 | [发行与升级](../README.zh-CN.md#发行与升级) · [本机 MCP 升级流程](local-mcp-upgrades.md) |
| 修改 Service、检查并发与文件发布 | [Service 协作 API](service-collaboration-api.md) |
| 复测原文定位、误引和性能 | [检索评测](retrieval-evaluation.md) |
| 修改桌面网页、检查资源和交互 | [Web UI 设计系统](web-ui-design-system.md) · [浏览器验证](web-ui-design-system.md#验证) · [字体与许可](../scripts/fonts/README.md) |

普通启动只接受空库或通过校验的版本 17 状态库。核对本机安装时，比较网页、有效的 Worker 心跳和当前会话 MCP `doctor` 的完整构建信息。已使用 `local_mcp.py serve` 的客户端在兼容升级时保留连接，直接连接的客户端需重连。

## 设计方案

[画面检索](design/visual-search-indexed-plan.md)与[独立 AI 术语仓库及热词接入](superpowers/specs/2026-10-08-ai-terms-design.md)保留为设计方案。主线提供文字检索和 Qwen3 识别，尚未接入这两项扩展。

## 历史记录

以下文档保留当时的设计、版本、验证范围和恢复依据。旧工具数量、数据库版本、安装路径及会话状态仅适用于对应记录。

| 主题 | 设计与验收 |
| --- | --- |
| 检索与阅读 | [阅读路径](maintenance/2026-10-31-reading-flow-polish.md) · [全局搜索](maintenance/2026-10-31-command-accessibility-fixes.md) · [桌面可访问性审查](maintenance/2026-10-30-desktop-accessibility-audit.md) · [五项设计修复](maintenance/2026-10-30-impeccable-five-fixes.md) |
| 网页设计与品牌 | [重设计规格](web-ui-redesign-readwise.md) · [静态原型](prototypes/readwise/README.md) · [品牌改名](maintenance/2026-10-21-dou-wiki-brand-rename.md) · [a13n 样式](maintenance/2026-10-21-a13n-styles.md) · [网页修复](maintenance/2026-10-20-web-ui-review-fixes.md) · [视频详情](maintenance/2026-10-12-video-detail-materials.md) |
| 部署与审查 | [反馈方案](design/2026-10-17-deployment-feedback-improvement-plan.md) · [实施记录](maintenance/2026-10-17-deployment-feedback-improvements.md) · [项目审查](maintenance/2026-10-13-project-review.md) · [修复复审](maintenance/2026-10-13-project-review-fixes.md) |
| Gateway | [紧凑协议规格](superpowers/specs/2026-10-03-gateway-token-optimization-design.md) · [实施计划](superpowers/plans/2026-10-03-gateway-token-optimization.md) · [精简方案](design/2026-10-10-mcp-gateway-simplification-plan.md) · [实施](superpowers/plans/2026-10-10-mcp-gateway-simplification.md) · [验收](superpowers/reviews/2026-10-10-mcp-gateway-simplification-acceptance.md) · [复审](superpowers/reviews/2026-10-11-mcp-gateway-review-fixes.md) |
| Qwen3 语音识别 | [可行性](superpowers/reviews/2026-10-07-qwen3-asr-feasibility.md) · [设计](superpowers/specs/2026-10-07-qwen3-asr-design.md) · [架构修订](superpowers/specs/2026-10-07-qwen3-asr-alignment-revision.md) · [实施计划](superpowers/plans/2026-10-07-qwen3-asr.md) · [验收](superpowers/reviews/2026-10-08-qwen3-asr-acceptance.md) · [复审与部署](superpowers/reviews/2026-10-08-qwen3-asr-review-fixes.md) · [转写恢复](maintenance/2026-10-12-qwen3-failure-recovery.md) · [修复复审](maintenance/2026-10-12-qwen3-review-fixes.md) · [对齐恢复](maintenance/2026-10-19-alignment-window-recovery.md) |
| 批量导入 | [收藏夹读取设计](superpowers/specs/2026-10-04-favorites-api-reading-design.md) · [实施计划](superpowers/plans/2026-10-04-favorites-api-reading.md) · [合集设计](superpowers/specs/2026-10-10-douyin-collection-import-design.md) · [验收](superpowers/reviews/2026-10-10-douyin-collection-import-acceptance.md) · [首次审查](superpowers/reviews/2026-10-10-collection-import-review-fixes.md) · [共享采集修复](superpowers/reviews/2026-10-10-collection-import-follow-up-fixes.md) |
| 仓库维护 | [仓库审计](audits/2026-10-01-repository-audit.md) · [原始清单](audits/2026-10-01-repository-inventory.json) · [实施与归档](superpowers/plans/2026-10-01-repository-cleanup.md) |

## 文件维护

正式回归放在 `tests/`，重要修复记入更新日志。通用接入规范放在 `docs/agents/`，客户端配置、临时脚本、日志和验证用 Vault 留在仓库外。开发与发行的文件管理规则见[仓库维护入口](../AGENTS.md#目录与入口)。`.test-*/` 与 `docs/screenshots/` 继续忽略，历史证据保留或整组归档。静态原型保留演示页面、捕获脚本、说明和图标许可，字体复用应用文件。
