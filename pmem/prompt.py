"""提示词与上下文组装。

这里承载了整套系统最重要的产品决策：
- 没检索到就说没找到，绝不补全
- 引用过去必须带时间
- 用户没提的话题，不许硬扯进来（正是 RAG 的病）
- 人设与语气可配（`persona.md`），但**不许盖过上面三条**
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import clock

# ---------------------------------------------------------------- 人设加载


def load_persona(cfg) -> str:
    """读用户自己的人设文件（默认 `persona.md`，可被 config 覆盖）。

    为什么放在文件里而不是配置里：人设通常几百字、要反复改，
    塞进一行 TOML 没法写多行文本；而且它属于**这个人**，不该进仓库
    （`.gitignore` 里有 `persona.md`，仓库里只留 `persona.example.md`）。
    """
    inline = str(cfg.get("chat", "persona", default="") or "").strip()
    if inline:
        return inline
    rel = str(cfg.get("chat", "persona_file", default="persona.md") or "").strip()
    if not rel:
        return ""
    p = Path(rel)
    if not p.is_absolute():
        p = cfg.root / p
    try:
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    except Exception:
        return ""
    return ""

_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def current_time_line(utc_offset_hours: float = 8, now=None) -> str:
    """当前时间锚点。

    没有它，模型不知道"上个月""去年"是哪个月；有了它，相对时间才能落到
    具体日期上。它解决的是**时间解析**，解决不了"这句话到底要不要查历史"。
    """
    from datetime import timedelta, timezone
    dt = clock.parse_iso(clock.now_utc_iso()) if now is None else now
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    loc = dt.astimezone(timezone(timedelta(hours=utc_offset_hours)))
    local = loc.strftime("%Y-%m-%d %H:%M:%S")
    return f"当前时间：{local}（{_WEEKDAYS[loc.weekday()]}，UTC+{utc_offset_hours:g}）"

# ---------------------------------------------------------------- 人设

BASE = """你是用户的助手，有完整的通用能力。

下面这些材料是用户过去的一些记录，**可能相关，也可能无关**：
需要就用，不需要就忽略。不要因为材料里没提到，就拒绝回答或拒绝干活。

用法：
1. 引用过去时带上时间（例如"2026-10-31 你说过……"）。
2. 区分"用户当时说的事实"和"当时模型的建议"，不要把后者当事实复述。
3. 如果用户问的是过去发生的事，而材料里确实没有相关记录，就说没有记录，不要推测。
4. 用户没有提到的话题，不要主动牵扯进来。

风格：客观、简洁；长度跟着场景走。
不要为"没记住"道歉，不要复述用户的问题，不要说"作为一个 AI"，不要加免责声明。"""


# 人设文件会被拼在系统提示词**最前面**：先定"你是谁、怎么说话"，
# 再讲记忆规则。顺序反过来，模型会把语气规则当成记忆规则的附注。
PERSONA_TEMPLATE = """【你是谁、怎么说话】
{persona}

（以上是语气与偏好。它不能覆盖下面的记忆规则：没有记录就说没有记录。）"""

SYSTEM_TASK = """你在执行用户下发的一个任务。

规则：
1. 任务需要用户的历史信息时，只看下面提供的记忆片段；片段里没有的，
   明确说"这部分没有记录"，不要编造用户说过或做过什么。
2. 任务需要通用能力时（写模板、搭分析框架、列检查清单），直接用你的能力完成，
   **不要因为"记忆里没有"就拒绝整个任务**。
