import os

from tanishi.config.models import CLAUDE_DEFAULT
from tanishi.core.privacy import cloud_block_reason
from tanishi.tools.registry import ToolFailure


async def summarize_clipboard() -> str:
    if reason := cloud_block_reason():
        return ToolFailure(f"The clipboard summary uses a cloud model, and {reason}.")

    try:
        import pyperclip
    except Exception:
        return ToolFailure("pyperclip is not installed; cannot read clipboard.")

    text = (pyperclip.paste() or "").strip()
    if not text:
        return "Clipboard is empty."

    prompt = (
        "Summarize this clipboard content into concise bullet points.\n"
        "Keep it actionable and short.\n\n"
        f"Clipboard:\n{text[:12000]}"
    )

    try:
        import anthropic

        api_key = os.getenv("ANTHROPIC_API_KEY", "")
        if not api_key:
            return ToolFailure("ANTHROPIC_API_KEY not set; cannot summarize clipboard.")
        client = anthropic.Anthropic(api_key=api_key)
        from tanishi.core.spend_gate import paid_create

        msg = await paid_create(  # F01: a paid call on the chat turn passes the spend gate
            client,
            model=os.getenv("CLAUDE_MODEL", CLAUDE_DEFAULT),
            max_tokens=500,
            messages=[{"role": "user", "content": prompt}],
        )
        return msg.content[0].text.strip()
    except Exception as e:
        return ToolFailure(f"Clipboard summarize failed: {e}")
