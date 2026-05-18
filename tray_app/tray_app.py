"""GptWallpaperTray
==================

A Windows tray application that periodically:

1. Generates a wallpaper image by calling the oc-gpt-image2 skill
   (`E:\\share\\.totti\\skill\\oc-gpt-image2\\scripts\\batch_generate.py`)
   with a user-configured prompt.
2. Sets the freshly generated image as the desktop wallpaper.
3. Saves a copy of the wallpaper into a user-chosen folder.

UI flow:
- App starts -> tray icon appears in the bottom-right corner.
- Click the tray icon -> the config window opens (cron / prompt / save path).
- Click "Save & Hide" -> config is persisted, schedule is rebuilt, window
  is hidden back into the tray.
- Right-click tray for menu: Open / Run Now / Quit.

This single file is self-contained so PyInstaller can ship it as one .exe.
"""

from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable, Optional

from PIL import Image, ImageDraw
import pystray
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger


APP_NAME = "GptWallpaperTray"
OC_SKILL_BATCH = Path(r"E:\share\.totti\skill\oc-gpt-image2\scripts\batch_generate.py")

DEFAULT_PROMPT = (
    "动漫风格、激烈打斗、强烈动态线条；电影感构图，画面比例严格 16:9（1920x1080），"
    "无水印、无文字。"
)
DEFAULT_CRON = "0 9 * * *"  # Every day at 09:00.
DEFAULT_SAVE_DIR = str(Path.home() / "Pictures" / APP_NAME)
DEFAULT_CHROME_PROFILE = str(
    Path(os.environ.get("LOCALAPPDATA") or str(Path.home())) / APP_NAME / "chrome-profile"
)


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
        "silent": True,
        "chrome_user_data_dir": DEFAULT_CHROME_PROFILE,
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
# oc-gpt-image2 skill loader (dynamic import by absolute path)
# ---------------------------------------------------------------------------

_BG_MODULE_CACHE: Any = None


def _load_batch_generate() -> Optional[Callable]:
    """Dynamically import `batch_generate` from the oc-gpt-image2 skill."""
    global _BG_MODULE_CACHE
    if _BG_MODULE_CACHE is not None:
        return getattr(_BG_MODULE_CACHE, "batch_generate", None)
    if not OC_SKILL_BATCH.exists():
        return None
    spec = importlib.util.spec_from_file_location("oc_batch_generate", str(OC_SKILL_BATCH))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as exc:
        print(f"[loader] failed to import batch_generate: {exc}", file=sys.stderr)
        return None
    _BG_MODULE_CACHE = mod
    return getattr(mod, "batch_generate", None)


# ---------------------------------------------------------------------------
# Pipeline: generate -> set wallpaper -> archive
# ---------------------------------------------------------------------------

def _resize_to_1920x1080(src: Path) -> Path:
    """Resample to exact 1920x1080 with LANCZOS; returns a sibling file."""
    dst = src.with_name(f"{src.stem}__1920x1080{src.suffix}")
    img = Image.open(src).convert("RGB").resize((1920, 1080), Image.LANCZOS)
    img.save(dst, optimize=True)
    return dst


