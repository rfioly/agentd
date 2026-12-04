"""消息列表裁剪。

只做纯截断，不做向量检索、不做摘要。理由：摘要需要再调一次模型，成本和
延迟都翻倍，而且会引入「模型改了上下文又改了回答」这类难复现的 bug。
截断是确定的、可测的、零成本的——先把确定性的做对，再谈花活。

截断只发生在 tool 消息上。system / user / assistant 的内容一律不动：
用户输入被悄悄剪掉，是最让人困惑的一类 bug。
"""

from __future__ import annotations

from .llm import Message

DEFAULT_MAX_CHARS = 2000
"""单条工具结果保留的字符数上限。"""


def trim_messages(
    messages: list[Message],
    max_chars: int = DEFAULT_MAX_CHARS,
) -> list[Message]:
    """返回一份新的消息列表，超长 tool 消息被截断。

    不修改入参：调用方可能还要用原始 messages 做日志或重放。
    """
    trimmed: list[Message] = []
    for msg in messages:
        if msg.role != "tool" or msg.content is None or len(msg.content) <= max_chars:
            trimmed.append(msg)
            continue
        total = len(msg.content)
        head = msg.content[:max_chars]
        trimmed.append(
            Message(
                role=msg.role,
                content=f"{head}…（已截断，共 {total} 字符）",
                tool_call_id=msg.tool_call_id,
            )
        )
    return trimmed


def trim_to_budget(
    messages: list[Message],
    max_total_chars: int,
    max_single_chars: int = DEFAULT_MAX_CHARS,
) -> list[Message]:
    """在单条上限之外再加一道总量闸门。

    从**最旧**的工具消息开始丢弃内容（保留消息壳，避免破坏 tool_call 与
    tool 消息的配对关系——OpenAI 接口会因为缺少配对直接 400）。

    保留 system 和最近一条 user 消息，其余按需清空。
    """
    result = trim_messages(messages, max_single_chars)
    total = sum(len(m.content or "") for m in result)
    if total <= max_total_chars:
        return result

    out = list(result)
    for idx, msg in enumerate(out):
        if total <= max_total_chars:
            break
        if msg.role != "tool" or not msg.content:
            continue
        total -= len(msg.content)
        out[idx] = Message(
            role="tool",
            content="（早期结果已因上下文预算被丢弃）",
            tool_call_id=msg.tool_call_id,
        )
    return out
