"""Pulls the user-visible text out of a chat model's `content`.

`AIMessage`/`AIMessageChunk.content` is a plain string for most providers,
but some (e.g. AWS Bedrock gpt-oss) return a list of typed blocks that mixes
reasoning with the actual answer. Only the text is wanted: reasoning blocks
must never reach the user or a chat title.
"""

from typing import Any

# Block types that carry answer text. A block with no `type` but a `text`
# field is treated as text too (some providers omit the type).
_TEXT_BLOCK_TYPES = frozenset({"text", "output_text"})


def extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            text = block.get("text")
            if isinstance(text, str) and block.get("type", "text") in _TEXT_BLOCK_TYPES:
                parts.append(text)
    return "".join(parts)
