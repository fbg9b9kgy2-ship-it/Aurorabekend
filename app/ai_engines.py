"""Declarative image capability catalog; no dynamic provider URLs or new integrations."""
from app.config import settings
from app.test_wallet import sandbox_open

STAGING_BASE = "https://aura-api-staging-f1206148.up.railway.app"

def available_text(configured: bool) -> list[str]:
    if not configured:
        return []
    engines = ["flux_schnell"]
    if sandbox_open() and settings.public_base_url.rstrip("/") == STAGING_BASE:
        engines.append("flux_klein")
    return engines

def resolve_text(requested: str, engines: list[str]) -> str | None:
    # Auto is a deterministic single attempt, never a paid fallback chain.
    selected = "flux_schnell" if requested == "auto" else requested
    return selected if selected in engines else None

def catalog(text_engines: list[str], photo_enabled: bool) -> list[dict]:
    result = [
        {"id":"auto","title":"AURA Auto","text":"available" if resolve_text("auto",text_engines) else "unavailable",
         "photo":"available" if photo_enabled else "unavailable","note":"FLUX.1 для текста, FLUX.2 для фото. Без автоматических повторов."},
        {"id":"flux_schnell","title":"FLUX.1 Schnell","text":"available" if "flux_schnell" in text_engines else "unavailable",
         "photo":"unsupported","note":"Текст → изображение."},
        {"id":"flux_klein","title":"FLUX.2 Klein 4B","text":"available" if "flux_klein" in text_engines else "unavailable",
         "photo":"available" if photo_enabled else "unavailable","note":"Текст в staging; фото через существующий редактор."},
    ]
    for engine,title in (("nano_banana","Nano Banana"),("gpt_image","GPT Image"),("stable_diffusion","Stable Diffusion")):
        result.append({"id":engine,"title":title,"text":"not_connected","photo":"not_connected",
                       "note":"Интеграция не подключена; генерации не выполняются."})
    return result
