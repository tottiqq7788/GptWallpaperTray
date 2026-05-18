"""GptWallpaperTray
==================

A Windows tray application that periodically:

1. Optionally asks a chat model (e.g. ``gpt-4.1``) to invent random
   "dimension words" (scene / activity / outfit / ...) while AVOIDING tags
   that already appear in local history, so each wallpaper feels fresh.
2. Generates a wallpaper image by calling the OpenAI Images API
   (``gpt-image-2``) with the user's original prompt + the random words.
2. Sets the freshly generated image as the desktop wallpaper.
3. Saves a copy of the wallpaper into a user-chosen folder.

UI flow:
- App starts -> tray icon appears in the bottom-right corner.
- Click the tray icon -> the config window opens (cron / prompt / save
  path / wallpaper style / OpenAI key + size + quality).
- Click "Save & Hide" -> config is persisted, schedule is rebuilt, window
  is hidden back into the tray.
- Right-click tray for menu: Open / Run Now / Quit.

This single file is self-contained so PyInstaller can ship it as one .exe.
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable, List, Optional

from PIL import Image, ImageDraw
import pystray
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger


APP_NAME = "GptWallpaperTray"

DEFAULT_PROMPT = (
    "动漫风格、激烈打斗、强烈动态线条；电影感构图，画面比例 16:9，"
    "无水印、无文字。"
)
DEFAULT_CRON = "0 9 * * *"  # Every day at 09:00.
DEFAULT_SAVE_DIR = str(Path.home() / "Pictures" / APP_NAME)

# OpenAI Images API supported sizes (as of gpt-image-2):
#   1024x1024 (square) / 1536x1024 (landscape) / 1024x1536 (portrait)
# 1536x1024 is the closest to 16:9 wallpaper aspect.
OPENAI_SIZES = ["1024x1024", "1536x1024", "1024x1536"]
OPENAI_QUALITIES = ["low", "medium", "high"]
DEFAULT_OPENAI_MODEL = "gpt-image-2"
DEFAULT_OPENAI_CHAT_MODEL = "gpt-4.1"
DEFAULT_OPENAI_SIZE = "1536x1024"
DEFAULT_OPENAI_QUALITY = "high"
DEFAULT_OPENAI_TIMEOUT = 300  # seconds; image gen can take 1-2 min
DEFAULT_CHAT_TIMEOUT = 120

DIMENSION_OPTIONS = [
    {"key": "scene",      "label": "场景",      "hint": "如 海边 / 咖啡馆 / 地铁站 / 厨房"},
    {"key": "activity",   "label": "主题/行为", "hint": "如 做饭 / 阅读 / 跑步 / 看电影"},
    {"key": "outfit",     "label": "着装",      "hint": "如 白色连衣裙 / 牛仔外套 / 汉服"},
    {"key": "expression", "label": "表情/情绪", "hint": "如 温柔微笑 / 若有所思 / 大笑"},
    {"key": "lighting",   "label": "光线/时段", "hint": "如 黄昏逆光 / 清晨柔光 / 雨夜霓虹"},
]
DIMENSION_KEYS = [d["key"] for d in DIMENSION_OPTIONS]
DIMENSION_LABEL = {d["key"]: d["label"] for d in DIMENSION_OPTIONS}
DEFAULT_DIM_ENABLED = {d["key"]: d["key"] in ("scene", "activity") for d in DIMENSION_OPTIONS}

LLM_SYSTEM_PROMPT = """你是图像创意编排助手。用户会给出一段壁纸创作意图（保持其真实风格不动），\
你需要为这次出图随机生成若干"维度词组"，仅用于丰富画面，**绝不改写**用户原本的提示词。

严格遵守：
1. 只输出 JSON 对象（不要 Markdown、不要围栏、不要任何解释），键名固定为用户要求的英文标识，\
   值为该维度对应的简洁中文词组（2~10 字，画面感强且具体）。
2. **强烈鼓励开拓全新标签**：优先生成"已有标签"列表中**完全没出现过**的词条，\
   让这次出图开辟一个新条目（从 0 开始计数）。已有列表只是历史样本，不是候选范围。
3. 必须**回避高频项**：已有标签里出现次数较多的词条要明确避开，\
   也不要只换个近义词糊弄（例如已有"在家"就别给"屋内/室内"，应直接换到截然不同的场景）。
4. 在符合用户主题的前提下，主动想一些罕见但合理的场景/行为/着装等，\
   范围可覆盖：城市/自然/室内/交通工具/季节场景/工作场合/休闲娱乐/运动/文化活动 等等，越多样越好。
