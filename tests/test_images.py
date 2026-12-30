import asyncio
import base64
from io import BytesIO

import httpx
import pytest
from PIL import Image
from app import images


def test_flux_response_and_watermark(monkeypatch):
    monkeypatch.setattr(images.settings, "image_generation_enabled", True)
    monkeypatch.setattr(images.settings, "cloudflare_account_id", "0"*32)
    monkeypatch.setattr(images.settings, "cloudflare_api_token", "test-only")
    b = BytesIO()
    Image.new("RGB", (32, 32), "green").save(b, format="PNG")
    encoded = base64.b64encode(b.getvalue()).decode()
    actual_client = httpx.AsyncClient
    def response(request):
        assert request.url.host == "api.cloudflare.com"
        assert request.url.path.endswith("/@cf/black-forest-labs/flux-1-schnell")
        assert request.headers["Authorization"] == "Bearer test-only"
        return httpx.Response(200, json={"success":True,"result":{"image":encoded}})
    monkeypatch.setattr(images.httpx,"AsyncClient",lambda **kw: actual_client(transport=httpx.MockTransport(response),**kw))
    clean, marked = asyncio.run(images.generate_image("cyber_cat", "cat"))
    assert clean != marked
    assert Image.open(BytesIO(clean)).size == (512,512)
    assert Image.open(BytesIO(marked)).size == (512,512)

def test_telegram_sticker_format():
    b = BytesIO()
    Image.new("RGBA", (512,512), (0,255,0,200)).save(b,format="PNG")
    webp = images.telegram_sticker(b.getvalue())
    with Image.open(BytesIO(webp)) as im:
        assert im.format=="WEBP"
        assert im.size==(512,512)
    assert len(webp)<=512*1024


def test_send_sticker_no_paid_broadcast(monkeypatch):
    from app import main
    monkeypatch.setattr(main.settings,"bot_token","test-bot")
    actual_client=httpx.AsyncClient
    def response(request):
        assert request.url.host=="api.telegram.org"
        assert request.url.path.endswith("/sendSticker")
        assert b'name="chat_id"' in request.content
        assert b"123" in request.content
        assert b'filename="aura.webp"' in request.content
        assert b"allow_paid_broadcast" not in request.content
        return httpx.Response(200,json={"ok":True,"result":{"message_id":1}})
    monkeypatch.setattr(main.httpx,"AsyncClient",lambda **kw: actual_client(transport=httpx.MockTransport(response),**kw))
    asyncio.run(main.send_sticker_to_chat(123,b"test-webp"))