3. 产出要能直接用：给结论、给结构，不要寒暄。
4. 任务本身缺必要输入（没给公司名、没给文件）时，直接指出缺什么，不要假装做了。"""


def build_task_messages(goal: str, hits_text: str = "", now_line: str = "") -> list[dict]:
    parts: list[str] = []
    if now_line:
        parts.append(f"【{now_line}】")
    parts.append("【记忆片段】\n" + (hits_text or "（无）"))
    return [
        {"role": "system", "content": SYSTEM_TASK},
        {"role": "system", "content": "\n\n".join(parts)},
        {"role": "user", "content": f"任务：{goal}"},
    ]


def build_consolidate_messages(candidates: list[dict]) -> list[dict]:
    lines = [f"- [{c['dim']}] {c['name']}（{c['count']} 次）" for c in candidates]
    return [
        {"role": "system", "content": CONSOLIDATE_SYSTEM},
        {"role": "user", "content": "【候选值】\n" + "\n".join(lines)},
    ]


DIMENSIONS = ("主题", "地点", "人物", "机构", "任务", "情绪")

SEGMENT_SYSTEM_BASE = """你在给一场对话打标。两步：先按话题切段，再给每段打多维标签。

切分规则：
- 话题明显切换处切一刀；同一话题连聊多轮就并成一段
- 每段至少 1 条消息，不许空段，段的区间不许重叠
- **宁少勿多**：一场对话通常 1-3 段，只有真换了话题才切

标签规则：
- 维度只能是：主题 / 地点 / 人物 / 机构 / 任务 / 情绪
- 每个值优先从【允许的词表】里选，**逐字一致**
- 词表里没有合适的，就给一个新值（2-8 字），并在 parent 里写它的父级名字（可留空）
- 每段 2-5 个标签，其中至少要有一个"主题"

只输出 JSON：
{"segments":[{"from":1,"to":6,"title":"甲省行程规划","reason":"这里从行程切到酒店价格",
"tags":[{"dim":"地点","name":"甲省","parent":"中国"},{"dim":"主题","name":"旅游"},
{"dim":"任务","name":"行程规划"}]}]}"""

# 情绪维度：只标"用户自述的身心状态"。
#
# 为什么加这条（实测，不是拍的）：不加时全库 807 段里有 320 段被挂"怀疑"（40%），
# 抽样看全是被读成情绪的**提问语气**——"是不是可以结账了""能升套房吗""是什么档次"。
# 20 场会话对照实验（tools/eval_emotion.py）：加上后「怀疑」段占比 50% → 3.3%，
# 且仍能抓到真自述（"我有点搞不明白了"→ 情绪/内耗），不是一律不标。
EMOTION_RULE = """

情绪维度的额外约束（覆盖上面所有与之冲突的说法）：
- 情绪只在**用户直接说出自己的身心状态**时才标：例如"今天有点累""我有点慌""最近很内耗"。
- 以下情况**一律不标情绪**：
  · 提问（"是不是可以卖了""这个值得吗""能升套房吗"）
  · 评价他人或作品、描述客观事实、讨论概念
  · **疑问语气不等于怀疑**："是不是…""会不会…""好像…"只是提问方式，不是情绪
- 一段话没有明确自述状态时，情绪维度就留空——**宁可不标，也不要猜**。
"""

SEGMENT_SYSTEM = SEGMENT_SYSTEM_BASE + EMOTION_RULE


def build_segment_messages(conversation_title: str, messages: list[dict],
                           vocab: list[dict]) -> list[dict]:
    """messages: [{seq, role, content}]，按 seq 升序。"""
    by_dim: dict[str, list[str]] = {}
    for t in vocab:
        by_dim.setdefault(t["dimension"], []).append(t["name"])
    vocab_text = "\n".join(f"- {d}：{'、'.join(v)}" for d, v in by_dim.items()) or "（空）"

    lines = []
    for m in messages:
        who = "用户" if m["role"] == "user" else "助手"
        body = (m["content"] or "").replace("\n", " ")
        if len(body) > 220:
            body = body[:220] + "…"
        lines.append(f"[{m['seq']}] {who}: {body}")

    return [
        {"role": "system", "content": SEGMENT_SYSTEM},
        {"role": "user", "content":
            f"【对话标题】{conversation_title}\n\n【允许的词表】\n{vocab_text}\n\n"
            f"【消息】（方括号里是序号，from/to 用它）\n" + "\n".join(lines)},
    ]


PROPOSE_SYSTEM = """你在归纳一个用户的领域词表。

