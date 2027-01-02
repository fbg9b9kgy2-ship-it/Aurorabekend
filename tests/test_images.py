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


def test_cutout_rectangular_artwork_preserves_subject_and_transparency():
    from PIL import ImageDraw
    image = Image.new("RGBA", (512, 320), (248, 246, 244, 255))
    ImageDraw.Draw(image).rectangle((110, 60, 401, 259), fill=(20, 90, 150, 255))
    raw = BytesIO()
    image.save(raw, format="PNG")
    clean, marked = images.prepare_sticker(raw.getvalue(), cutout=True)
    with Image.open(BytesIO(clean)) as out:
        assert out.size == (512, 512)
        assert out.getpixel((5, 100))[3] == 0
        assert out.getpixel((256, 256)) == (20, 90, 150, 255)
        assert out.getpixel((0, 0))[3] == 0
    with Image.open(BytesIO(marked)) as preview:
        assert preview.getpixel((5, 100))[3] == 0
    with Image.open(BytesIO(images.telegram_sticker(clean))) as exported:
        assert exported.getpixel((5, 100))[3] == 0


def test_cutout_preserves_native_alpha_and_ambiguous_perimeter():
    from PIL import ImageDraw
    art = Image.new("RGBA", (100, 100), (249, 249, 249, 255))
    art.putpixel((50, 50), (120, 40, 60, 127))
    assert images.remove_plain_background(art).tobytes() == art.tobytes()
    art = Image.new("RGBA", (100, 100), (249, 249, 249, 255))
    # Matching corners alone are insufficient evidence of a uniform background.
    draw = ImageDraw.Draw(art)
    draw.rectangle((5, 0, 94, 99), fill=(40, 90, 130, 255))
    assert images.remove_plain_background(art).tobytes() == art.tobytes()
    blank = Image.new("RGBA", (100, 100), (249, 249, 249, 255))
    assert images.remove_plain_background(blank).tobytes() == blank.tobytes()


def test_cutout_restores_antialiased_fringe_and_keeps_enclosed_pale_detail():
    from PIL import ImageDraw
    bg = (250, 250, 250, 255)
    fg = (20, 60, 100, 255)
    art = Image.new("RGBA", (100, 100), bg)
    draw = ImageDraw.Draw(art)
    draw.rectangle((24, 24, 75, 75), fill=(158, 174, 190, 255))
    draw.rectangle((25, 25, 74, 74), fill=fg)
    draw.rectangle((43, 43, 56, 56), fill=bg)
    out = images.remove_plain_background(art)
    assert out.getpixel((0, 0))[3] == 0
    assert out.getpixel((25, 50)) == fg
    assert out.getpixel((50, 50)) == bg
    r, g, b, a = out.getpixel((24, 50))
    # Only a candidate within the conservative 90-level fringe limit is softened.
    assert (r, g, b, a) == (158, 174, 190, 255)
    art.putpixel((24, 50), (181, 193, 205, 255))
    out = images.remove_plain_background(art)
    assert out.getpixel((24, 50))[:3] == fg[:3]
    assert 74 <= out.getpixel((24, 50))[3] <= 79