5. 词组要新颖、自然、生活化、画面感强，不堆砌形容词，不使用品牌名。
6. 必须严格输出 JSON，且要求的每个维度都要有一个非空值。"""

PROXY_TYPES = ["SOCKS5", "HTTP", "HTTPS"]
DEFAULT_PROXY_TYPE = "SOCKS5"
DEFAULT_PROXY_HOST = "127.0.0.1"
DEFAULT_PROXY_PORT = 7897  # Clash Verge Rev 默认 mixed-port，非 7987

WALLPAPER_TARGET_W = 1920
WALLPAPER_TARGET_H = 1080


# ---------------------------------------------------------------------------
# Config persistence
# ---------------------------------------------------------------------------

def _config_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
    d = Path(base) / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def _config_path() -> Path:
    return _config_dir() / "config.json"


def _default_config() -> dict:
    return {
        "cron": DEFAULT_CRON,
        "prompt": DEFAULT_PROMPT,
        "save_dir": DEFAULT_SAVE_DIR,
        "wallpaper_style": "fill",
        "openai_api_key": "",
        "openai_chat_model": DEFAULT_OPENAI_CHAT_MODEL,
        "dim_enabled": dict(DEFAULT_DIM_ENABLED),
        "tag_history": {k: {} for k in DIMENSION_KEYS},
        "openai_model": DEFAULT_OPENAI_MODEL,
        "openai_size": DEFAULT_OPENAI_SIZE,
        "openai_quality": DEFAULT_OPENAI_QUALITY,
        "proxy_enabled": True,
        "proxy_type": DEFAULT_PROXY_TYPE,
        "proxy_host": DEFAULT_PROXY_HOST,
        "proxy_port": DEFAULT_PROXY_PORT,
    }


def load_config() -> dict:
    p = _config_path()
    if not p.exists():
        return _default_config()
    try:
        with p.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return _default_config()
    for k, v in _default_config().items():
        data.setdefault(k, v)
    # 字段补齐：旧版本可能没有维度/历史字段
    dim_enabled = dict(DEFAULT_DIM_ENABLED)
    dim_enabled.update({k: bool(v) for k, v in (data.get("dim_enabled") or {}).items() if k in DIMENSION_KEYS})
    data["dim_enabled"] = dim_enabled
    history = {k: {} for k in DIMENSION_KEYS}
    for k, v in (data.get("tag_history") or {}).items():
        if k in DIMENSION_KEYS and isinstance(v, dict):
            history[k] = {str(t): int(c) for t, c in v.items() if isinstance(c, (int, float))}
    data["tag_history"] = history
    return data


def save_config(cfg: dict) -> None:
    with _config_path().open("w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Wallpaper setter (inlined for zero relative-path coupling)
# ---------------------------------------------------------------------------

SPI_SETDESKWALLPAPER = 0x0014
SPIF_UPDATEINIFILE = 0x01
SPIF_SENDCHANGE = 0x02

WALLPAPER_STYLE_MAP = {
    "fill":    ("10", "0"),
    "fit":     ("6",  "0"),
    "stretch": ("2",  "0"),
    "tile":    ("0",  "1"),
    "center":  ("0",  "0"),
    "span":    ("22", "0"),
}


def _apply_wallpaper_style(style: str) -> None:
    import winreg

    wp_style, tile = WALLPAPER_STYLE_MAP.get(style, WALLPAPER_STYLE_MAP["fill"])
    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop", 0, winreg.KEY_SET_VALUE
    ) as key:
        winreg.SetValueEx(key, "WallpaperStyle", 0, winreg.REG_SZ, wp_style)
        winreg.SetValueEx(key, "TileWallpaper",  0, winreg.REG_SZ, tile)


def set_wallpaper(image_path: str | os.PathLike, style: str = "fill") -> None:
    img = Path(image_path).expanduser().resolve()
    if not img.exists():
        raise FileNotFoundError(f"image not found: {img}")
    _apply_wallpaper_style(style)

    spi = ctypes.windll.user32.SystemParametersInfoW
    spi.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_uint]
    spi.restype = ctypes.c_int
    ok = spi(
        SPI_SETDESKWALLPAPER, 0, str(img),
        SPIF_UPDATEINIFILE | SPIF_SENDCHANGE,
    )
    if not ok:
        raise OSError(f"SystemParametersInfoW failed for {img}")


# ---------------------------------------------------------------------------
# OpenAI chat (prompt expansion) + image generation
# ---------------------------------------------------------------------------

def _strip_json_fence(text: str) -> str:
    """Trim and unwrap accidental ```json ... ``` markdown fences."""
    text = (text or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _format_history_for_prompt(tag_history: dict, keys: List[str], top_n: int = 25) -> str:
    """Render the tag-history dict as a hint block for the LLM."""
    lines: List[str] = []
    for key in keys:
        items = sorted((tag_history.get(key) or {}).items(),
                       key=lambda x: (-x[1], x[0]))[:top_n]
        if items:
            text = "、".join(f"{tag}({cnt})" for tag, cnt in items)
        else:
            text = "（暂无）"
        lines.append(f"- {key}（{DIMENSION_LABEL.get(key, key)}）：{text}")
    return "\n".join(lines)


def _call_openai_dimensions(api_key: str, chat_model: str,
                            user_prompt: str, dim_keys: List[str],
                            tag_history: dict,
                            proxy_url: Optional[str] = None,
                            timeout: float = DEFAULT_CHAT_TIMEOUT) -> dict:
    """Ask the LLM to invent one random word per requested dimension.

    Returns a dict mapping ``dim_key`` -> short Chinese phrase. Raises if the
    response cannot be parsed into a JSON object containing every key.
    """
    if not dim_keys:
        return {}

    client = _create_openai_client(api_key, proxy_url=proxy_url, timeout=timeout)
    bullets = "\n".join(
        f"- {k}（{DIMENSION_LABEL.get(k, k)}）：{next((d['hint'] for d in DIMENSION_OPTIONS if d['key'] == k), '')}"
        for k in dim_keys
    )
    history_block = _format_history_for_prompt(tag_history, dim_keys)
    schema_example = "{" + ", ".join(f'"{k}": "..."' for k in dim_keys) + "}"
    user_msg = (
        f"用户原始壁纸主题（保持不变，仅作风格参考）：\n{user_prompt}\n\n"
        f"请为本次出图随机生成以下维度（每项只给 1 个简洁中文词组）：\n{bullets}\n\n"
        f"【已有标签历史】（数字为累计出现次数）：\n{history_block}\n\n"
        f"重要要求：\n"
        f"① 优先开辟**全新标签**（列表里完全没出现过的词），让这次出图新增一个条目；\n"
        f"② 出现次数高的词条必须回避，近义改写（如已有「在家」就别给「室内/屋内」）也不行；\n"
        f"③ 多想些罕见但合理的方向，跨场景、跨情境、跨季节都可以，不要局限在历史样本附近。\n\n"
        f"输出严格 JSON，键名固定为上述英文 key，例如：\n{schema_example}\n"
        f"不要任何额外说明、Markdown 或代码围栏。"
    )

    kwargs = dict(
        model=chat_model,
        messages=[
            {"role": "system", "content": LLM_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        temperature=1.0,
    )
    try:
        response = client.chat.completions.create(
            response_format={"type": "json_object"}, **kwargs
        )
    except Exception:
        # 某些模型/部署不支持 json_object，降级为普通调用 + 容错解析
        response = client.chat.completions.create(**kwargs)

    if not response.choices:
        raise RuntimeError("Chat API 未返回 choices")
    content = response.choices[0].message.content
    if not content or not str(content).strip():
        raise RuntimeError("Chat API 返回空内容")

    try:
        parsed = json.loads(_strip_json_fence(str(content)))
    except Exception as exc:
        raise RuntimeError(f"LLM 输出不是合法 JSON: {exc}; 原文: {content[:200]}")
    if not isinstance(parsed, dict):
        raise RuntimeError(f"LLM 输出不是 JSON 对象: {parsed!r}")

    result: dict = {}
    for k in dim_keys:
        val = parsed.get(k)
        if not val or not str(val).strip():
            raise RuntimeError(f"LLM 输出缺少维度 {k}（{DIMENSION_LABEL.get(k, k)}）")
        result[k] = str(val).strip()
    return result


def _merge_tag_history(tag_history: dict, new_tags: dict) -> dict:
    """Increment per-dimension counters; returns the mutated dict."""
    for key, tag in (new_tags or {}).items():
        if not tag:
            continue
        bucket = tag_history.setdefault(key, {})
        bucket[str(tag).strip()] = int(bucket.get(str(tag).strip(), 0)) + 1
    return tag_history

def _build_proxy_url(proxy_type: str, host: str, port: int) -> str:
    """Build a proxy URL for httpx, e.g. ``socks5://127.0.0.1:7987``."""
    scheme = (proxy_type or DEFAULT_PROXY_TYPE).strip().lower()
    if scheme not in ("socks5", "http", "https"):
        raise ValueError(f"不支持的代理类型: {proxy_type}")
    host = (host or DEFAULT_PROXY_HOST).strip()
    if not host:
        raise ValueError("代理主机为空")
    return f"{scheme}://{host}:{int(port)}"


