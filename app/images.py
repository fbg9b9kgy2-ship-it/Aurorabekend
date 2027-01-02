import base64
import io
import asyncio
import logging
from collections import deque
import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps
from app.config import settings

PRESETS = {
    "custom": "original sticker, visually follow the user's description without imposing an art style",
    "cyber_cat": "cyberpunk neon sticker",
    "anime_boss": "expressive anime sticker",
    "crypto_gift": "glowing gift sticker",
    "cute_pet": "cute kawaii animal sticker",
    "meme": "expressive internet reaction meme sticker",
    "chibi": "cute chibi character sticker",
    "pixel": "retro pixel art sticker",
    "fantasy": "fantasy magical creature sticker",
    "emoji": "bold expressive emoji sticker",
    "retro": "retro cartoon sticker",
    "comic": "comic book pop art sticker",
    "minimal": "minimal flat vector sticker",
    "watercolor": "hand painted watercolor sticker, soft textured edges",
    "clay": "playful clay sculpture sticker",
    "graffiti": "vivid original street art graffiti sticker",
    "space": "original cosmic science fiction sticker",
    "food": "cute expressive food sticker",
    "sports": "dynamic sports themed sticker",
    "holiday": "festive celebration sticker",
    "romance": "romantic heart and emotion sticker",
    "nature": "nature inspired botanical sticker",
    "typography": "bold short original lettering sticker",
    "gaming": "original video game inspired icon sticker",
    "abstract": "abstract geometric colorful sticker",
    "music": "original musical expression sticker with generic notes",
    "work": "office and study reaction sticker",
    "travel": "travel and adventure sticker",

}

def remove_plain_background(art: Image.Image) -> Image.Image:
    """Bounded, conservative cutout for opaque artwork on a pale uniform backdrop.

    Preserve existing alpha, enclosed subject regions and ambiguous backgrounds.
    Estimate a single-pixel antialias fringe only when its RGB matches a blend
    of the backdrop and an adjacent, higher-contrast foreground pixel.
    """
    w, h = art.size
    if art.mode != "RGBA" or not (2 <= w <= 512 and 2 <= h <= 512):
        return art
    if art.getchannel("A").getextrema() != (255, 255):
        return art
    data = bytearray(art.tobytes())
    count = w * h
    corners = [0, w-1, (h-1)*w, count-1]

    def rgb(i):
        return tuple(data[i*4:i*4+3])

    def distance(a, b):
        return max(abs(x-y) for x, y in zip(a, b))

    base = next((rgb(i) for i in corners if min(rgb(i)) >= 210 and
                 max(rgb(i))-min(rgb(i)) <= 34 and
                 sum(distance(rgb(j), rgb(i)) <= 24 for j in corners) >= 3), None)
    if base is None:
        return art
    # Do not interpret matching corners alone as a plain background.
    xs = sorted({round((w-1)*i/31) for i in range(32)})
    ys = sorted({round((h-1)*i/31) for i in range(32)})
    samples = ({x for x in xs} | {(h-1)*w+x for x in xs} |
               {y*w for y in ys} | {y*w+w-1 for y in ys})
    if sum(distance(rgb(i), base) <= 26 for i in samples) < .75*len(samples):
        return art

    def neighbors(i):
        if i % w:
            yield i-1
        if i % w != w-1:
            yield i+1
        if i >= w:
            yield i-w
        if i < count-w:
            yield i+w

    seen = bytearray(count)
    removed = bytearray(count)
    queue = deque()

    def add(i):
        if not seen[i]:
            seen[i] = 1
            if distance(rgb(i), base) <= 22:
                queue.append(i)

    for x in range(w):
        add(x)
        add((h-1)*w+x)
    for y in range(h):
        add(y*w)
        add(y*w+w-1)
    total = 0
    fringe = set()
    while queue:
        i = queue.popleft()
        removed[i] = 1
        total += 1
        for j in neighbors(i):
            add(j)
            if distance(rgb(j), base) > 22:
                fringe.add(j)
    # Avoid erasing nearly blank artwork or an insignificant border.
    if not count*.03 <= total <= count*.88:
        return art

    out = bytearray(data)
    for i, is_background in enumerate(removed):
        if is_background:
            out[i*4:i*4+4] = b"\x00\x00\x00\x00"
    for i in fringe:
        c = rgb(i)
        if distance(c, base) > 90:
            continue
        candidates = [rgb(j) for j in neighbors(i)
                      if not removed[j] and j not in fringe]
        if not candidates:
            continue
        f = max(candidates, key=lambda p: distance(p, base))
        if distance(f, base) < 70:
            continue
        direction = [f[k]-base[k] for k in range(3)]
        norm = sum(d*d for d in direction)
        a = sum((c[k]-base[k])*direction[k] for k in range(3))/norm
        if not .12 <= a <= .90:
            continue
        if max(abs(c[k]-(base[k]+a*direction[k])) for k in range(3)) > 7:
            continue
        out[i*4:i*4+4] = bytes((*f, round(255*a)))
    return Image.frombytes("RGBA", art.size, bytes(out))


