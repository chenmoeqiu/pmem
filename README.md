# pmem —— 本地个人记忆库

一个**不做向量检索**的个人 AI 记忆底座。所有对话以带时间戳的纯文本存在本地
SQLite 里，检索靠**标签**和**原文精确匹配**，而不是语义相似度。

它的目标不是"更懂你"，而是**不再乱联想**。

> 📌 **核心文档只保留三份：**
> - [`docs/REQUIREMENTS.md`](docs/REQUIREMENTS.md)（需求唯一标准：做什么、不做什么、提示词形状）
> - [`docs/ADAPTER.md`](docs/ADAPTER.md)（HTTP 接入契约：`pmem serve` 与 `tools/pmem_client.py`）
> - [`docs/STATUS.md`](docs/STATUS.md)（当前实现状态表）

---

## 它解决什么问题

主流 RAG 记忆方案会把"旅行"关联到"摄影"，再把"摄影"关联到你提过的相机，
最后在你规划徒步路线时热情地建议你带上那台 ZV-E10 和一杯威士忌——它没有时间轴，
也没有常识边界，只有向量距离。

本项目换了一条路：

| | 向量检索（RAG） | 本项目 |
|---|---|---|
| 召回依据 | 语义相近 | 标签 + 字面精确匹配 |
| 时间 | 通常无 | **每条消息带时间戳与精度** |
| 状态判断 | 弱（"准备买"和"已清仓"距离极近） | 强（靠时间线判断先后） |
| 数据形态 | 浮点数，人不可读 | 纯文本 SQLite，随时可迁移 |
| 幻觉来源 | 检索到"语义相关但事实上无关"的内容 | 检索不到就明说找不到 |

**没有指名的东西，不会被唤醒。** 这是设计目标，不是缺陷。

---

## 快速开始

需要 Python 3.11+，**零第三方依赖**。

```bat
run.cmd init
run.cmd import takeout D:\path\to\takeout-xxx.zip
run.cmd stats
run.cmd search 甲省
run.cmd verify
```

`run.cmd` 会自动找 Python；也可以用 `python -m pmem <命令>`。

### 推荐先 dry-run 看一眼

```bat
run.cmd import takeout D:\takeout.zip --dry-run
```

只打印清单（日期、轮数、附件数、首条内容），**不写数据库**。确认哪些不该进来，
再决定导入范围——比"先全导进来再删"安全得多。

---

## 命令

| 命令 | 作用 |
|---|---|
| `init` | 建库 |
| `import takeout <zip>` | 导入 Google Takeout（主数据源） |
| `import voyager <zip\|md>` | 导入 gemini-voyager 导出（补助手回复） |
| `search <关键词>` | 双索引检索 |
| `show <id>` | 看一条消息全文与附件 |
| `hot --hours 24` | 看热记忆窗口（最近 N 小时，整段注入用） |
| **`ask "<一句话>"`** | **单次问答，走完整链路（路由→检索→生成）** |
| **`chat`** | **交互式对话（`/quit` `/recall` `/stats`）** |
| **`log --last 20`** | **看路由日志：它为什么查/为什么不查** |
| **`task start\|log\|finish\|list\|run`** | **任务对象：登记、写日志、收尾、列出、用内置执行器跑一次** |
| **`context "<一句话>"`** | **算出该带什么上下文（给运行时用，只读、不生成）** |
| **`note "<一句话>"`** | **写一条消息，时间由 pmem 盖章** |
| **`tag run\|list\|approve\|reject`** | **打标：闭集词表 + 待审队列** |
| **`tag propose`** | **从真实消息里归纳候选词表（提议 + 合并，不写库）** |
| **`tag add <名字>`** | **把候选加进正式词表** |
| **`search --tag <名字>`** | **按已批准的标签检索** |
| **`review weekly`** | **每周复查：最近 N 天 vs 更早，找前后矛盾（只记录，不催改）** |
| **`review monthly`** | **每月复查：影子库里重新整理，与现有标签对比，差异记为漂移** |
| **`pending list\|answer\|propose\|apply\|reject\|log`** | **待裁决：看、回答；让系统提一条动作（不改数据）；确认后执行；看执行审计** |
| **`daily [--now] [--limit N]`** | **闲时整理：把转冷的会话切段+打标（正常会自动跑，这条给补跑用）** |
| **`serve [--once] [--interval N]`** | **常驻：每天 `[cold] at`（默认 03:30）自己整理一班；不需要系统计划任务** |
| **`profile export`** | **把用户状态导成人读的 Markdown（只读表，不反向写库）** |
| **`gaps`** | **列出导入缺口（有引用但包里没文件）** |
| **`attach <消息id> <文件>`** | **手工补一个缺失附件** |
| `stats` | 统计 |
| `export --format both` | 导出 jsonl + markdown |
| `purge --message <id>` | 彻底清除（不可恢复） |
| `verify` | 跑验收自检 |

