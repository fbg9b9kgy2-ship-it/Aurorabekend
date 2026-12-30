import base64
import io
import asyncio
import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps
from app.config import settings

PRESETS = {
    "cyber_cat": "cyberpunk neon sticker",
    "anime_boss": "expressive anime sticker",
    "crypto_gift": "glowing gift sticker",
}

def prepare_sticker(raw: bytes) -> tuple[bytes, bytes]:
    if len(raw) > 25 * 1024 * 1024:
        raise ValueError("Image too large")
    with Image.open(io.BytesIO(raw)) as im:
        if im.width * im.height > 20_000_000:
            raise ValueError("Image too large")
        art = ImageOps.contain(im.convert("RGBA"), (512, 512))
    canvas = Image.new("RGBA", (512, 512))
    canvas.alpha_composite(art, ((512-art.width)//2, (512-art.height)//2))
    clean = io.BytesIO()
    canvas.save(clean, format="PNG")
    # Bake the mark into the actual preview instead of a client-side overlay.
    preview = canvas.copy()
    draw = ImageDraw.Draw(preview)
    font = ImageFont.load_default(size=28)
    for y in (106, 240, 382):
        draw.rectangle((12, y, 500, y+38), fill=(0, 0, 0, 180))
        for x in (25, 195, 365):
            draw.text((x, y+2), "AURA", font=font, fill=(255,255,255,255))
    marked = io.BytesIO()
    preview.save(marked, format="PNG")
    return clean.getvalue(), marked.getvalue()

async def generate_image(preset, prompt):
    if not settings.image_generation_enabled or not settings.openai_api_key or not settings.image_model:
        raise RuntimeError("Image generation not configured")
    async with httpx.AsyncClient(timeout=120) as client:
        response = await client.post("https://api.openai.com/v1/images/generations",
            headers={"Authorization": "Bearer " + settings.openai_api_key},
            json={"model": settings.image_model,
                  "prompt": "Create a single original Telegram sticker on a transparent background. "
                            + PRESETS[preset] + ". Subject: " + prompt,
                  "size": "1024x1024", "quality": "low", "background": "transparent",
                  "output_format": "png", "n": 1})
        if not response.is_success:
            raise RuntimeError("Image provider error")
        raw = base64.b64decode(response.json()["data"][0]["b64_json"], validate=True)
    return await asyncio.to_thread(prepare_sticker, raw)
