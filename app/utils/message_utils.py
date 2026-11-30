"""
用户消息清洗工具

前端发送消息时会把「引用笔记卡片」「PPT 模板」等结构化块拼接在用户问题之后
（格式见 front/src/hooks/useChatComposer.ts），后端原样入库。这些块是给 Agent
读的上下文，不是用户的问题本身——直接拿整条消息做意图判定会被卡片正文带偏：

实测：用户问「请总结提炼这篇笔记的要点」（12 字），引用的笔记正文第 4516 字符处
有「步骤」二字，命中 config/agent.yaml 的 rule_complex_keywords（"步骤"），于是
被判为复杂查询走 Plan-Execute，最终回答受 synthesize 阶段截断限制只剩开头一段。

extract_user_intent() 剥离这些结构化块，只留用户自己输入的文字，供意图分类等
「按用户真实意图判断」的场景使用；检索/RAG 与 Agent 执行仍应使用完整消息。
"""

import re

# 引用块起始标记：新卡片格式与旧格式共用此前缀（与前端 noteReferenceParser.ts 保持一致）
_CARD_MARKER = "以下是用户引用的笔记"

# 结构化块（标记块可能出现在消息任意位置，一律剔除）
_STRUCTURED_BLOCK_RES = (
    re.compile(r"<referenced_notes>.*?</referenced_notes>", re.DOTALL),
    re.compile(r"<ppt_template>.*?</ppt_template>", re.DOTALL),
)


def extract_user_intent(message: str) -> str:
    """
    提取用户真实输入的文字（剥离引用卡片 / 模板等前端拼接块）

    剥离规则：
    1. 命中「以下是用户引用的笔记」标记 → 连同其前的分隔线（---）整段丢弃
       （引用块由前端拼在消息末尾，标记之后再无用户输入）；
    2. 残余的 <referenced_notes> / <ppt_template> 块单独剔除。

    Args:
        message: 入库的完整用户消息

    Returns:
        用户原始问题；未识别到引用块时返回 strip 后的原文
        （用户只发了引用卡片没写问题时返回空串，由调用方决定回退策略）
    """
    text = message

    idx = text.find(_CARD_MARKER)
    if idx != -1:
        head = text[:idx]
        # 标记前一行是分隔线（---），一并去掉，避免残留影响短消息判定
        sep = head.rfind("---")
        if sep != -1:
            head = head[:sep]
        text = head

    for pattern in _STRUCTURED_BLOCK_RES:
        text = pattern.sub("", text)

    return text.strip()
