"""
Tanishi Screenshot v2 — Fixed token overflow.

Previous version sent raw base64 in the tool response (~200K tokens).
This version saves to disk and sends a compressed analysis instead.
"""

import asyncio
import base64
import io
import math
import os
from datetime import datetime
from pathlib import Path

from tanishi.config.models import CLAUDE_DEFAULT
from tanishi.core import get_config
from tanishi.core.privacy import cloud_block_reason, ensure_cloud_allowed
from tanishi.tools.registry import ToolDefinition, ToolFailure

# The description's request, sized before the screen is captured: a 640-pixel-wide JPEG at quality 40 sent as
# base64 (the spend gate sizes the request text at about four bytes a token). Errs high, so a call the cap cannot
# take is refused here, before the capture, rather than after it.
VISION_REQUEST_TOKENS_BOUND = 32_000
VISION_MAX_TOKENS = 300


def _vision_model() -> str:
    return os.getenv("CLAUDE_MODEL", CLAUDE_DEFAULT)


async def _description_spend_refusal(question: str) -> str:
    """Why the paid description may not run ("" when it may), asked before anything is captured.

    The same spend check the call itself passes (`router.spend_allowed`; with the guard on the Warden decides and no
    answer is a deny), on an estimate that errs high. The call is still checked again, on its real size, when it is
    made (`paid_create`)."""
    from tanishi.substrate import router

    model = _vision_model()
    try:
        tokens_in = VISION_REQUEST_TOKENS_BOUND + router.estimate_tokens(question or "")
        estimate = router.estimate_cost(model, "", input_tokens=tokens_in, output_tokens=VISION_MAX_TOKENS)
    except (TypeError, ValueError):  # a broken price table is an unknown price, and that is refused
        estimate = math.nan
    try:
        allowed, why = await asyncio.to_thread(router.spend_allowed, estimate)
    except Exception as e:  # noqa: BLE001 - no answer is not permission
        allowed, why = False, f"spend check failed ({type(e).__name__}); treated as deny"
    return "" if allowed else str(why)


async def take_screenshot(question: str = "What's on my screen?") -> str:
    """
    Capture screenshot, save to disk, and analyze with Claude Vision.
    Returns TEXT description, not raw image data.

    Refuse first, capture after: every reason the description cannot run (privacy or offline mode, no API key, the
    spend check) is checked before the screen is grabbed, so a refused description leaves nothing captured or saved.
    """
    # The description is a cloud call. When privacy or offline mode forbids it, do not capture the screen at all.
    if reason := cloud_block_reason():
        return ToolFailure(f"Screen description runs on a cloud model, and {reason}. Nothing was captured.")
    try:
        from PIL import Image, ImageGrab
    except ImportError:
        return ToolFailure("Pillow not installed. Run: pip install Pillow")
    if not os.getenv("ANTHROPIC_API_KEY", "").strip():
        return ToolFailure("Screen description needs ANTHROPIC_API_KEY, which is not set. Nothing was captured.")
    if refusal := await _description_spend_refusal(question):
        return ToolFailure(f"Paid model call not allowed for the screen description ({refusal}). "
                           "Nothing was captured.")
    try:
        # Capture
        screenshot = ImageGrab.grab()

        # Resize AGGRESSIVELY — 640px wide max (keeps tokens under 50K)
        max_width = 640
        if screenshot.width > max_width:
            ratio = max_width / screenshot.width
            new_size = (max_width, int(screenshot.height * ratio))
            screenshot = screenshot.resize(new_size, Image.LANCZOS)

        # JPEG has no alpha channel; a capture can come back as RGBA (macOS does), which JPEG cannot store.
        if getattr(screenshot, "mode", "RGB") != "RGB":
            screenshot = screenshot.convert("RGB")

        # Save to disk, under TANISHI_HOME (a test or a second install never writes into the real ~/.tanishi)
        screenshots_dir = Path(get_config().tanishi_home) / "screenshots"
        screenshots_dir.mkdir(parents=True, exist_ok=True)
        filename = f"screen_{datetime.now().astimezone().strftime('%Y%m%d_%H%M%S_%f')}.jpg"
        save_path = screenshots_dir / filename
        screenshot.save(save_path, format="JPEG", quality=40, optimize=True)

        # Convert to base64 for Vision API (small enough now)
        buffer = io.BytesIO()
        screenshot.save(buffer, format="JPEG", quality=40, optimize=True)
        img_b64 = base64.b64encode(buffer.getvalue()).decode("utf-8")

        # Analyze with Claude Vision directly
        analysis = await _analyze_with_vision(img_b64, question)

        text = f"Screenshot saved to {save_path}\n\nAnalysis: {analysis}"
        return ToolFailure(text) if isinstance(analysis, ToolFailure) else text

    except Exception as e:
        return ToolFailure(f"Screenshot failed: {str(e)}")


async def _analyze_with_vision(img_b64: str, question: str) -> str:
    """Send compressed screenshot to Claude Vision."""
    try:
        ensure_cloud_allowed()
        import anthropic
        client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY", ""))

        from tanishi.core.spend_gate import paid_create

        response = await paid_create(  # F01: a paid call on the chat turn passes the spend gate
            client,
            model=_vision_model(),
            max_tokens=VISION_MAX_TOKENS,
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/jpeg",
                            "data": img_b64,
                        },
                    },
                    {"type": "text", "text": question},
                ],
            }],
        )
        return response.content[0].text

    except Exception as e:
        return ToolFailure(f"Vision analysis failed: {str(e)}")


def get_screenshot_tools() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name="take_screenshot",
            description="Capture a screenshot of the user's screen, save it, and describe what's visible. Returns a text description (not raw image). Use when user asks 'what's on my screen' or 'look at my screen'.",
            input_schema={
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "What to look for on the screen.",
                        "default": "What's on my screen?",
                    },
                },
                "required": [],
            },
            handler=take_screenshot,
            category="vision",
            risk_level="low",
        ),
    ]