检索选项：`--limit N`、`--json`、`--conversation <id>`。
`ask` 选项：`--offline`（强制离线）、`--recall`（强制检索）、`--json`。

---

## 路由与上下文组装

```
你发一句话
   ↓
路由规划（可查清单 + 模型判定 + 规则下限）→ {domain: work|casual, record, queries[]}
   ↓
work   ──→ 不注入闲聊热窗 + 按需检索 ─────────→ 固定五段组装 → 生成
casual ──→ 热窗（清醒段）+ 按需检索（标签+原文）→ 固定五段组装 → 生成
```

核心约束（都写进了代码）：

1. **工作域隔离**：`domain="work"` 时不注入闲聊热窗，只保留按需检索结果，避免日常闲聊污染工作任务。
2. **规则下限保护**：出现"上次/之前/记得"这类明确回溯信号时，若路由未给出查询词，代码补一条原文检索。
3. **材料只是参考**：拼进系统提示词的材料块明确标注"可能相关，也可能无关：需要就用，不需要就忽略"，不在代码里设证据门拦截生成。
4. **每次决策落 `routing_log`**：方便事后排查误查与漏查。

### 配置 API key

```toml
# secrets.toml（已在 .gitignore 中，不会进仓库）
[llm]
api_key = "sk-..."
```

或者设环境变量 `DEEPSEEK_API_KEY`。都没有时会自动降级成离线模式：
路由用规则、回复给一句说明，**链路照跑、照测，只是不生成**。

### 人设（决定它怎么说话）

把 `persona.example.md` 复制成 `persona.md` 再改，下一轮就生效：

```bat
copy persona.example.md persona.md
```

- `persona.md` **已 gitignore**：语气属于你这个人，不进仓库
- 想临时试别的腔调，`config.toml` 里写 `[chat] persona = "一句话"` 可覆盖文件
- 人设只管语气，**不能改记忆规则**（没有记录就说没有、引用过去要带时间）

默认（没有人设文件）是"客观、简洁、不说教"的朴素语气，偏冷静。

---

## 五段提示词组装

固定顺序（见 [`docs/REQUIREMENTS.md`](docs/REQUIREMENTS.md)）：
1. 基础口径（+ 可选 `persona.md`）
2. `【关于我】`（`profile.md` 逐字注入，无则整块省略）
3. `【最近这段对话】`（当前清醒段热窗；`domain=work` 时不注入）
4. `【相关历史】`（标签主路径 + 全文 FTS 兜底 + 时间衰减重排）
5. `【现在】`（本地时间与星期）→ 用户当前输入

---

## 数据从哪来

### Takeout（主源）

- 每条 prompt 有**服务端毫秒级时间戳**
- 100% 带对话 URL，可与 Voyager 精确 JOIN
- 附带你在 Gemini 里上传的**原始附件**

### Voyager（补充源）