def _verify_proxy(proxy_url: str) -> Optional[str]:
    """Quick connectivity check. Returns an error message, or None if OK."""
    import httpx

    try:
        with httpx.Client(proxy=proxy_url, timeout=8.0) as client:
            client.get("https://www.google.com/generate_204")
        return None
    except httpx.ConnectError as exc:
        hint = (
            f"无法连接代理 {proxy_url}。"
            f"请确认：① Clash 已启动；② 端口与 Clash 设置一致"
            f"（Clash Verge 常见 mixed-port 为 7897，不是 7987）。"
            f" 详情：{exc}"
        )
        return hint
    except Exception as exc:
        return f"代理检测失败 ({proxy_url})：{exc}"


def _create_openai_client(api_key: str, proxy_url: Optional[str] = None,
                          timeout: float = DEFAULT_OPENAI_TIMEOUT):
    """Return an OpenAI client, optionally routed through a proxy."""
    from openai import OpenAI
    import httpx

    if proxy_url:
        http_client = httpx.Client(proxy=proxy_url, timeout=timeout)
        return OpenAI(api_key=api_key, http_client=http_client, timeout=timeout)
    return OpenAI(api_key=api_key, timeout=timeout)


def _format_openai_error(exc: Exception, proxy_url: Optional[str]) -> str:
    """Turn SDK/httpx exceptions into actionable Chinese messages."""
    import httpx

    if isinstance(exc, httpx.ConnectError):
        if proxy_url:
            return (
                f"OpenAI 连接失败（经代理 {proxy_url}）。"
                f"多为代理未启动或端口填错；Clash Verge 默认 mixed-port 常为 7897。"
                f" 详情：{exc}"
            )
        return f"OpenAI 连接失败（无法直连 api.openai.com）：{exc}"
    cause = getattr(exc, "__cause__", None) or getattr(exc, "__context__", None)
    if cause and isinstance(cause, httpx.ConnectError):
        return _format_openai_error(cause, proxy_url)
    msg = str(exc).strip() or type(exc).__name__
    if proxy_url and "connection" in msg.lower():
        return f"OpenAI API 失败（代理 {proxy_url}）：{msg}"
    return f"OpenAI API 失败：{msg}"


def _call_openai_image(api_key: str, model: str, prompt: str,
                       size: str, quality: str,
                       proxy_url: Optional[str] = None,
                       timeout: float = DEFAULT_OPENAI_TIMEOUT) -> bytes:
    """Call OpenAI Images API and return the raw PNG bytes of the first image.

    Raises on any failure.
    """
    client = _create_openai_client(api_key, proxy_url=proxy_url, timeout=timeout)
    result = client.images.generate(
        model=model,
        prompt=prompt,
        size=size,
        quality=quality,
        n=1,
    )
    if not getattr(result, "data", None):
        raise RuntimeError("OpenAI returned no image data")
    item = result.data[0]
    b64 = getattr(item, "b64_json", None)
    if not b64:
        raise RuntimeError("OpenAI image response missing b64_json field")
    return base64.b64decode(b64)