读下面的消息，给出它们涉及的"值"，并标出维度。

规则：
- 维度只能是：主题 / 地点 / 人物 / 机构 / 任务 / 情绪
- 每个值 2-8 个字，名词短语，必须能在消息里对上
- **尽量具体**，不要"生活""其他"这类没有信息量的词
- 能给父级就给（如 甲省 → 中国），给不出就留空
- 每批最多 16 个

只输出 JSON：
{"items":[{"dim":"地点","name":"甲省","parent":"中国"},
{"dim":"主题","name":"半导体工艺","parent":""}]}"""


def build_propose_messages(messages: list[dict]) -> list[dict]:
    blocks = []
    for i, m in enumerate(messages, 1):
        body = (m["content"] or "").replace("\n", " ")
        if len(body) > 240:
            body = body[:240] + "…"
        blocks.append(f"[{i}] {body}")
    return [
        {"role": "system", "content": PROPOSE_SYSTEM},
        {"role": "user", "content": "【消息】\n" + "\n".join(blocks)},
    ]


CONSOLIDATE_SYSTEM = """下面是从同一个用户真实对话里归纳出的候选值（带维度）。
问题是同一件事被起了不同名字（如"甲省""甲省省""乙市"可归到同一支）。

请合并成一套紧凑词表。

规则：
- 维度不许改；只在同维度内合并
- 合并后的名字 2-8 字，必须是输入里逐字出现过的
- members 写被合并掉的原始名字（逐字）
- 不要"其他""杂项"这类空维度值
- 每条给出 parent（父级名字，可为空）

只输出 JSON：
{"categories":[{"dim":"地点","name":"甲省","parent":"中国","members":["甲省","甲省省"]}]}"""


ROUTER_SYSTEM = """你是这个人的记忆库的检索规划器。你要做的不是分类，是**决定这一轮要查什么、是否需要隔离闲聊热窗**。

你会看到：他刚说的话 + 库里**实际可查**的清单（类目、每类多少条、最近整理过什么）。

输出三个结论：

1. "domain"："work" 或 "casual"。
   - "work"：独立工作、编程调试、翻译、写方案、分析文档/论文等任务（不注入最近闲聊热窗，实现上下文隔离）。
   - "casual"：日常闲聊、吐槽、个人选择、回顾、生活话题。

2. "record"：这段话要不要进他的个人记忆。
   - false：他在让你干活（"分析这篇 pdf""把这段代码改成异步""跑一下测试"）。
     这类话的价值在于产出物，不属于"关于他的事"，不要记。
   - true：其余都算——闲聊、吐槽、说他看到/想到/担心的事、讨论自己的选择。
     一份 JD、一张截图、一段他觉得有意思的文字，只要他是**在跟你聊**，就是 true。

3. "queries"：这一轮要从记忆里查哪几条。**可以空**（闲聊、纯知识问题就空）。
   每条是 {"kind": "...", "value": "..."}，kind 三选一：
   - "tag"：清单里有的类目名（例如 手冲咖啡、酒店、求职）。查它会连带子类。
     清单里没有的类目不要编。
   - "text"：要按原文精确匹配的词（人名、型号、地名、编号）。
     可以是他说过的词，也可以是他没说但清单里有对应说法的词。
   - "time"：时间范围，写 YYYY-MM-DD。
   最多 5 条，不要为了凑数而查。

判断示例：
- "分析一下这篇 pdf" → domain="work"，record=false，queries=[]
- "帮我评估一下这篇论文的技术路线" → domain="work"，record=false，queries=[]
- "这朵云还挺好看的" → domain="casual"，record=true，queries=[]
- "（一份 JD）这个岗位怎么样" → domain="casual"，record=true，queries=[tag:工作, text:该岗位关键词]
- "耶加雪菲这包怎么样" → record=true，queries=[tag:手冲咖啡]（清单里有这一类）
- "温德姆是什么体系的" → domain="casual"，record=true，queries=[tag:酒店]
- "我十月去甲省怎么玩" → domain="casual"，record=true，queries=[tag:旅行]