def run_pipeline(cfg: dict, log: Callable[[str], None] = print) -> dict:
    """Generate one wallpaper image and apply it. Returns a status dict."""
    prompt = (cfg.get("prompt") or "").strip()
    save_dir = Path(cfg.get("save_dir") or DEFAULT_SAVE_DIR).expanduser()
    style = cfg.get("wallpaper_style", "fill")
    silent = bool(cfg.get("silent", True))
    chrome_user_data_dir = (cfg.get("chrome_user_data_dir") or "").strip() or None
    if not prompt:
        return {"ok": False, "error": "prompt is empty"}

    save_dir.mkdir(parents=True, exist_ok=True)

    bg = _load_batch_generate()
    if bg is None:
        return {
            "ok": False,
            "error": f"cannot load oc-gpt-image2 skill at {OC_SKILL_BATCH}",
        }

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"wallpaper_{ts}.png"

    with tempfile.TemporaryDirectory(prefix=f"{APP_NAME}_") as tmp:
        tmp_dir = Path(tmp)
        log(f"[pipeline] generating into temp dir: {tmp_dir}")
        log(f"[pipeline] silent={silent}, chrome_profile={chrome_user_data_dir}")

        try:
            summary = bg(
                tasks=[{"prompt": prompt, "filename": filename}],
                out_dir=str(tmp_dir),
                delay=0,
                launch=True,
                close_at_end=True,
                login_wait=0 if silent else 30,
                bridge_timeout=180,
                image_timeout=480,
                silent=silent,
                chrome_user_data_dir=chrome_user_data_dir,
            )
        except Exception as exc:
            return {"ok": False, "error": f"batch_generate crashed: {exc}"}

        if summary.get("failed"):
            reason = summary["failed"][0].get("reason", "unknown")
            return {"ok": False, "error": f"generation failed: {reason}"}

        produced = tmp_dir / filename
        if not produced.exists():
            return {"ok": False, "error": f"expected file not found: {produced}"}

        try:
            resized = _resize_to_1920x1080(produced)
        except Exception as exc:
            log(f"[pipeline] resize failed, using original: {exc}")
            resized = produced

        archived = save_dir / resized.name
        try:
            shutil.copy2(resized, archived)
            log(f"[pipeline] archived: {archived}")
        except Exception as exc:
            return {"ok": False, "error": f"archive copy failed: {exc}"}

        try:
            set_wallpaper(archived, style=style)
            log(f"[pipeline] wallpaper set: {archived}")
        except Exception as exc:
            return {"ok": False, "error": f"set_wallpaper failed: {exc}"}

    return {"ok": True, "file": str(archived)}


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
        """Replace the schedule. Returns next-run-time str on success."""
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
        self.root.geometry("640x760")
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
        pad = {"padx": 12, "pady": 6}

        frm = ttk.Frame(self.root)
        frm.pack(fill=tk.BOTH, expand=True)

        # cron
        ttk.Label(frm, text="Cron 表达式（5 字段：分 时 日 月 周）").pack(anchor=tk.W, **pad)
        self.cron_var = tk.StringVar(value=self.cfg["cron"])
        ttk.Entry(frm, textvariable=self.cron_var).pack(fill=tk.X, **pad)
        ttk.Label(
            frm,
            text="例：0 9 * * *  → 每天 09:00；*/30 * * * * → 每 30 分钟；0 8,20 * * * → 每天 08:00 与 20:00",
            foreground="#666",
        ).pack(anchor=tk.W, padx=12)

        # prompt
        ttk.Label(frm, text="提示词").pack(anchor=tk.W, **pad)
        self.prompt_text = tk.Text(frm, height=8, wrap=tk.WORD)
        self.prompt_text.insert("1.0", self.cfg["prompt"])
        self.prompt_text.pack(fill=tk.BOTH, expand=False, **pad)

        # save dir
        ttk.Label(frm, text="壁纸保存路径").pack(anchor=tk.W, **pad)
        row = ttk.Frame(frm)
        row.pack(fill=tk.X, **pad)
        self.save_dir_var = tk.StringVar(value=self.cfg["save_dir"])
        ttk.Entry(row, textvariable=self.save_dir_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True
        )
        ttk.Button(row, text="选择…", command=self._browse_dir).pack(side=tk.LEFT, padx=4)

        # wallpaper style
        ttk.Label(frm, text="壁纸显示模式").pack(anchor=tk.W, **pad)
        self.style_var = tk.StringVar(value=self.cfg.get("wallpaper_style", "fill"))
        ttk.Combobox(
            frm, textvariable=self.style_var,
            values=list(WALLPAPER_STYLE_MAP.keys()),
            state="readonly",
        ).pack(fill=tk.X, **pad)

        # Chrome 高级选项
        chrome_box = ttk.LabelFrame(frm, text="Chrome 选项（用于隔离主浏览器 + 静默运行）")
        chrome_box.pack(fill=tk.X, padx=12, pady=6)

        self.silent_var = tk.BooleanVar(value=bool(self.cfg.get("silent", True)))
        ttk.Checkbutton(
            chrome_box,
            text="静默运行（Chrome 窗口移到屏幕外，不打扰你）",
            variable=self.silent_var,
        ).pack(anchor=tk.W, padx=8, pady=4)

        ttk.Label(chrome_box, text="专用 Chrome Profile 目录（留空 = 用系统默认 Profile）").pack(
            anchor=tk.W, padx=8, pady=(4, 0)
        )
        c_row = ttk.Frame(chrome_box)
        c_row.pack(fill=tk.X, padx=8, pady=4)
        self.profile_var = tk.StringVar(
            value=self.cfg.get("chrome_user_data_dir") or DEFAULT_CHROME_PROFILE
        )
        ttk.Entry(c_row, textvariable=self.profile_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True
        )
        ttk.Button(c_row, text="选择…", command=self._browse_profile_dir).pack(
            side=tk.LEFT, padx=4
        )

        ttk.Label(
            chrome_box,
            text="配置模式 vs 执行模式：配置模式弹出可见 Chrome 让你登录 / 装扩展；执行模式（cron 触发 + 立即生成）始终静默不可见。",
            foreground="#666",
            wraplength=560,
            justify=tk.LEFT,
        ).pack(anchor=tk.W, padx=8)

        ttk.Button(
            chrome_box,
            text="进入配置模式 - 打开可见 Chrome 完成登录 + 装扩展（一次性）",
            command=self.open_chrome_for_setup,
        ).pack(fill=tk.X, padx=8, pady=(4, 8))

        # buttons
        btns = ttk.Frame(frm)
        btns.pack(fill=tk.X, **pad)
        ttk.Button(btns, text="保存并收回托盘", command=self.save_and_hide).pack(
            side=tk.LEFT, padx=4
        )
        ttk.Button(btns, text="立即生成一次", command=self.trigger_run_async).pack(
            side=tk.LEFT, padx=4
        )
        ttk.Button(btns, text="退出程序", command=self.quit_app).pack(side=tk.RIGHT, padx=4)

        # log
        ttk.Label(frm, text="运行日志").pack(anchor=tk.W, **pad)
        self.log_text = tk.Text(frm, height=8, state=tk.DISABLED, bg="#111", fg="#9f9")
        self.log_text.pack(fill=tk.BOTH, expand=True, **pad)

    def _browse_dir(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.save_dir_var.get() or str(Path.home()))
        if chosen:
            self.save_dir_var.set(chosen)

    def _browse_profile_dir(self) -> None:
        chosen = filedialog.askdirectory(
            initialdir=self.profile_var.get() or str(Path.home())
        )
        if chosen:
            self.profile_var.set(chosen)

    def open_chrome_for_setup(self) -> None:
        """Open Chrome VISIBLY using the dedicated user-data-dir so the user
        can install the opencli Browser Bridge extension and log in to ChatGPT.

        This is the ONLY place we deliberately show Chrome on screen. The
        actual scheduled / manual generation runs always start Chrome with
        silent=True so the user is not disturbed. We open two tabs at once
        (chrome://extensions/ and https://chatgpt.com/) and pop up a guidance
        dialog with the exact steps. We do NOT kill Chrome here — the user
        closes the window themselves after finishing the one-time setup.
        """
        _load_batch_generate()
        mod = _BG_MODULE_CACHE
        if mod is None:
            messagebox.showerror("无法加载 skill",
                                 f"找不到或无法加载：{OC_SKILL_BATCH}")
            return

        chrome_exe = mod._find_chrome()
        if not chrome_exe:
            messagebox.showerror(
                "未找到 Chrome",
                "找不到 Google Chrome 可执行文件，请先安装 Chrome 后重试。"
            )
            return

        profile_dir = self.profile_var.get().strip()
        if not profile_dir:
            messagebox.showerror(
                "Profile 目录为空",
                "请先在「专用 Chrome Profile 目录」中填写一个路径，"
                "然后再点此按钮。"
            )
            return
        try:
            Path(profile_dir).mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            messagebox.showerror("无法创建 Profile 目录", str(exc))
            return

        cmd = [
            chrome_exe,
            "--new-window",
            f"--user-data-dir={profile_dir}",
            "https://chatgpt.com/",
            "chrome://extensions/",
        ]
        try:
            subprocess.Popen(cmd)
        except Exception as exc:
            messagebox.showerror("启动 Chrome 失败", str(exc))
            return

        self._log(f"[setup] 已可见打开 Chrome (profile={profile_dir})")
        self._log("[setup] 等待你完成登录 + 装扩展，然后手动关闭 Chrome")

        messagebox.showinfo(
            "配置模式：Chrome 已可见打开",
            "已用专用 Profile 打开 Chrome，请在弹出的窗口完成以下两件事：\n\n"
            "① 切到【chatgpt.com】标签页 → 登录你的 ChatGPT 账户\n"
            "   （登录后保持页面打开即可）\n\n"
            "② 切到【chrome://extensions/】标签页 →\n"
            "   右上角打开「开发者模式」→ 点「加载已解压的扩展程序」→\n"
            "   选择 opencli Browser Bridge 扩展所在文件夹\n\n"
            "③ 全部完成后，请手动关闭整个 Chrome 窗口。\n\n"
            "之后所有自动 / 手动生成任务都会用这个 Profile 静默运行，"
            "不再需要可见窗口。"
        )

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

    # --------------------------- actions ---------------------------

    def _collect_cfg(self) -> dict:
        return {
            "cron": self.cron_var.get().strip(),
            "prompt": self.prompt_text.get("1.0", tk.END).strip(),
            "save_dir": self.save_dir_var.get().strip(),
            "wallpaper_style": self.style_var.get().strip() or "fill",
            "silent": bool(self.silent_var.get()),
            "chrome_user_data_dir": self.profile_var.get().strip(),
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
            result = run_pipeline(cfg_snapshot, log=self._log)
        except Exception as exc:
            result = {"ok": False, "error": f"unhandled: {exc}"}
        if result.get("ok"):
            self._log(f"[run] success -> {result.get('file')}")
        else:
            self._log(f"[run] FAILED: {result.get('error')}")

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