def _to_target_resolution(src: Path, dst: Path,
                          target_w: int = WALLPAPER_TARGET_W,
                          target_h: int = WALLPAPER_TARGET_H) -> None:
    """Center-crop `src` to the target aspect ratio, then LANCZOS to target size.

    This avoids stretching when the source aspect (e.g. 1536x1024 = 3:2)
    differs from the wallpaper aspect (16:9).
    """
    img = Image.open(src).convert("RGB")
    src_w, src_h = img.size
    target_ratio = target_w / target_h
    src_ratio = src_w / src_h

    if abs(src_ratio - target_ratio) < 0.01:
        cropped = img
    elif src_ratio > target_ratio:
        new_w = int(round(src_h * target_ratio))
        x = (src_w - new_w) // 2
        cropped = img.crop((x, 0, x + new_w, src_h))
    else:
        new_h = int(round(src_w / target_ratio))
        y = (src_h - new_h) // 2
        cropped = img.crop((0, y, src_w, y + new_h))

    cropped.resize((target_w, target_h), Image.LANCZOS).save(
        dst, "PNG", optimize=True
    )


# ---------------------------------------------------------------------------
# Pipeline: generate -> crop/resize -> archive -> set wallpaper
# ---------------------------------------------------------------------------

def run_pipeline(cfg: dict, log: Callable[[str], None] = print,
                 on_history_update: Optional[Callable[[dict], None]] = None) -> dict:
    """Generate one wallpaper image and apply it. Returns a status dict.

    ``on_history_update(new_history)`` is invoked AFTER a successful pipeline
    run when LLM dimensions were used, so the caller can persist the
    incremented tag-history back to ``config.json``.
    """
    user_prompt = (cfg.get("prompt") or "").strip()
    save_dir = Path(cfg.get("save_dir") or DEFAULT_SAVE_DIR).expanduser()
    style = cfg.get("wallpaper_style", "fill")
    api_key = (cfg.get("openai_api_key") or "").strip()
    chat_model = (cfg.get("openai_chat_model") or DEFAULT_OPENAI_CHAT_MODEL).strip()
    dim_enabled = cfg.get("dim_enabled") or {}
    dim_keys = [k for k in DIMENSION_KEYS if dim_enabled.get(k)]
    tag_history = dict(cfg.get("tag_history") or {})
    for k in DIMENSION_KEYS:
        tag_history.setdefault(k, {})
    model = (cfg.get("openai_model") or DEFAULT_OPENAI_MODEL).strip()
    size = (cfg.get("openai_size") or DEFAULT_OPENAI_SIZE).strip()
    quality = (cfg.get("openai_quality") or DEFAULT_OPENAI_QUALITY).strip()
    proxy_url: Optional[str] = None
    if cfg.get("proxy_enabled"):
        try:
            proxy_url = _build_proxy_url(
                cfg.get("proxy_type", DEFAULT_PROXY_TYPE),
                cfg.get("proxy_host", DEFAULT_PROXY_HOST),
                int(cfg.get("proxy_port", DEFAULT_PROXY_PORT)),
            )
        except (ValueError, TypeError) as exc:
            return {"ok": False, "error": f"代理配置无效: {exc}"}

    if not api_key:
        return {"ok": False, "error": "OpenAI API Key 为空"}
    if not user_prompt:
        return {"ok": False, "error": "提示词为空"}

    save_dir.mkdir(parents=True, exist_ok=True)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    raw_path = save_dir / f"wallpaper_{ts}__raw.png"
    final_path = save_dir / f"wallpaper_{ts}.png"
    prompt_path = save_dir / f"wallpaper_{ts}_prompt.txt"

    if proxy_url:
        log(f"[pipeline] checking proxy {proxy_url} ...")
        proxy_err = _verify_proxy(proxy_url)
        if proxy_err:
            return {"ok": False, "error": proxy_err}
        log("[pipeline] proxy OK")

    dim_tags: dict = {}
    if dim_keys:
        labels = "、".join(DIMENSION_LABEL.get(k, k) for k in dim_keys)
        log(f"[pipeline] step 1/2: LLM 生成随机维度 [{labels}]（{chat_model}）...")
        try:
            dim_tags = _call_openai_dimensions(
                api_key, chat_model, user_prompt, dim_keys, tag_history,
                proxy_url=proxy_url,
            )
        except Exception as exc:
            return {"ok": False, "error": _format_openai_error(exc, proxy_url)}
        log("[pipeline] 本次维度词: "
            + "; ".join(f"{DIMENSION_LABEL.get(k, k)}={v}" for k, v in dim_tags.items()))

    image_prompt = user_prompt
    if dim_tags:
        bullets = "\n".join(
            f"- {DIMENSION_LABEL.get(k, k)}：{v}" for k, v in dim_tags.items()
        )
        image_prompt = f"{user_prompt}\n\n本次画面要素：\n{bullets}"

    try:
        prompt_path.write_text(
            f"=== 用户原始提示词 ===\n{user_prompt}\n\n"
            f"=== LLM 随机维度（{chat_model}）===\n"
            + (json.dumps(dim_tags, ensure_ascii=False, indent=2) if dim_tags else "（未启用）")
            + f"\n\n=== 最终交给 {model} 的提示词 ===\n{image_prompt}\n",
            encoding="utf-8",
        )
        log(f"[pipeline] 提示词已存档: {prompt_path.name}")
    except Exception as exc:
        log(f"[pipeline] 提示词存档失败（可忽略）: {exc}")

    log(f"[pipeline] step 2/2: 生图 {model} "
        f"(size={size}, quality={quality}, timeout={DEFAULT_OPENAI_TIMEOUT}s) ...")
    try:
        raw_bytes = _call_openai_image(
            api_key, model, image_prompt, size, quality,
            proxy_url=proxy_url,
        )
    except Exception as exc:
        return {"ok": False, "error": _format_openai_error(exc, proxy_url)}

    try:
        raw_path.write_bytes(raw_bytes)
        log(f"[pipeline] saved raw image: {raw_path.name}")
    except Exception as exc:
        return {"ok": False, "error": f"写入原图失败: {exc}"}

    try:
        _to_target_resolution(raw_path, final_path)
        log(f"[pipeline] cropped & resized to {WALLPAPER_TARGET_W}x{WALLPAPER_TARGET_H}: "
            f"{final_path.name}")
        try:
            raw_path.unlink()
        except Exception:
            pass
    except Exception as exc:
        log(f"[pipeline] resize failed, using raw: {exc}")
        final_path = raw_path

    try:
        set_wallpaper(final_path, style=style)
        log(f"[pipeline] wallpaper set: {final_path}")
    except Exception as exc:
        return {"ok": False, "error": f"set_wallpaper failed: {exc}"}

    if dim_tags:
        new_history = _merge_tag_history(tag_history, dim_tags)
        if on_history_update:
            try:
                on_history_update(new_history)
            except Exception as exc:
                log(f"[pipeline] 更新历史失败（不影响壁纸）: {exc}")

    return {"ok": True, "file": str(final_path), "dim_tags": dim_tags}