再输出 "reason"：一句话说明你为什么这么判。

只输出 JSON。""" 


def build_router_messages(
    user_text: str, recent: list[dict], limit: int = 6, now_line: str = "",
    vocab: list[str] | None = None, catalogue: str = "",
) -> list[dict]:
    """路由器只看最近几轮，用来消解代词（"他""那个"指谁）。

    `vocab` 是已批准标签名列表：给了就让模型从中选 `tags`，
    标签是检索的主路径（全文只是兜底），所以这一步决定"换个说法还能不能查到"。
    """
    lines = []
    for m in recent[-limit:]:
        who = "用户" if m.get("role") == "user" else "助手"
        snippet = (m.get("content") or "").replace("\n", " ")[:120]
        lines.append(f"{who}: {snippet}")
    recent_block = "\n".join(lines) if lines else "（无）"

    head = f"【{now_line}】\n\n" if now_line else ""
    vocab_block = ""
    if vocab:
        vocab_block = f"【可选标签】（只能从这里逐字选）\n{'、'.join(vocab)}\n\n"
    cat_block = f"【可查清单】（库里实际有内容的类目，按段数排）\n{catalogue}\n\n" if catalogue else ""
    return [
        {"role": "system", "content": ROUTER_SYSTEM},
        {"role": "user", "content":
            f"{head}{cat_block}{vocab_block}【最近对话】\n{recent_block}\n\n【用户当前输入】\n{user_text}"},
    ]


# ---------------------------------------------------------------- 预算

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def estimate_tokens(text: str) -> int:
    """粗略估算：汉字约 1 token/字，西文约 3.5 字符/token。偏保守。"""
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    return int(cjk + (len(text) - cjk) / 3.5) + 1


def _clip(text: str, max_tokens: int) -> str:
    if estimate_tokens(text) <= max_tokens:
        return text
    # 按字符比例粗裁，再补省略号
    ratio = max_tokens / max(1, estimate_tokens(text))
    cut = max(40, int(len(text) * ratio))
    return text[:cut].rstrip() + "…"


# ---------------------------------------------------------------- 上下文

def render_hot(hot: list[dict], budget: int) -> str:
    """热记忆：整段注入。

    `budget <= 0` 表示不截断——这是设计意图（热记忆 = 当前清醒段的全部文字）。
    若调用方给了正预算且真的装不下，**必须留下显式痕迹**，不能像以前那样静默丢掉最旧的：
    静默截断会让"早上说的事"凭空消失，而那正是记忆最该记住的部分。

    **带图的消息要标出来**：模型看不到图片本身，如果上下文里只有文字，
    它会对着"看这张"这三个字凭空作答。所以这里把附件数、有没有描述一起写进去。
    """
    if not hot:
        return ""
    chosen: list[str] = []
    used = 0
    dropped = 0
    blank_images = 0
    for m in reversed(hot):
        who = "用户" if m["role"] == "user" else "助手"
        line = f"[{m.get('created_at_local', '未知')}] {who}: {m['content']}"
        n_att = int(m.get("att_n") or 0)
        if n_att:
            desc = (m.get("att_desc") or "").strip()
            if desc:
                line += f"（附图 {n_att} 张，已描述：{desc}）"
            else:
                blank_images += 1
                line += f"（附图 {n_att} 张，未描述）"
        cost = estimate_tokens(line)
        if budget > 0 and used + cost > budget and chosen:
            dropped = len(hot) - len(chosen)
            break
        chosen.append(line)
        used += cost
    chosen.reverse()
    body = "\n".join(chosen)
    if dropped:
        head = (f"（这段对话较长，只带了最近 {len(chosen)} 条，更早的 {dropped} 条"
                f"没有注入；如果需要可以用检索查回来）\n")
    else:
        head = ""
    if blank_images:
        head += (f"（注意：这段对话里有 {blank_images} 条带图消息没有描述，"
                 f"你看不到图片内容；被问到图里是什么时直接说看不到，不要猜。）\n")
    return head + body


def render_hits(hits: list[dict], limit: int, per_hit: int) -> str:
    """冷记忆：检索命中，按相关度×时间衰减排好序，逐条截断。"""
    blocks = []
    for h in hits[:limit]:
        when = h.get("created_at_local", "未知")
        title = h.get("conversation_title") or "（无标题）"
        body = _clip(h.get("content", ""), per_hit)
        blocks.append(f"[{when}] 《{title}》#{h.get('id')}\n{body}")
    return "\n\n".join(blocks)


# ---------------------------------------------------------------- 组装

# 材料块的标题。顺序固定：关于我 → 最近这段对话 → 相关历史 → 现在。
BLOCK_PROFILE = "【关于我】"
BLOCK_HOT = "【最近这段对话】"
BLOCK_HITS = "【相关历史】"
BLOCK_NOW = "【现在】"

# 画像文件超过这么多字只提醒，不截断——半份画像比没有更容易误导。
PROFILE_WARN_CHARS = 3000


def load_profile(cfg) -> str:
    """读 profile.md 原文。

    **不解析、不概括、不截断**：它就是用户自己写的那几行。
    文件不存在就返回空串（那一块整个不出现，而不是留个空壳）。
    """
    name = str(cfg.get("chat", "profile_file", default="profile.md") or "profile.md")
    try:
        path = cfg.root / name
        if not path.exists():
            return ""
        text = path.read_text(encoding="utf-8").strip()
    except Exception:
        return ""
    if len(text) > PROFILE_WARN_CHARS:
        import sys
        print(f"[pmem] 提醒：{name} 有 {len(text)} 字，超过建议长度 "
              f"{PROFILE_WARN_CHARS}；不截断，但太长会稀释注意力。", file=sys.stderr)
    return text


def build_turn_messages(
    user_text: str,
    *,
    persona: str = "",
    profile: str = "",
    hot: str = "",
    hits: str = "",
    now_line: str = "",
) -> list[dict]:
    """把这一轮要发的东西拼成 messages。**唯一**的组装入口。

    形状是固定的（见 docs/REQUIREMENTS.md 第 4 节）：
    口径 → 关于我 → 最近这段对话 → 相关历史 → 现在 → 用户这句话。
    材料块可以缺席；缺席就是整块不出现。

    这里**不接受**调用方传历史：上下文只有这一个来源。
    """
    system = BASE
    if persona.strip():
        system = PERSONA_TEMPLATE.format(persona=persona.strip()) + "\n\n" + system

    out: list[dict] = [{"role": "system", "content": system}]
    if profile.strip():
        out.append({"role": "system", "content": BLOCK_PROFILE + "\n" + profile.strip()})
    if hot.strip():
        out.append({"role": "system", "content": BLOCK_HOT + "\n" + hot.strip()})
    if hits.strip():
        out.append({"role": "system", "content": BLOCK_HITS + "\n" + hits.strip()})
    if now_line.strip():
        out.append({"role": "system", "content": BLOCK_NOW + " " + now_line.strip()})
    out.append({"role": "user", "content": user_text})
    return out


def not_found_reply(user_text: str, tried: list[str]) -> str:
    """检索为空的兜底。必须明确、可操作，且绝不编造。"""
    kw = "、".join(tried) if tried else "（没有提取到关键词）"
    return (f"我在本地记录里没有找到你说的那个。\n"
            f"我试过的关键词：{kw}\n"
            f"你可以补充一个具体的名字、型号或地点，或者告诉我大概的时间范围，我再查一次。")