补它缺的：助手回复、轮次结构、图片资产。

**已知坑**：`chat.md` 里的 `**Date**` 是**导出时刻**，不是对话时间；
JSON 里的图片是 `lh3.googleusercontent.com` 链接，会过期。两者都不能用。

---

## 时间精度：本项目的核心诚实性

每条消息都带 `time_precision`，取值：

| 值 | 含义 |
|---|---|
| `message` | 观测到的真实时间（Takeout） |
| `derived` | 从相邻消息推断（助手回复 → 取所回应的用户消息时间） |
| `conversation` | 只知道对话级时间 |
| `unknown` | 完全不知道 |

**规则：既然不知道，就不给时间。** `unknown` 的消息 `created_at` 为 NULL，
不参与时间衰减，也不会被伪装成某个具体时刻。

`pmem verify` 里有一条专门检查这件事（"时间精度不撒谎"）。

---

## 分层

```
raw 层（不可变）        conversations / messages / attachments
                        —— 只追加，人类可读，可整库迁移
derived 层（可重建）    tags / segments / segment_tags / entities / profile_facts / pending_resolutions
                        —— 换模型、换 prompt 后可全量重算
索引层                  messages_fts（external content，不重复存原文）
```

原始数据是唯一事实来源；任何派生产物都可以扔掉重来。

---

## 中文检索为什么不用 trigram

实测（SQLite 3.53.1）：`trigram` 分词器要求检索词 **≥ 3 个字符**，
而中文最常用的检索单位是两个字（键盘/天气/老板）——
`MATCH '"天气"'` 在 trigram 下返回 **0 条**。

所以本项目用**预分词索引列**：入库时在每个汉字间插空格，检索时用 phrase 查询
（`"天 气"`），连续 token 序列即原文连续子串，得到精确子串匹配。
实现集中在一个模块（`pmem/text.py`），代码库其他地方不需要知道它的存在。

---

## 已知限制

1. **Takeout 不含助手回复**（少数 Canvas 记录例外）。历史数据里助手侧基本缺失；
   要补就得逐场用 Voyager 导出。好消息是：事实类信息本来就只该从你自己说的话里抽。
2. **部分附件在 Takeout 里只有引用、没有文件**（多为 Gemini 生成的图片），
   这类图无法恢复。
3. **助手回复的时间是派生的**，标 `derived`，不是观测值。
4. `purge` 之后 FTS 里会留下一个不含任何词元的空行——检索不到，但不是物理删除那一行。
5. **冷检索排除热窗范围**：热记忆和冷检索共享同一个睡眠边界，滑出热窗才进冷检索，避免重复或漏掉。

---

### 开发工具

```bash
python tools/run_all.py        # 一条命令跑完全套验收（含断言条数校验，无密钥可跑）
python tools/smoke_http.py     # 用本地假模型验证 HTTP 链路，不花 token
python tools/mock_llm.py 8765  # 单独起假模型服务
```

---

## 隐私

- **数据只在本机**：对话、标签、附件都在本地 SQLite 与 `data/` 下，pmem 没有服务端，也不上传任何东西。
- **但材料会发给模型服务商**：`ask` / `chat` / `serve` 每轮会把【关于我】【最近这段对话】【相关历史】
  和当前输入一起发给你配置的 API（默认 DeepSeek）。想完全不出网就加 `--offline`，或者不配 key——
  链路照跑，只是不生成回复。
- `secrets.toml`、`persona.md`、`profile.md` 都在 `.gitignore` 里：密钥、语气、画像只属于你。
- 数据库如果落在 Git 工作树内，启动时会拒绝并提示——防止 `data/` 被误提交。
- 备份用 `VACUUM INTO` 做原子快照。直接拷 `.db` 可能拿到 WAL 还没合并的旧状态。
- 导出的 `jsonl` / `markdown` 和备份文件都是明文对话，别放到任何会被提交或同步的地方。

## License

MIT
