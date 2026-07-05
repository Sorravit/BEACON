from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader
from pathlib import Path

router = APIRouter()
_templates_dir = Path(__file__).parent.parent.parent / "templates"

# Jinja2/Starlette LRU cache bug: "unhashable type: dict" when cache key
# becomes a dict instead of a string (version mismatch). Fix: use Jinja2
# Environment directly with cache_size=0 (no caching).
_jinja_env = Environment(
    loader=FileSystemLoader(str(_templates_dir)),
    cache_size=0,
    auto_reload=True,
)

@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    template = _jinja_env.get_template("index.html")
    content = template.render(request=request)
    return HTMLResponse(content=content)

@router.get("/health")
async def health():
    from web import state
    return {"status": "ok", "sessions": len(state._sessions)}

@router.get("/models")
async def get_models():
    from web import state
    try:
        raw = state._config.models.to_public_list()
        return {"models": raw}
    except Exception:
        return {"models": []}