# ---------------------------------------------------------------------------
# Scheduler wrapper
# ---------------------------------------------------------------------------

class WallpaperScheduler:
    def __init__(self, on_run: Callable[[], None]):
        self._on_run = on_run
        self._scheduler = BackgroundScheduler()
        self._scheduler.start()
        self._job_id = "wallpaper_job"

    def apply_cron(self, cron_expr: str) -> Optional[str]:
        """Replace the schedule. Returns a human-readable status string."""
        try:
            trigger = CronTrigger.from_crontab(cron_expr)
        except Exception as exc:
            return f"invalid cron: {exc}"
        try:
            self._scheduler.remove_job(self._job_id)
        except Exception:
            pass
        job = self._scheduler.add_job(self._on_run, trigger=trigger, id=self._job_id)
        nxt = job.next_run_time
        return f"next run: {nxt}" if nxt else "scheduled"

    def shutdown(self) -> None:
        try:
            self._scheduler.shutdown(wait=False)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Tray icon image
# ---------------------------------------------------------------------------

def make_tray_image(size: int = 64) -> Image.Image:
    """Generate a small icon: a soft blue square with a 'W' in white."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((2, 2, size - 2, size - 2), radius=12, fill=(64, 120, 220, 255))
    draw.line([(14, 18), (22, 46), (32, 26), (42, 46), (50, 18)],
              fill=(255, 255, 255, 255), width=4)
    return img


# ---------------------------------------------------------------------------
# Main Application
# ---------------------------------------------------------------------------

class TrayApp:
    def __init__(self) -> None:
        self.cfg = load_config()

        self.root = tk.Tk()
        self.root.title(f"{APP_NAME} 配置")
        self.root.geometry("1000x720")
        self.root.minsize(880, 600)
        self.root.protocol("WM_DELETE_WINDOW", self.hide_window)

        self._build_ui()

        self.scheduler = WallpaperScheduler(self.trigger_run_async)
        msg = self.scheduler.apply_cron(self.cfg["cron"])
        self._log(f"[startup] schedule applied: {msg}")

        self.icon = pystray.Icon(
            APP_NAME,
            make_tray_image(),
            APP_NAME,
            menu=pystray.Menu(
                pystray.MenuItem("打开配置", self._tray_open, default=True),
                pystray.MenuItem("立即生成壁纸", self._tray_run_now),
                pystray.MenuItem("退出", self._tray_quit),
            ),
        )

        self.root.withdraw()

    # ----------------------------- UI -----------------------------

    def _build_ui(self) -> None:
        root_frm = ttk.Frame(self.root)
        root_frm.pack(fill=tk.BOTH, expand=True)

        # ---- 底部：按钮栏 + 日志（先 pack 到底，保证永远可见）----
        log_frame = ttk.LabelFrame(root_frm, text="运行日志")
        btns = ttk.Frame(root_frm)
        btns.pack(side=tk.BOTTOM, fill=tk.X, padx=12, pady=(4, 8))
        log_frame.pack(side=tk.BOTTOM, fill=tk.BOTH, expand=False, padx=12, pady=(4, 0))

        ttk.Button(btns, text="保存并收回托盘", command=self.save_and_hide).pack(
            side=tk.LEFT, padx=4
        )
        ttk.Button(btns, text="立即生成一次", command=self.trigger_run_async).pack(
            side=tk.LEFT, padx=4
        )
        ttk.Button(btns, text="退出程序", command=self.quit_app).pack(side=tk.RIGHT, padx=4)

        self.log_text = tk.Text(log_frame, height=7, state=tk.DISABLED, bg="#111", fg="#9f9")
        self.log_text.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)

        # ---- 顶部：cron + 提示词（横跨整宽）----
        top = ttk.Frame(root_frm)
        top.pack(side=tk.TOP, fill=tk.X, padx=12, pady=(8, 4))

        ttk.Label(top, text="Cron 表达式（5 字段：分 时 日 月 周）").pack(anchor=tk.W)
        self.cron_var = tk.StringVar(value=self.cfg["cron"])
        ttk.Entry(top, textvariable=self.cron_var).pack(fill=tk.X, pady=(2, 2))
        ttk.Label(
            top,
            text="例：0 9 * * * → 每天 09:00；*/30 * * * * → 每 30 分钟；0 8,20 * * * → 每天 08:00 与 20:00",
            foreground="#666",
        ).pack(anchor=tk.W)

        ttk.Label(
            top, text="提示词（核心意图；下方勾选的维度由 LLM 随机生成并附加）"
        ).pack(anchor=tk.W, pady=(6, 0))
        self.prompt_text = tk.Text(top, height=4, wrap=tk.WORD)
        self.prompt_text.insert("1.0", self.cfg["prompt"])
        self.prompt_text.pack(fill=tk.X, pady=(2, 0))

        # ---- 中间：两列 grid 布局 ----
        cols = ttk.Frame(root_frm)
        cols.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=8, pady=4)
        cols.columnconfigure(0, weight=1, uniform="col")
        cols.columnconfigure(1, weight=1, uniform="col")

        left = ttk.Frame(cols)
        right = ttk.Frame(cols)
        left.grid(row=0, column=0, sticky="nsew", padx=4)
        right.grid(row=0, column=1, sticky="nsew", padx=4)

        # ---- 左列 ----
        # 保存路径
        path_box = ttk.LabelFrame(left, text="保存路径与显示模式")
        path_box.pack(fill=tk.X, pady=4)
        row_path = ttk.Frame(path_box)
        row_path.pack(fill=tk.X, padx=8, pady=(6, 2))
        self.save_dir_var = tk.StringVar(value=self.cfg["save_dir"])
        ttk.Entry(row_path, textvariable=self.save_dir_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True
        )
        ttk.Button(row_path, text="选择…", command=self._browse_dir).pack(side=tk.LEFT, padx=4)

        row_style = ttk.Frame(path_box)
        row_style.pack(fill=tk.X, padx=8, pady=(2, 8))
        ttk.Label(row_style, text="显示模式").pack(side=tk.LEFT)
        self.style_var = tk.StringVar(value=self.cfg.get("wallpaper_style", "fill"))
        ttk.Combobox(
            row_style, textvariable=self.style_var,
            values=list(WALLPAPER_STYLE_MAP.keys()),
            state="readonly", width=12,
        ).pack(side=tk.LEFT, padx=(6, 0))

        # OpenAI API
        ai_box = ttk.LabelFrame(left, text="OpenAI API")
        ai_box.pack(fill=tk.X, pady=4)

        ttk.Label(
            ai_box, text="API Key（sk-...，仅本机存储于 %APPDATA%/GptWallpaperTray/config.json）"
        ).pack(anchor=tk.W, padx=8, pady=(6, 0))
        self.api_key_var = tk.StringVar(value=self.cfg.get("openai_api_key", ""))
        self.api_key_entry = ttk.Entry(ai_box, textvariable=self.api_key_var, show="*")
        self.api_key_entry.pack(fill=tk.X, padx=8, pady=4)

        self.show_key_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            ai_box, text="显示 Key", variable=self.show_key_var,
            command=self._toggle_key_visibility,
        ).pack(anchor=tk.W, padx=8)

        row_chat = ttk.Frame(ai_box)
        row_chat.pack(fill=tk.X, padx=8, pady=4)
        ttk.Label(row_chat, text="LLM 模型").pack(side=tk.LEFT)
        self.chat_model_var = tk.StringVar(
            value=self.cfg.get("openai_chat_model", DEFAULT_OPENAI_CHAT_MODEL)
        )
        ttk.Entry(row_chat, textvariable=self.chat_model_var, width=22).pack(
            side=tk.LEFT, padx=(6, 0)
        )

        row_m = ttk.Frame(ai_box)
        row_m.pack(fill=tk.X, padx=8, pady=4)
        ttk.Label(row_m, text="生图模型").pack(side=tk.LEFT)
        self.model_var = tk.StringVar(value=self.cfg.get("openai_model", DEFAULT_OPENAI_MODEL))
        ttk.Entry(row_m, textvariable=self.model_var, width=18).pack(
            side=tk.LEFT, padx=(6, 0)
        )

        row_sz = ttk.Frame(ai_box)
        row_sz.pack(fill=tk.X, padx=8, pady=(4, 8))
        ttk.Label(row_sz, text="尺寸").pack(side=tk.LEFT)
        self.size_var = tk.StringVar(value=self.cfg.get("openai_size", DEFAULT_OPENAI_SIZE))
        ttk.Combobox(
            row_sz, textvariable=self.size_var, values=OPENAI_SIZES,
            state="readonly", width=12,
        ).pack(side=tk.LEFT, padx=(6, 16))
        ttk.Label(row_sz, text="质量").pack(side=tk.LEFT)
        self.quality_var = tk.StringVar(
            value=self.cfg.get("openai_quality", DEFAULT_OPENAI_QUALITY)
        )
        ttk.Combobox(
            row_sz, textvariable=self.quality_var, values=OPENAI_QUALITIES,
            state="readonly", width=8,
        ).pack(side=tk.LEFT, padx=6)

        ttk.Label(
            ai_box,
            text=f"出图后会自动中心裁切为 16:9 并 LANCZOS 缩放到 "
                 f"{WALLPAPER_TARGET_W}x{WALLPAPER_TARGET_H}。1536x1024 失真最小，推荐使用。",
            foreground="#666", wraplength=420, justify=tk.LEFT,
        ).pack(anchor=tk.W, padx=8, pady=(0, 6))

        # 网络代理
        proxy_box = ttk.LabelFrame(left, text="网络代理（Clash 等本地代理）")
        proxy_box.pack(fill=tk.X, pady=4)

        self.proxy_enabled_var = tk.BooleanVar(value=bool(self.cfg.get("proxy_enabled", True)))
        ttk.Checkbutton(
            proxy_box,
            text="启用代理（系统代理关闭时，经本地 SOCKS5/HTTP 访问 OpenAI）",
            variable=self.proxy_enabled_var,
        ).pack(anchor=tk.W, padx=8, pady=(6, 2))

        row_p1 = ttk.Frame(proxy_box)
        row_p1.pack(fill=tk.X, padx=8, pady=2)
        ttk.Label(row_p1, text="类型").pack(side=tk.LEFT)
        self.proxy_type_var = tk.StringVar(value=self.cfg.get("proxy_type", DEFAULT_PROXY_TYPE))
        ttk.Combobox(
            row_p1, textvariable=self.proxy_type_var, values=PROXY_TYPES,
            state="readonly", width=8,
        ).pack(side=tk.LEFT, padx=(6, 16))
        ttk.Label(row_p1, text="主机").pack(side=tk.LEFT)
        self.proxy_host_var = tk.StringVar(value=self.cfg.get("proxy_host", DEFAULT_PROXY_HOST))
        ttk.Entry(row_p1, textvariable=self.proxy_host_var, width=14).pack(
            side=tk.LEFT, padx=(6, 16)
        )
        ttk.Label(row_p1, text="端口").pack(side=tk.LEFT)
        self.proxy_port_var = tk.StringVar(value=str(self.cfg.get("proxy_port", DEFAULT_PROXY_PORT)))
        ttk.Entry(row_p1, textvariable=self.proxy_port_var, width=6).pack(
            side=tk.LEFT, padx=6
        )

        ttk.Label(
            proxy_box,
            text=f"默认 {DEFAULT_PROXY_TYPE} {DEFAULT_PROXY_HOST}:{DEFAULT_PROXY_PORT}"
                 f"（Clash Verge 的 mixed-port）。请求超时 {DEFAULT_OPENAI_TIMEOUT} 秒。",
            foreground="#666", wraplength=420, justify=tk.LEFT,
        ).pack(anchor=tk.W, padx=8, pady=(0, 6))

        # ---- 右列 ----
        # 随机维度
        dim_box = ttk.LabelFrame(right, text="随机维度（防止题材重复；由 LLM 额外生成）")
        dim_box.pack(fill=tk.BOTH, expand=True, pady=4)

        ttk.Label(
            dim_box,
            text="勾选哪些维度，LLM 就生成哪些；下次生成会鼓励开新标签、回避高频已有标签。",
            foreground="#666", wraplength=420, justify=tk.LEFT,
        ).pack(anchor=tk.W, padx=8, pady=(6, 2))

        self.dim_vars: dict = {}
        self.dim_hist_labels: dict = {}
        saved_dim = self.cfg.get("dim_enabled") or {}
        history = self.cfg.get("tag_history") or {}
        for d in DIMENSION_OPTIONS:
            line = ttk.Frame(dim_box)
            line.pack(fill=tk.X, padx=8, pady=1)
            default_val = DEFAULT_DIM_ENABLED.get(d["key"], False)
            var = tk.BooleanVar(value=bool(saved_dim.get(d["key"], default_val)))
            self.dim_vars[d["key"]] = var
            ttk.Checkbutton(
                line, text=f"{d['label']}  ({d['hint']})", variable=var,
            ).pack(anchor=tk.W)
            hist_lbl = ttk.Label(line, text="", foreground="#888")
            hist_lbl.pack(anchor=tk.W, padx=(22, 0))
            self.dim_hist_labels[d["key"]] = hist_lbl

        hist_btn_row = ttk.Frame(dim_box)
        hist_btn_row.pack(fill=tk.X, padx=8, pady=(4, 8))
        ttk.Button(
            hist_btn_row, text="查看完整历史", command=self._show_tag_history
        ).pack(side=tk.LEFT, padx=2)
        ttk.Button(
            hist_btn_row, text="清空历史", command=self._clear_tag_history
        ).pack(side=tk.LEFT, padx=2)

        self._refresh_dim_history_labels(history)

    def _browse_dir(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.save_dir_var.get() or str(Path.home()))
        if chosen:
            self.save_dir_var.set(chosen)

    def _toggle_key_visibility(self) -> None:
        self.api_key_entry.configure(show="" if self.show_key_var.get() else "*")

    def _log(self, msg: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        line = f"[{stamp}] {msg}\n"
        try:
            self.log_text.configure(state=tk.NORMAL)
            self.log_text.insert(tk.END, line)
            self.log_text.see(tk.END)
            self.log_text.configure(state=tk.DISABLED)
        except Exception:
            pass
        print(line, end="")

    # --------------------------- tag history ---------------------------

    def _refresh_dim_history_labels(self, history: Optional[dict] = None) -> None:
        history = history if history is not None else (self.cfg.get("tag_history") or {})
        for key, lbl in self.dim_hist_labels.items():
            bucket = history.get(key) or {}
            if not bucket:
                lbl.configure(text="历史: 0 项")
                continue
            top = sorted(bucket.items(), key=lambda x: (-x[1], x[0]))[:3]
            preview = "、".join(f"{t}×{c}" for t, c in top)
            total = sum(bucket.values())
            lbl.configure(text=f"历史 {len(bucket)} 项 / 累计 {total} 次：{preview}")

    def _show_tag_history(self) -> None:
        history = self.cfg.get("tag_history") or {}
        lines = []
        for d in DIMENSION_OPTIONS:
            bucket = history.get(d["key"]) or {}
            lines.append(f"== {d['label']} ({d['key']}) - 共 {len(bucket)} 项 ==")
            if not bucket:
                lines.append("  （暂无）")
            else:
                for tag, cnt in sorted(bucket.items(), key=lambda x: (-x[1], x[0])):
                    lines.append(f"  {tag} × {cnt}")
            lines.append("")
        messagebox.showinfo("关键词标签历史", "\n".join(lines).strip() or "（暂无历史）")

    def _clear_tag_history(self) -> None:
        if not messagebox.askyesno("清空历史", "确认清空所有维度的标签历史？\n此操作不可恢复。"):
            return
        self.cfg["tag_history"] = {k: {} for k in DIMENSION_KEYS}
        try:
            save_config(self.cfg)
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc))
            return
        self._refresh_dim_history_labels(self.cfg["tag_history"])
        self._log("[config] 标签历史已清空")

    # --------------------------- actions ---------------------------

    def _collect_cfg(self) -> dict:
        try:
            proxy_port = int(self.proxy_port_var.get().strip() or DEFAULT_PROXY_PORT)
        except ValueError:
            proxy_port = DEFAULT_PROXY_PORT
        dim_enabled = {k: bool(v.get()) for k, v in self.dim_vars.items()}
        return {
            "cron": self.cron_var.get().strip(),
            "prompt": self.prompt_text.get("1.0", tk.END).strip(),
            "save_dir": self.save_dir_var.get().strip(),
            "wallpaper_style": self.style_var.get().strip() or "fill",
            "openai_api_key": self.api_key_var.get().strip(),
            "openai_chat_model": self.chat_model_var.get().strip() or DEFAULT_OPENAI_CHAT_MODEL,
            "dim_enabled": dim_enabled,
            # 历史不是 UI 控件来源，但要随保存保持，避免被覆盖
            "tag_history": dict(self.cfg.get("tag_history") or {}),
            "openai_model": self.model_var.get().strip() or DEFAULT_OPENAI_MODEL,
            "openai_size": self.size_var.get().strip() or DEFAULT_OPENAI_SIZE,
            "openai_quality": self.quality_var.get().strip() or DEFAULT_OPENAI_QUALITY,
            "proxy_enabled": bool(self.proxy_enabled_var.get()),
            "proxy_type": self.proxy_type_var.get().strip() or DEFAULT_PROXY_TYPE,
            "proxy_host": self.proxy_host_var.get().strip() or DEFAULT_PROXY_HOST,
            "proxy_port": proxy_port,
        }

    def save_and_hide(self) -> None:
        new_cfg = self._collect_cfg()
        try:
            CronTrigger.from_crontab(new_cfg["cron"])
        except Exception as exc:
            messagebox.showerror("Cron 表达式无效", str(exc))
            return
        if not new_cfg["prompt"]:
            messagebox.showerror("提示词为空", "请填写提示词")
            return
        if not new_cfg["save_dir"]:
            messagebox.showerror("保存路径为空", "请选择壁纸保存目录")
            return
        if not new_cfg["openai_api_key"]:
            messagebox.showerror("OpenAI API Key 为空", "请填写 OpenAI API Key")
            return
        if any(new_cfg["dim_enabled"].values()) and not new_cfg["openai_chat_model"]:
            messagebox.showerror("LLM 模型为空", "勾选任意随机维度时请填写 LLM 模型名")
            return
        if new_cfg["openai_size"] not in OPENAI_SIZES:
            messagebox.showerror("尺寸不合法", f"请选择 {OPENAI_SIZES} 之一")
            return
        if new_cfg["openai_quality"] not in OPENAI_QUALITIES:
            messagebox.showerror("质量不合法", f"请选择 {OPENAI_QUALITIES} 之一")
            return
        if new_cfg["proxy_enabled"]:
            if new_cfg["proxy_type"] not in PROXY_TYPES:
                messagebox.showerror("代理类型不合法", f"请选择 {PROXY_TYPES} 之一")
                return
            try:
                port = int(new_cfg["proxy_port"])
                if not (1 <= port <= 65535):
                    raise ValueError("port out of range")
            except (ValueError, TypeError):
                messagebox.showerror("代理端口不合法", "端口应为 1-65535 的整数")
                return
            try:
                _build_proxy_url(
                    new_cfg["proxy_type"], new_cfg["proxy_host"], new_cfg["proxy_port"]
                )
            except ValueError as exc:
                messagebox.showerror("代理配置无效", str(exc))
                return
        try:
            Path(new_cfg["save_dir"]).mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            messagebox.showerror("保存路径无法创建", str(exc))
            return

        self.cfg = new_cfg
        save_config(self.cfg)
        msg = self.scheduler.apply_cron(self.cfg["cron"])
        self._log(f"[config] saved. {msg}")
        self.hide_window()

    def hide_window(self) -> None:
        self.root.withdraw()

    def show_window(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def trigger_run_async(self) -> None:
        """Run the pipeline in a daemon thread so the UI/scheduler stay responsive."""
        threading.Thread(target=self._run_pipeline_safe, daemon=True).start()

    def _run_pipeline_safe(self) -> None:
        self._log("[run] starting wallpaper generation ...")
        cfg_snapshot = dict(self.cfg)
        try:
            result = run_pipeline(
                cfg_snapshot,
                log=self._log,
                on_history_update=self._on_history_updated,
            )
        except Exception as exc:
            result = {"ok": False, "error": f"unhandled: {exc}"}
        if result.get("ok"):
            self._log(f"[run] success -> {result.get('file')}")
        else:
            self._log(f"[run] FAILED: {result.get('error')}")

    def _on_history_updated(self, new_history: dict) -> None:
        """Persist incremented tag-history back to config.json and refresh UI."""
        self.cfg["tag_history"] = new_history
        try:
            save_config(self.cfg)
        except Exception as exc:
            self._log(f"[run] 保存历史失败（仅本次未落盘）: {exc}")
        try:
            self.root.after(0, lambda: self._refresh_dim_history_labels(new_history))
        except Exception:
            pass

    # --------------------------- tray ---------------------------

    def _tray_open(self, _icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        self.root.after(0, self.show_window)

    def _tray_run_now(self, _icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        self.root.after(0, self.trigger_run_async)

    def _tray_quit(self, _icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        self.root.after(0, self.quit_app)

    def quit_app(self) -> None:
        self._log("[shutdown] quitting ...")
        try:
            self.scheduler.shutdown()
        except Exception:
            pass
        try:
            self.icon.stop()
        except Exception:
            pass
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass

    # --------------------------- main loop ---------------------------

    def run(self) -> None:
        threading.Thread(target=self.icon.run, daemon=True).start()
        self.root.mainloop()


def main() -> int:
    if sys.platform != "win32":
        print(f"This app is Windows-only (current: {sys.platform}).", file=sys.stderr)
        return 1
    app = TrayApp()
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
