"""Bounded static WhatsApp and looping Telegram video exports of authorized PNGs."""
import asyncio
import io
import math
import shutil
from PIL import Image

EFFECTS = ("pulse", "float", "wiggle")
FPS = 12
FRAMES = 24

def video_available():
    return bool(shutil.which("ffmpeg"))

def whatsapp_webp(raw: bytes) -> bytes:
    with Image.open(io.BytesIO(raw), formats=["PNG"]) as im:
        if im.size != (512,512):
            raise ValueError("Invalid sticker size")
        art = im.convert("RGBA")
    for quality in (85,65,45,30,15,5):
        out=io.BytesIO()
        art.save(out,format="WEBP",quality=quality,method=4)
        if out.tell()<=100_000:
            return out.getvalue()
    raise ValueError("Sticker too detailed for WhatsApp")

def frames(raw: bytes, effect: str) -> bytes:
    if effect not in EFFECTS:
        raise ValueError("Unknown effect")
    with Image.open(io.BytesIO(raw), formats=["PNG"]) as im:
        if im.size!=(512,512):
            raise ValueError("Invalid sticker size")
        art=im.convert("RGBA")
    # Keep the entire authorized image, including its baked watermark.
    art=art.resize((442,442),Image.Resampling.LANCZOS)
    result=bytearray()
    for i in range(FRAMES):
        angle=2*math.pi*i/FRAMES
        if effect=="pulse":
            size=round(442*(.95+.05*math.cos(angle)))
            frame=art.resize((size,size),Image.Resampling.BICUBIC)
        elif effect=="wiggle":
            frame=art.rotate(7*math.sin(angle),resample=Image.Resampling.BICUBIC,expand=True)
        else:
            frame=art
        canvas=Image.new("RGBA",(512,512))
        y=(512-frame.height)//2+(round(22*math.sin(angle)) if effect=="float" else 0)
        canvas.alpha_composite(frame,((512-frame.width)//2,y))
        result.extend(canvas.tobytes())
    return bytes(result)

async def video_webm(raw: bytes, effect: str) -> bytes:
    if not video_available():
        raise RuntimeError("Video encoder unavailable")
    data=await asyncio.to_thread(frames,raw,effect)
    # Fixed arguments; no paths, shell, user-supplied filter, audio, or external URL.
    for crf in ("38","53"):
        proc=await asyncio.create_subprocess_exec("ffmpeg","-nostdin","-hide_banner","-loglevel","error",
            "-threads","1","-f","rawvideo","-pixel_format","rgba","-video_size","512x512",
            "-framerate",str(FPS),"-i","pipe:0","-an","-c:v","libvpx-vp9","-threads","1",
            "-deadline","realtime","-cpu-used","7","-pix_fmt","yuva420p","-auto-alt-ref","0",
            "-b:v","0","-crf",crf,"-f","webm","pipe:1",
            stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
        try:
            result,_=await asyncio.wait_for(proc.communicate(data),timeout=12)
        except BaseException:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        if proc.returncode==0 and 0<len(result)<=256_000:
            return result
    raise ValueError("Animation exceeds Telegram limits")
