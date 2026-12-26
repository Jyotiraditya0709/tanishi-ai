"""
Tanishi Screenshot v2 — Fixed token overflow.

Previous version sent raw base64 in the tool response (~200K tokens).
This version saves to disk and sends a compressed analysis instead.
"""

import io
import os
import base64
from datetime import datetime
from pathlib import Path

from tanishi.config.models import CLAUDE_DEFAULT
from tanishi.core import get_config
from tanishi.core.privacy import cloud_block_reason, ensure_cloud_allowed
from tanishi.tools.registry import ToolDefinition, ToolFailure


async def take_screenshot(question: str = "What's on my screen?") -> str:
    """
    Capture screenshot, save to disk, and analyze with Claude Vision.
    Returns TEXT description, not raw image data.
    """
    # The description is a cloud call. When privacy or offline mode forbids it, do not capture the screen at all.
    if reason := cloud_block_reason():
        return ToolFailure(f"Screen description runs on a cloud model, and {reason}. Nothing was captured.")
    try:
        from PIL import ImageGrab, Image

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

    except ImportError:
        return ToolFailure("Pillow not installed. Run: pip install Pillow")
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
            model=os.getenv("CLAUDE_MODEL", CLAUDE_DEFAULT),
            max_tokens=300,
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
