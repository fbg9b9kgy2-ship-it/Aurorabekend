import asyncio
import io
import json
import shutil
import subprocess
import pytest
from PIL import Image,ImageDraw
from app.exports import whatsapp_webp, video_webm
from app.images import remove_plain_background,prepare_sticker
from app.admin import allowed_action

def drawing():
    art=Image.new("RGBA",(512,512),"white")
    ImageDraw.Draw(art).ellipse((105,105,407,407),fill="purple")
    return art

def test_cutout_conservative():
    art=drawing()
    out=remove_plain_background(art)
    assert out.getpixel((0,0))[3]==0
    assert out.getpixel((256,256))[3]==255
    solid=Image.new("RGBA",(512,512),"white")
    assert remove_plain_background(solid).tobytes()==solid.tobytes()
    b=io.BytesIO();art.save(b,format="PNG")
    clean,preview=prepare_sticker(b.getvalue(),True)
    assert clean!=preview

def test_whatsapp_webp():
    b=io.BytesIO();drawing().save(b,format="PNG")
    raw=whatsapp_webp(b.getvalue())
    assert len(raw)<=100000
    with Image.open(io.BytesIO(raw)) as im:
        assert im.format=="WEBP" and im.size==(512,512)

@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),reason="FFmpeg required")
def test_webm_profile(tmp_path):
    b=io.BytesIO();drawing().save(b,format="PNG")
    raw=asyncio.run(video_webm(b.getvalue(),"wiggle"))
    assert len(raw)<=256000
    p=tmp_path/"sticker.webm";p.write_bytes(raw)
    meta=json.loads(subprocess.check_output(["ffprobe","-v","error","-show_streams","-of","json",str(p)]))
    assert len(meta["streams"])==1
    s=meta["streams"][0]
    assert s["codec_name"]=="vp9" and s["width"]==s["height"]==512
    assert s["r_frame_rate"]=="12/1" and s["tags"]["alpha_mode"]=="1"

def test_ban_export():
    assert not allowed_action("full","GET","/api/assets/11111111-1111-4111-8111-111111111111/export")


def test_rejected_export_does_not_consume_shared_quota(monkeypatch):
    from uuid import UUID
    from fastapi import HTTPException
    from app import main
    calls=[]
    async def limiter(*args):
        calls.append(args[-1])
    async def missing(*args):
        raise HTTPException(404,"Asset not found")
    monkeypatch.setattr(main,"enforce_sliding_window",limiter)
    monkeypatch.setattr(main,"owned_image",missing)
    with pytest.raises(HTTPException) as err:
        asyncio.run(main.export_asset(UUID("11111111-1111-4111-8111-111111111111"),uid=123))
    assert err.value.status_code==404
    assert calls==["sticker-export"]


def test_default_style_follows_prompt():
    from app.images import sticker_instruction
    from app.main import GenerateRequest
    request=GenerateRequest(prompt="a watercolor dog",consent=True)
    assert request.preset_code=="custom"
    instruction=sticker_instruction(request.preset_code,request.prompt)
    assert "a watercolor dog" in instruction and "cyberpunk" not in instruction
