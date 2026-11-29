# 项目状态表

> 这张表的用途只有一个：**回答"原设计的每一层落地了吗"**。
> 不是功能说明（那是 `REQUIREMENTS.md`），也不是变更记录（那是 `../CHANGELOG.md`）。
>
> 规矩：**每次对话结束前更新它。** 状态只有三种，不许含糊：
>
> | 标记 | 含义 |
> |---|---|
> | ✅ | 做完且验证过（有断言或实跑证据） |
> | 🟡 | **零件在，但没接上**（能被调用，但不会自己发生 / 没挂到触发点） |
> | ❌ | 没做 |

最后更新：2026-11-29（`pmem 0.2.0`）

---

## Level 0 数据与状态

| 项 | 状态 | 证据 / 缺口 |
|---|---|---|
| 原文只追加 + 穿透清除 | ✅ | `messages.content` 不可改；`purge` 穿透原文/FTS/段/标签/冷队列/附件/路由预览 + 审计 |
| 全文索引 + 触发器同步 | ✅ | FTS5 external content；中文靠预分词（trigram 对两字词 0 命中） |
| 标签：段 + 六维闭集 + 待审 | ✅ | 机构/人物/地点/主题/任务/情绪；闭集外的值进 pending、不参与检索 |
| 决议队列 + 两段式动作 | ✅ | `propose` 只写建议 → `apply` 才执行 → `action_log` 审计 |
| 附件（内容寻址） | ✅ | sha256；图片描述进检索 |
| 实体 / 任职区间 | ✅ | `entity_tenure`，区间未知留 NULL |
| 用户状态（口径 + 有效期 + 证据） | ✅ | `profile_facts`，`confirm()` 自动取代旧冲突值，`superseded_by` 串起不删除 |

## Level 1 实时交互（前台）

| 项 | 状态 | 证据 / 缺口 |
|---|---|---|
| 路由 = 检索规划 + 工作域隔离 | ✅ | 输入 = 这句话 + **可查清单**；输出 `domain` + `record` + `queries[]` |
| 规则下限兜底 | ✅ | 命中 `RECALL_HINTS` 时若路由未给查询则补一条原文检索 |
| 工作域热窗隔离 | ✅ | `domain=work` 不注入闲聊热窗；不再错误静音整场 IM 会话 |
| 综合回复（人设 + 热窗 + 命中原文） | ✅ | `chat.ChatSession.respond` |
| 热/冷分层（按睡眠边界） | ✅ | 间隔 ≥6h **且** 与睡眠窗重叠 ≥2h；注入边界 = 排除边界 |
| 静音会话隔离 | ✅ | `no_recall=1` 排除热窗、全文/标签检索与转冷整理队列 |
| 门口（外部把消息递进来） | ✅ | `pmem serve` 起本地 HTTP：`/note` `/context` `/daily` `/health` |
| 提示词组装（RAG 替代的本体） | ✅ | 五段固定顺序 + `profile.md` 逐字注入 + 热段保险丝 + 本地时间星期锚点 |
| 类目树承担模糊 | ✅ | `tags.path` 物化路径 + `search_by_tag(include_descendants)` |
| 证据门 / 第三档复核 | ✅ 已删除 | 已从主链路与配置中移除死代码（见 `REQUIREMENTS.md` 第 2 节） |

## Level 2 异步整理（后台）

| 项 | 状态 | 证据 / 缺口 |
|---|---|---|
| 切段 + 打标 + 待审 | ✅ | `tagging.apply_segments` / `run_pending` |
| 转冷入队（幂等） | ✅ | `mark_cold_before`（自动排除静音与任务会话） |
| **每日凌晨自动跑一班** | ✅ | `pmem serve` + `alarm.py`；空库离线不误报失败，无模型时不乱盖章 |
| 周复查 / 月复查 | 🟡 | 零件在（`review.weekly/monthly`），**没有定时器**，要手敲 |
| 常驻进程 | ✅ | `pmem serve`（心跳 60s；`--once` 可只跑一次） |

## 接入

| 项 | 状态 | 证据 / 缺口 |
|---|---|---|
| CLI 两个出口（context / note） | ✅ | 任何能跑命令的程序都能接 |
| DSH / IM 真正接上 | ❌ | 仍缺 DSH 消息到达自动钩子；目前靠 MCP 预设由模型主动调用 |
| 宿主适配器（IM 专用） | 🟡 | `integrations/dsh-pmem` Preset `pmem-im` + `tools/pmem_mcp.py` |
| 参考 HTTP 客户端 | ✅ | `tools/pmem_client.py` (`respond`) |

## 工程与文档

| 项 | 状态 | 证据 / 缺口 |
|---|---|---|
| 零第三方依赖 | ✅ | 仅 Python 3.11+ 标准库 |
| 行为断言（无密钥可跑） | ✅ | `python tools/run_all.py` |
| 隐私 / 密钥扫描 | ✅ | `check_privacy.py` + `check_tracked.py` |
| 核心文档收口 | ✅ | `README.md` + `REQUIREMENTS.md` / `ADAPTER.md` / `STATUS.md` + `CHANGELOG.md` |