def sticker_instruction(preset, prompt):
    return ("Make ONE original expressive chat sticker. " + PRESETS[preset] +
        ". Single large centered subject; clean readable silhouette; full subject inside frame, "
        "generous margin all sides. Use a uniform pale off-white backdrop, no scenery or cast shadow. "
        "No frame, mockup, watermark, logo or unintended lettering. Preserve requested short lettering exactly if any. "
        "Subject and details: " + prompt)

def prepare_sticker(raw: bytes, cutout: bool=False) -> tuple[bytes, bytes]:
    if len(raw) > 25 * 1024 * 1024:
        raise ValueError("Image too large")
    with Image.open(io.BytesIO(raw), formats=["PNG","JPEG","WEBP"]) as im:
        if not (0 < im.width <= 8192 and 0 < im.height <= 8192) or im.width * im.height > 20_000_000 or getattr(im,"n_frames",1)!=1:
            raise ValueError("Image too large")
        art = ImageOps.contain(im.convert("RGBA"), (512, 512))
    if cutout:
        art = remove_plain_background(art)
    canvas = Image.new("RGBA", (512, 512))
    canvas.alpha_composite(art, ((512-art.width)//2, (512-art.height)//2))
    clean = io.BytesIO()
    canvas.save(clean, format="PNG", optimize=True)
    clean_png = clean.getvalue()
    return clean_png, watermark_png(clean_png)

def watermark_png(clean_png: bytes) -> bytes:
    """Apply the current visible mark to existing clean artwork, without generation."""
    with Image.open(io.BytesIO(clean_png), formats=["PNG"]) as source:
        if source.size != (512, 512):
            raise ValueError("Unexpected sticker size")
        preview = source.convert("RGBA")
    # Bake the mark into the actual preview instead of a client-side overlay.
    overlay = Image.new("RGBA", preview.size)
    draw = ImageDraw.Draw(overlay)
    font = ImageFont.load_default(size=32)
    label = "AURA VIBE"
    box = draw.textbbox((0, 0), label, font=font, stroke_width=1)
    x = 512 - 14 - box[2]
    y = 512 - 14 - box[3]
    draw.rounded_rectangle((x-9, y+box[1]-6, x+box[2]+8, y+box[3]+6),
                           radius=8, fill=(25,20,36,205))
    draw.text((x, y), label, font=font, fill=(255,255,255,245),
              stroke_width=1, stroke_fill=(0,0,0,190))
    preview = Image.alpha_composite(preview, overlay)
    marked = io.BytesIO()
    preview.save(marked, format="PNG", optimize=True)
    return marked.getvalue()

def sticker_thumbnail(raw: bytes) -> bytes:
    """Bounded in-memory preview; caller must enforce full-image access rules."""
    with Image.open(io.BytesIO(raw), formats=["PNG"]) as source:
        if source.format != "PNG" or source.size != (512,512) or getattr(source,"n_frames",1)!=1:
            raise ValueError("Invalid sticker")
        thumb = source.convert("RGBA").resize((128,128), Image.Resampling.LANCZOS)
    out=io.BytesIO()
    thumb.save(out,format="PNG",optimize=True)
    return out.getvalue()

async def generate_image(preset, prompt):
    if not settings.image_generation_enabled or not settings.cloudflare_account_id or not settings.cloudflare_api_token:
        raise RuntimeError("Image generation not configured")
    account = settings.cloudflare_account_id
    if len(account) != 32 or any(c not in "0123456789abcdef" for c in account):
        raise RuntimeError("Invalid Cloudflare account")
    url = f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/@cf/black-forest-labs/flux-1-schnell"
    async with httpx.AsyncClient(timeout=90, follow_redirects=False) as client:
        response = await client.post(url,
            headers={"Authorization": "Bearer " + settings.cloudflare_api_token},
            json={"prompt": sticker_instruction(preset, prompt),
                  "steps": 4})
        if not response.is_success:
            raise RuntimeError("Image provider error")
        result = response.json()
        if not result.get("success"):
            raise RuntimeError("Image provider error")
        encoded = result["result"]["image"]
        if len(encoded) > 34 * 1024 * 1024:
            raise ValueError("Image too large")
        raw = base64.b64decode(encoded, validate=True)
    return await asyncio.to_thread(prepare_sticker, raw, True)


async def generate_klein(preset, prompt):
    """One text-only FLUX.2 call; use the same bounded image budget as FLUX.1."""
    account = settings.cloudflare_account_id
    if not settings.image_generation_enabled or not settings.cloudflare_api_token or len(account)!=32 or any(c not in "0123456789abcdef" for c in account):
        raise RuntimeError("Image generation not configured")
    url = f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/@cf/black-forest-labs/flux-2-klein-4b"
    instruction = sticker_instruction(preset, prompt)
    async with httpx.AsyncClient(timeout=90, follow_redirects=False) as client:
        # files=(None, value) forces multipart even without an uploaded reference.
        response = await client.post(url, headers={"Authorization":"Bearer "+settings.cloudflare_api_token},
                      files={"prompt":(None,instruction),"width":(None,"512"),"height":(None,"512")})
        if not response.is_success:
            logging.getLogger("aura").warning("AURA_KLEIN_PROVIDER_ERROR status=%s",response.status_code)
            raise RuntimeError("Image provider error")
        result=response.json()
        if not result.get("success"):
            raise RuntimeError("Image provider error")
        encoded=result["result"]["image"]
        if len(encoded)>34*1024*1024:
            raise ValueError("Image too large")
        raw=base64.b64decode(encoded,validate=True)
    return await asyncio.to_thread(prepare_sticker,raw,True)

def telegram_sticker(png: bytes) -> bytes:
    """Encode an already-authorized preview or HD PNG as a Telegram static sticker."""
    with Image.open(io.BytesIO(png), formats=["PNG"]) as im:
        if im.size != (512, 512):
            raise ValueError("Unexpected sticker size")
        art = im.convert("RGBA")
    for quality in (90, 75, 60, 40):
        output = io.BytesIO()
        art.save(output, format="WEBP", quality=quality, method=4)
        if output.tell() <= 512 * 1024:
            return output.getvalue()
    raise ValueError("Sticker exceeds Telegram size limit")


CHARACTER_EMOTIONS = {
    "joy": ("Радость", "express joyful laughter with an exuberant happy expression"),
    "love": ("Любовь", "express affection and warmth, with a small heart gesture"),
    "anger": ("Злость", "express comic frustration, an annoyed face and expressive pose"),
    "sad": ("Грусть", "express gentle sadness, a downcast face and posture"),
    "surprise": ("Удивление", "express delighted surprise, wide eyes and surprised pose"),
    "sleep": ("Усталость", "express sleepy exhaustion, yawning and relaxed posture"),
    "win": ("Победа", "express celebration, confidence and a victorious pose"),
    "thanks": ("Спасибо", "express sincere gratitude, a friendly appreciative gesture"),
}

PHOTO_MODES = {
    "character": "Make one NEW reaction sticker of the SAME original character from the reference. Preserve facial identity, distinctive colors, silhouette, costume, art style and species. Change only expression and gesture to convey the specified emotion. Single centered character, clear silhouette, simple light background, no letters or logos. This is a variation, not a new character.",
    "enhance": "Improve clarity, lighting, colors and crisp details. Keep the identity, composition and subject recognizable.",
    "sticker": "Turn the reference into a single expressive sticker with a bold clean outline, centered subject and uniform pale off-white background with no cast shadow, clear margin. Keep distinctive features recognizable.",
    "cartoon": "Transform the reference into a playful original cartoon illustration while preserving the recognizable subject and pose.",
    "background": "Keep the main subject and replace the surrounding background with a uniform pale off-white color, no texture or shadow, keeping a clear subject silhouette.",
    "custom": "Edit the reference according to the requested changes, preserving parts that are not requested to change.",
}


def prepare_reference(encoded: str) -> bytes:
    """Accept only a bounded, non-empty PNG from the editor; strip metadata."""
    if len(encoded) > 1_480_000:
        raise ValueError("Image too large")
    raw = base64.b64decode(encoded, validate=True)
    if len(raw) > 1_100_000:
        raise ValueError("Image too large")
    with Image.open(io.BytesIO(raw), formats=["PNG"]) as source:
        if source.size != (512, 512) or getattr(source, "n_frames", 1) != 1:
            raise ValueError("Invalid editor image")
        art = source.convert("RGBA")
    if sum(art.getchannel("A").histogram()[1:]) < 20:
        raise ValueError("Empty editor image")
    # Provider requires reference images strictly smaller than 512x512.
    art = art.resize((480,480), Image.Resampling.LANCZOS)
    flat = Image.new("RGB", art.size, "white")
    flat.paste(art, mask=art.getchannel("A"))
    output = io.BytesIO()
    flat.save(output, format="JPEG", quality=92)
    return output.getvalue()


async def edit_image(reference: bytes, mode: str, prompt: str):
    if not settings.image_generation_enabled or not settings.image_edit_enabled or not settings.cloudflare_account_id or not settings.cloudflare_api_token:
        raise RuntimeError("Image editing not configured")
    account = settings.cloudflare_account_id
    if len(account) != 32 or any(c not in "0123456789abcdef" for c in account):
        raise RuntimeError("Invalid Cloudflare account")
    url = f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/@cf/black-forest-labs/flux-2-klein-4b"
    instruction = PHOTO_MODES[mode]
    if prompt:
        instruction += " Additional user request: " + prompt
    async with httpx.AsyncClient(timeout=90, follow_redirects=False) as client:
        # Force a single fixed 512px output, no additional model calls or retries.
        response = await client.post(url,
            headers={"Authorization": "Bearer " + settings.cloudflare_api_token},
            data={"prompt": instruction, "width": "512", "height": "512"},
            files={"input_image_0": ("reference.jpg", reference, "image/jpeg")})
        if not response.is_success:
            # Log only numeric status/error codes, not the request, image, prompt or secret.
            codes = []
            try:
                errors = response.json().get("errors", [])
                codes = [item.get("code") for item in errors[:5] if isinstance(item, dict) and type(item.get("code")) is int]
            except Exception:
                pass
            logging.getLogger("aura").warning("AURA_PHOTO_PROVIDER_ERROR status=%s codes=%s", response.status_code, codes)
            raise RuntimeError("Image provider error")
        result = response.json()
        if not result.get("success"):
            logging.getLogger("aura").warning("AURA_PHOTO_PROVIDER_ERROR status=%s invalid_result=true", response.status_code)
            raise RuntimeError("Image provider error")
        encoded = result["result"]["image"]
        if len(encoded) > 34 * 1024 * 1024:
            raise ValueError("Image too large")
        raw = base64.b64decode(encoded, validate=True)
    return await asyncio.to_thread(prepare_sticker, raw, mode in {"sticker","character","background"})
