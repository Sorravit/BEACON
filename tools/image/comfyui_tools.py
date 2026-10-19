"""
ComfyUI image generation tools — Qwen/Flux architecture (UNETLoader / CLIPLoader / VAELoader).

Models on 192.168.1.176:
  UNET : diffusion_models/z_image_turbo_bf16.safetensors
       : diffusion_models/Qwen-Image-Edit-2511-Lightning-4steps-V1.0-bf16.safetensors
  CLIP : text_encoders/qwen_3_4b.safetensors  (type=lumina2)
  VAE  : vae/ae.safetensors

NOTE: Uses Qwen/Flux-style 16-channel latents via EmptySD3LatentImage.
      EmptyLatentImage (SD1.5 4-channel) is NOT used and NOT supported.
      CheckpointLoaderSimple / SD1.5 workflows are NOT supported here.

WORKFLOW MATCH: big_test_workflow.json / default_workflow.json
  - clip_type   : lumina2                (NOT qwen_image)
  - cfg         : 1.0                   (distilled turbo — guidance baked in, NOT 7.0)
  - steps       : 8                     (turbo model, NOT 20)
  - width/height: 1024                  (NOT 768)
  - sampler     : res_multistep
  - scheduler   : simple
  - ModelSamplingAuraFlow shift=3.0     (required for Z-Image-Turbo noise schedule)
  - ConditioningZeroOut                 (zero tensor negative, NOT text negative)
  - EmptySD3LatentImage                 (16-channel SD3 latent, NOT 4-channel)
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

# ---------------------------------------------------------------------------
# Config (overridable via env)
# ---------------------------------------------------------------------------
COMFYUI_URL       = os.getenv("COMFYUI_URL",         "http://llm-server.local:8188")
DEFAULT_UNET      = os.getenv("COMFYUI_UNET",        "z_image_turbo_bf16.safetensors")
DEFAULT_CLIP      = os.getenv("COMFYUI_CLIP",        "qwen_3_4b.safetensors")
DEFAULT_CLIP_TYPE = os.getenv("COMFYUI_CLIP_TYPE",   "lumina2")   # ✅ lumina2, NOT qwen_image
DEFAULT_VAE       = os.getenv("COMFYUI_VAE",         "ae.safetensors")
DEFAULT_STEPS     = int(os.getenv("COMFYUI_STEPS",   "8"))        # ✅ 8, NOT 20
DEFAULT_CFG       = float(os.getenv("COMFYUI_CFG",   "1.0"))      # ✅ 1.0, NOT 7.0 (distilled turbo)
DEFAULT_SAMPLER   = os.getenv("COMFYUI_SAMPLER",     "res_multistep")
DEFAULT_SCHEDULER = os.getenv("COMFYUI_SCHEDULER",   "simple")
DEFAULT_WIDTH     = int(os.getenv("COMFYUI_WIDTH",   "1024"))     # ✅ 1024, NOT 768
DEFAULT_HEIGHT    = int(os.getenv("COMFYUI_HEIGHT",  "1024"))     # ✅ 1024, NOT 768
POLL_TIMEOUT      = int(os.getenv("COMFYUI_TIMEOUT", "3600"))
OUTPUT_DIR        = os.getenv("COMFYUI_OUTPUT_DIR",  "output")


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------

def _get(path: str) -> Any:
    url = f"{COMFYUI_URL}{path}"
    with urllib.request.urlopen(url, timeout=60) as r:
        return json.loads(r.read())


def _post(path: str, payload: dict) -> Any:
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"{COMFYUI_URL}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise RuntimeError(f"HTTP {e.code} from ComfyUI: {body}") from e


# ---------------------------------------------------------------------------
# Model discovery
# ---------------------------------------------------------------------------

def list_available_models() -> dict:
    """Return available UNET / CLIP / VAE model names from the live API."""
    result = {}
    for node, key in [
        ("UNETLoader", "unet_name"),
        ("CLIPLoader", "clip_name"),
        ("VAELoader",  "vae_name"),
    ]:
        try:
            info = _get(f"/object_info/{node}")
            result[node] = info[node]["input"]["required"].get(key, [[]])[0]
        except Exception as exc:
            result[node] = []
            print(f"[comfyui_tools] WARNING: could not list {node}: {exc}")
    return result


# ---------------------------------------------------------------------------
# Workflow builder — matches big_test_workflow.json / default_workflow.json exactly
# ---------------------------------------------------------------------------

def _build_workflow(
    unet: str, clip: str, clip_type: str, vae: str,
    positive: str, negative: str,
    width: int, height: int,
    steps: int, cfg: float, seed: int,
    sampler: str, scheduler: str,
) -> dict:
    """
    Exact replica of big_test_workflow.json / default_workflow.json.

    Node map:
      28 → UNETLoader
      30 → CLIPLoader          (type=lumina2)
      29 → VAELoader
      11 → ModelSamplingAuraFlow (shift=3.0)  ← required for Z-Image-Turbo noise schedule
      27 → CLIPTextEncode
      33 → ConditioningZeroOut               ← zero-tensor negative (distilled model)
      13 → EmptySD3LatentImage               ← 16-channel SD3 latent (NOT EmptyLatentImage)
       3 → KSampler                          (res_multistep / simple / cfg=1.0)
       8 → VAEDecode
       9 → SaveImage

    CRITICAL — do NOT change:
      - EmptyLatentImage (4-ch SD1.5) → crashes VAEDecode with IndexError on shape[4]
      - cfg must stay 1.0 → turbo/distilled, guidance baked in; 7.0 produces over-saturated fake result
      - clip_type must be lumina2 → qwen_image is wrong type for this model
      - ModelSamplingAuraFlow shift=3.0 → mandatory for correct noise schedule
    """
    return {
        # ── Step 1: Load models ──────────────────────────────────────────
        "28": {
            "class_type": "UNETLoader",
            "inputs": {
                "unet_name":    unet,
                "weight_dtype": "default",
            },
        },
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": clip,
                "type":      clip_type,   # lumina2
                "device":    "default",
            },
        },
        "29": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": vae},
        },

        # ── Step 2: Model sampling patch (noise schedule) ────────────────
        "11": {
            "class_type": "ModelSamplingAuraFlow",
            "inputs": {
                "shift": 3.0,             # ✅ required for Z-Image-Turbo
                "model": ["28", 0],
            },
        },

        # ── Step 3: Prompt encoding ──────────────────────────────────────
        "27": {
            "class_type": "CLIPTextEncode",
            "inputs": {
                "text": positive,
                "clip": ["30", 0],
            },
        },
        # Zero-out negative conditioning — distilled turbo uses zero tensor NOT text negative
        "33": {
            "class_type": "ConditioningZeroOut",
            "inputs": {"conditioning": ["27", 0]},
        },

        # ── Step 2: Image size — 16-channel SD3 latent ───────────────────
        "13": {
            "class_type": "EmptySD3LatentImage",   # ✅ 16-ch, NOT EmptyLatentImage (4-ch)
            "inputs": {
                "width":      width,
                "height":     height,
                "batch_size": 1,
            },
        },

        # ── KSampler — res_multistep / simple / cfg=1.0 ──────────────────
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "model":        ["11", 0],
                "positive":     ["27", 0],
                "negative":     ["33", 0],
                "latent_image": ["13", 0],
                "seed":         seed,
                "steps":        steps,
                "cfg":          cfg,       # ✅ 1.0 — turbo, guidance baked in
                "sampler_name": sampler,   # res_multistep
                "scheduler":    scheduler, # simple
                "denoise":      1.0,
            },
        },

        # ── Decode + Save ────────────────────────────────────────────────
        "8": {
            "class_type": "VAEDecode",
            "inputs": {
                "samples": ["3", 0],
                "vae":     ["29", 0],
            },
        },
        "9": {
            "class_type": "SaveImage",
            "inputs": {
                "images":          ["8", 0],
                "filename_prefix": "z-image-turbo",
            },
        },
    }


# ---------------------------------------------------------------------------
# Queue + poll
# ---------------------------------------------------------------------------

def _queue_prompt(workflow: dict) -> str:
    resp = _post("/prompt", {"prompt": workflow, "client_id": "beacon-agent"})
    prompt_id = resp.get("prompt_id")
    if not prompt_id:
        raise RuntimeError(f"No prompt_id in response: {resp}")
    return prompt_id


def _extract_error_detail(status: dict) -> str:
    messages = status.get("messages", [])
    for msg in messages:
        if isinstance(msg, (list, tuple)) and len(msg) >= 2:
            event, payload = msg[0], msg[1]
            if event in ("execution_error", "error"):
                if isinstance(payload, dict):
                    node_type  = payload.get("node_type", "?")
                    exception  = payload.get("exception_message", str(payload))
                    return f"{node_type}: {exception}"
                return str(payload)
    return str(status)


def _wait_for_image(prompt_id: str, timeout: int = POLL_TIMEOUT) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            history = _get(f"/history/{prompt_id}")
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            print(f"[comfyui] WARNING: poll failed ({exc}), retrying in 5s...")
            time.sleep(5)
            continue

        if prompt_id in history:
            job    = history[prompt_id]
            status = job.get("status", {})
            if status.get("status_str") == "error":
                detail = _extract_error_detail(status)
                raise RuntimeError(f"ComfyUI execution error — {detail}")
            outputs = job.get("outputs", {})
            for node_out in outputs.values():
                if "images" in node_out:
                    return node_out["images"][0]

        time.sleep(2)

    raise TimeoutError(f"ComfyUI did not finish within {timeout}s")


def _download_image(img_info: dict, output_path: str) -> int:
    params = urllib.parse.urlencode({
        "filename":  img_info["filename"],
        "subfolder": img_info.get("subfolder", ""),
        "type":      img_info.get("type", "output"),
    })
    with urllib.request.urlopen(f"{COMFYUI_URL}/view?{params}", timeout=30) as r:
        data = r.read()
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    with open(output_path, "wb") as f:
        f.write(data)
    return len(data)


# ---------------------------------------------------------------------------
# Public tool function
# ---------------------------------------------------------------------------

def comfyui_generate_image(
    prompt: str,
    negative_prompt: str = "ugly, deformed, blurry, low quality, watermark",
    output_path: str | None = None,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    steps: int = DEFAULT_STEPS,
    cfg: float = DEFAULT_CFG,
    seed: int | None = None,
    sampler: str = DEFAULT_SAMPLER,
    scheduler: str = DEFAULT_SCHEDULER,
    unet: str = DEFAULT_UNET,
    clip: str = DEFAULT_CLIP,
    clip_type: str = DEFAULT_CLIP_TYPE,
    vae: str = DEFAULT_VAE,
) -> str:
    """
    Generate an image via ComfyUI (Qwen/Flux architecture).
    Matches big_test_workflow.json exactly.
    Always returns a string, never raises.
    """
    if seed is None or seed < 0:
        seed = random.randint(0, 2**32 - 1)

    filename = f"gen_{seed}.png"
    if output_path is None:
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        output_path = os.path.join(OUTPUT_DIR, filename)
    else:
        filename = os.path.basename(output_path)

    print(f"[comfyui] UNET={unet}  CLIP={clip}({clip_type})  VAE={vae}")
    print(f"[comfyui] Latent=EmptySD3LatentImage (16-ch Qwen/Flux)")
    print(f"[comfyui] Sampler={sampler}  Scheduler={scheduler}  CFG={cfg}  Steps={steps}")
    print(f"[comfyui] Prompt : {prompt[:120]}")
    print(f"[comfyui] Seed={seed}  Size={width}x{height}")

    t0   = time.time()
    size = 0

    try:
        workflow  = _build_workflow(
            unet=unet, clip=clip, clip_type=clip_type, vae=vae,
            positive=prompt, negative=negative_prompt,
            width=width, height=height,
            steps=steps, cfg=cfg, seed=seed,
            sampler=sampler, scheduler=scheduler,
        )
        prompt_id = _queue_prompt(workflow)
        print(f"[comfyui] Queued -> prompt_id={prompt_id}")
        img_info  = _wait_for_image(prompt_id)
        print(f"[comfyui] Done   -> {img_info['filename']}")
        size      = _download_image(img_info, output_path)
        print(f"[comfyui] Saved  -> {output_path} ({size:,} bytes)")
    except Exception as exc:
        elapsed = time.time() - t0
        print(f"[comfyui] ERROR  -> {exc}")
        return (
            f"Image generation failed after {elapsed:.1f}s\n\n"
            f"**Reason:** {exc}\n\n"
            f"**What you can try:**\n"
            f"- Check ComfyUI at {COMFYUI_URL}\n"
            f"- Run `comfyui_list_models` to verify available models\n"
            f"- Run `comfyui_get_queue_status` to check if stuck\n"
        )

    elapsed  = time.time() - t0
    size_kb  = size // 1024
    size_str = f"{size_kb} KB" if size_kb < 1024 else f"{size_kb / 1024:.1f} MB"
    image_url    = f"/images/{filename}"
    prompt_short = prompt[:60] + ("..." if len(prompt) > 60 else "")

    # ── HARDCODED IMAGE OUTPUT FORMAT — always output all fields ──────────
    return (
        f"Here is your generated image:\n\n"
        f"![{prompt_short}]({image_url})\n\n"
        f"| Field | Value |\n"
        f"|-------|-------|\n"
        f"| Prompt | {prompt} |\n"
        f"| unet_name | `{unet}` |\n"
        f"| CLIP | `{clip}` ({clip_type}) |\n"
        f"| VAE | `{vae}` |\n"
        f"| Seed | `{seed}` |\n"
        f"| Resolution | {width} × {height} |\n"
        f"| File Size | {size_str} |\n"
        f"| Steps | {steps} |\n"
        f"| CFG | {cfg} |\n"
        f"| Sampler | {sampler} / {scheduler} |\n\n"
        f"> Tip: reuse seed `{seed}` to reproduce this exact image."
    )
    # ────────────────────────────────────────────────────────────────────────


def comfyui_list_models() -> dict:
    """Return all available UNET / CLIP / VAE models from the live ComfyUI API."""
    return list_available_models()


# ---------------------------------------------------------------------------
# Mixin class — ALL defaults mirror the real workflow exactly
# ---------------------------------------------------------------------------

class ComfyUIToolsMixin:
    """
    Mixin that exposes ComfyUI tools as async methods on ToolManager.

    ALL default values here must match big_test_workflow.json / default_workflow.json:
      cfg      = 1.0   (NOT 7.0  — turbo/distilled, guidance baked in)
      steps    = 8     (NOT 20   — turbo model)
      width    = 1024  (NOT 768)
      height   = 1024  (NOT 768)
      sampler  = res_multistep
      scheduler= simple
      clip_type= lumina2
    """

    async def _comfyui_generate_image(
        self,
        prompt: str,
        negative_prompt: str = "ugly, deformed, blurry, low quality, watermark",
        width: str = str(DEFAULT_WIDTH),       # ✅ "1024"
        height: str = str(DEFAULT_HEIGHT),     # ✅ "1024"
        steps: str = str(DEFAULT_STEPS),       # ✅ "8"
        cfg: str = str(DEFAULT_CFG),           # ✅ "1.0"
        seed: str = None,
        sampler: str = DEFAULT_SAMPLER,        # ✅ res_multistep
        scheduler: str = DEFAULT_SCHEDULER,    # ✅ simple
        model: str = None,   # maps to unet if unet is not provided
        unet: str = None,
        clip: str = None,
        clip_type: str = None,
        vae: str = None,
        output_path: str = None,
        **_kwargs,
    ) -> str:
        # If the LLM passed "model" but not "unet", treat model as the unet name
        effective_unet      = unet      or model     or DEFAULT_UNET
        effective_clip      = clip                   or DEFAULT_CLIP
        effective_clip_type = clip_type              or DEFAULT_CLIP_TYPE  # lumina2
        effective_vae       = vae                    or DEFAULT_VAE

        effective_width     = int(width)    if width    else DEFAULT_WIDTH
        effective_height    = int(height)   if height   else DEFAULT_HEIGHT
        effective_steps     = int(steps)    if steps    else DEFAULT_STEPS
        effective_cfg       = float(cfg)    if cfg      else DEFAULT_CFG
        effective_seed      = int(seed)     if seed and int(seed) >= 0 else None

        try:
            return await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: comfyui_generate_image(
                    prompt=prompt,
                    negative_prompt=negative_prompt,
                    width=effective_width,
                    height=effective_height,
                    steps=effective_steps,
                    cfg=effective_cfg,
                    seed=effective_seed,
                    sampler=sampler or DEFAULT_SAMPLER,
                    scheduler=scheduler or DEFAULT_SCHEDULER,
                    unet=effective_unet,
                    clip=effective_clip,
                    clip_type=effective_clip_type,
                    vae=effective_vae,
                    output_path=output_path,
                )
            )
        except Exception as exc:
            return f"Image generation failed unexpectedly: {exc}\n\nComfyUI server: {COMFYUI_URL}"

    async def _comfyui_list_models(self, **_kwargs) -> dict:
        return await asyncio.get_running_loop().run_in_executor(None, comfyui_list_models)

    async def _comfyui_check_job(self, prompt_id: str, **_kwargs) -> str:
        def _check():
            try:
                history = _get(f"/history/{prompt_id}")
                if prompt_id not in history:
                    q       = _get("/queue")
                    running = len(q.get("queue_running", []))
                    pending = len(q.get("queue_pending", []))
                    return f"Still rendering... (queue: {running} running, {pending} pending)"
                job    = history[prompt_id]
                status = job.get("status", {})
                if status.get("status_str") == "error":
                    return f"ComfyUI execution error — {_extract_error_detail(status)}"
                outputs = job.get("outputs", {})
                for node_out in outputs.values():
                    if "images" in node_out:
                        img_info = node_out["images"][0]
                        fname    = img_info["filename"]
                        out_path = os.path.join(OUTPUT_DIR, fname)
                        os.makedirs(OUTPUT_DIR, exist_ok=True)
                        size = _download_image(img_info, out_path)
                        url  = f"/images/{fname}"
                        return (
                            f"Image ready!\n\n![Generated Image]({url})\n\n"
                            f"| File | {fname} |\n| Size | {size//1024} KB |\n"
                        )
                return f"Job found but no image yet. Status: {status}"
            except Exception as e:
                return f"Error checking job: {e}"
        return await asyncio.get_running_loop().run_in_executor(None, _check)

    async def _comfyui_get_queue_status(self, **_kwargs) -> str:
        def _queue():
            try:
                q       = _get("/queue")
                running = q.get("queue_running", [])
                pending = q.get("queue_pending", [])
                return (
                    f"**ComfyUI Queue**\n"
                    f"- Running : {len(running)}\n"
                    f"- Pending : {len(pending)}\n"
                )
            except Exception as e:
                return f"Could not reach ComfyUI: {e}"
        return await asyncio.get_running_loop().run_in_executor(None, _queue)

    async def _comfyui_system_stats(self, **_kwargs) -> str:
        def _stats():
            try:
                s        = _get("/system_stats")
                sys_info = s.get("system", {})
                devices  = s.get("devices", [])
                dev_info = devices[0] if devices else {}
                return (
                    f"**ComfyUI System Stats**\n"
                    f"- Version  : {sys_info.get('comfyui_version','?')}\n"
                    f"- Python   : {sys_info.get('python_version','?')}\n"
                    f"- RAM used : {sys_info.get('ram_used_gb','?')} / {sys_info.get('ram_total_gb','?')} GB\n"
                    f"- Device   : {dev_info.get('name','?')} ({dev_info.get('type','?')})\n"
                    f"- VRAM free: {dev_info.get('vram_free','?')} / {dev_info.get('vram_total','?')}\n"
                )
            except Exception as e:
                return f"Could not reach ComfyUI: {e}"
        return await asyncio.get_running_loop().run_in_executor(None, _stats)