# 接入契约：宿主怎么接上 pmem

> 这一页给**写适配器的人**（或你自己）。现在缺什么看 `STATUS.md`；
> 为什么这么设计看 `DESIGN.md` 第 16 节。

## 一句话

宿主不要自己拼历史。它做两件事：

```
用户说了话  →  POST /context   → 把返回的 messages 原样交给模型
模型答完了  →  POST /note ×2   → 用户那条、助手那条，时间由 pmem 盖
```

宿主自己不记对话，`/context` 返回什么就喂什么。

## 四个端点

`pmem serve` 起了之后（默认 `http://127.0.0.1:8765`）：

| 方法 + 路径 | body | 返回 |
|---|---|---|
| `GET /health` | — | `{ok, version, pending, nightly_day, at}` |
| `POST /note` | `{text, role?, source?, session?, attach?}` | `{ok, note:{message_id, conversation_id, created_at}}` |
| `POST /context` | `{text, source?, session?, offline?}` | `{ok, context:{messages, domain, record, need_recall, keywords, retrieved, ...}}` |
| `POST /daily` | `{offline?, limit?}` | `{ok, daily:{processed, segments, tags, failed, pending}}` |

几条约定：

- **时间不接受传入**：`/note` 自己盖时间戳（这是铁律，见 `AGENTS.md` 第 1 节）。
- **`session` 决定会话归属**：同一 `(source, session)` 一直落在同一场会话里，跨天续聊不断开。
- **`attach`** 收图片/文件路径：`{"attach": ["C:\\path\\img.jpg"]}`，走 sha256 内容寻址。
- **失败不用 HTTP 500**：返回 `{ok:false, error:"..."}` + 400，宿主直接显示这句话就行。

## 最小示例（curl）

```bat
:: 1. 看看它活着吗
curl http://127.0.0.1:8765/health

:: 2. 记一条
curl -X POST http://127.0.0.1:8765/note -H "Content-Type: application/json" ^
     -d "{\"text\":\"今天去了丙市\",\"source\":\"wechat\",\"session\":\"wx-1\"}"

:: 3. 取上下文
curl -X POST http://127.0.0.1:8765/context -H "Content-Type: application/json" ^
     -d "{\"text\":\"上次说的那台设备\",\"offline\":true}"
```

## 最小示例（Python，照抄即可）

```python
from pmem_client import context, note

ctx = context("上次说的那台设备", source="wechat", session=wx_id)
messages = ctx["messages"]              # 直接喂给模型，不要自己加历史
reply = call_your_model(messages)

note("上次说的那台设备", role="user", source="wechat", session=wx_id)
note(reply, role="assistant", source="wechat", session=wx_id)
```

**最短的路**：`from pmem_client import respond`，然后 `respond(用户这句话, call_model)`。
它内部就是取上下文、喂模型、记两条；**不要**再往 messages 里拼宿主自己的历史。

`tools/pmem_client.py` 就是这几十行，可以直接 import，也可以当命令行用：

```bat
python tools\pmem_client.py note "今天去了丙市" --source wechat --session wx-1
```

## DSH 这边现在是什么状态

**没有可用的插件钩子**（2026-11-07 核对）：

- `@xmanrui/dsh-im` 只发 `session-pre-bind` / `session-unbind` 两个**生命周期**事件，
  没有"每条消息前后"的钩子；
- 它的 bundle 里能搜到 `contextEnhance`（上下文增强），但随包发布的 `docs/` 里没有这一页，
  配置项不确定，不敢照着写；
- 它能给每个机器人指定 **Agent Preset**（提示词层）——但那只是"劝模型记得调"，不是机制。

所以现状是：**门口通了，但还没有 DSH 侧的插件来敲这个门口。**

## 已经铺好的路：MCP（推荐先试这个）

`tools/pmem_mcp.py` 是一个 stdio MCP server，暴露四个工具：

| 工具 | 干什么 |
|---|---|
| `pmem_context` | 取这一轮该给模型的上下文（返回 messages，原样发） |
| `pmem_note` | 记一条消息 |
| `pmem_search` | 只查原文 |
| `pmem_daily` | 立刻整理一班 |

DSH 侧不要做成全局插件：MCP 插进 profile 会让**每个会话**都有记忆工具。
正确做法是声明一个**专用 Agent Preset**（`pmem-im` = 官方 standard + MCP 客户端），
再在 IM 机器人卡片上选它。做法见 `integrations/dsh-pmem/`：
先跑 `install_local.py`（它从 app.asar 现读 standard 预设、复制一份并挂上 MCP），
再在插件管理里 install_bundle，最后去机器人卡片选预设。

**注意边界**：MCP 给的是"模型可以调"，不是"每轮必定调"。想要后者只能改宿主做钩子。

## 两条可行的接法

| 接法 | 强度 | 做法 |
|---|---|---|
| **A. 自己写 DSH 插件**（正解） | 强 | 插件在"收到消息"时 `POST /context`，在"回复完成"时 `POST /note`×2。插件只做转发，不碰记忆逻辑 |
| **B. 在 Agent Preset 里写指令**（权宜） | 弱 | 预设里写"每轮先 `python tools\pmem_client.py context`…"；模型会忘，但比现在（完全不知道 pmem 存在）强 |

选 A 之前建议先确认 DSH 插件 API 里有没有"消息到达/回复完成"这类钩子；没有的话，
A 就只能退化成"给 agent 注册两个工具"，强度介于两者之间。

## 怎么确认真的接上了

1. `POST /note` 之后 `GET /health` 的 `pending` 没变（note 只记账，不整理）——正常
2. 库里消息数涨了：`python -m pmem stats`
3. 宿主那一轮模型的输入里，能看到 pmem 拼的 `messages`（而不是宿主自己的历史）
4. 睡一觉之后 `nightly_day` 变成当天的日期
