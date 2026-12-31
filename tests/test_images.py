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


def test_photo_reference_validation_and_multipart(monkeypatch):
    monkeypatch.setattr(images.settings,"image_generation_enabled",True)
    monkeypatch.setattr(images.settings,"image_edit_enabled",True)
    monkeypatch.setattr(images.settings,"cloudflare_account_id","0"*32)
    monkeypatch.setattr(images.settings,"cloudflare_api_token","test-only")
    b=BytesIO()
    Image.new("RGBA",(512,512),(30,150,50,255)).save(b,format="PNG")
    source=b.getvalue()
    ref=images.prepare_reference(base64.b64encode(source).decode())
    with Image.open(BytesIO(ref)) as im:
        assert im.format=="JPEG" and im.size==(480,480)
    b=BytesIO()
    Image.new("RGBA",(512,512)).save(b,format="PNG")
    with pytest.raises(ValueError):
        images.prepare_reference(base64.b64encode(b.getvalue()).decode())
    with pytest.raises(Exception):
        images.prepare_reference("!!!")
    actual_client=httpx.AsyncClient
    def response(request):
        assert request.url.host=="api.cloudflare.com"
        assert request.url.path.endswith("/@cf/black-forest-labs/flux-2-klein-4b")
        assert request.headers["Authorization"]=="Bearer test-only"
        assert request.headers["Content-Type"].startswith("multipart/form-data;")
        assert b'name="input_image_0"; filename="reference.jpg"' in request.content
        assert ref in request.content
        assert b'name="width"' in request.content and b'name="height"' in request.content
        assert b"512" in request.content and b"purple background" in request.content
        return httpx.Response(200,json={"success":True,"result":{"image":base64.b64encode(source).decode()}})
    monkeypatch.setattr(images.httpx,"AsyncClient",lambda **kw: actual_client(transport=httpx.MockTransport(response),**kw))
    clean,marked=asyncio.run(images.edit_image(ref,"custom","purple background"))
    assert clean!=marked
    assert Image.open(BytesIO(marked)).size==(512,512)

def test_klein_text_multipart_and_single_call(monkeypatch):
    monkeypatch.setattr(images.settings,"image_generation_enabled",True)
    monkeypatch.setattr(images.settings,"cloudflare_account_id","0"*32)
    monkeypatch.setattr(images.settings,"cloudflare_api_token","test-only")
    b=BytesIO()
    Image.new("RGB",(32,32),"purple").save(b,format="PNG")
    actual_client=httpx.AsyncClient
    calls=[]
    def response(request):
        calls.append(request)
        assert request.url.path.endswith("/@cf/black-forest-labs/flux-2-klein-4b")
        assert request.headers["Content-Type"].startswith("multipart/form-data;")
        assert b'name="prompt"' in request.content and b"cosmic goat" in request.content
        assert b'name="width"' in request.content and b'name="height"' in request.content
        assert b"512" in request.content and b"input_image_0" not in request.content
        return httpx.Response(200,json={"success":True,"result":{"image":base64.b64encode(b.getvalue()).decode()}})
    monkeypatch.setattr(images.httpx,"AsyncClient",lambda **kw:actual_client(transport=httpx.MockTransport(response),**kw))
    clean,marked=asyncio.run(images.generate_klein("space","cosmic goat"))
    assert len(calls)==1 and clean!=marked
    assert Image.open(BytesIO(marked)).size==(512,512)
