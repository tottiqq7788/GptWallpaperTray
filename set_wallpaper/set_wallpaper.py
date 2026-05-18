"""Set the Windows desktop wallpaper from a local image file.

Core idea:
    Call user32.dll's `SystemParametersInfoW(SPI_SETDESKWALLPAPER, ...)` via
    ctypes, which is the same syntax the OS itself uses when you change the
    wallpaper through the Settings UI. The change is persisted to the registry
    (`HKCU\\Control Panel\\Desktop`) and broadcast immediately, so no logoff
    or reboot is required.

Features:
    - Set wallpaper to any local image (PNG / JPG / BMP).
    - Pick a display style: fill / fit / stretch / tile / center / span.
    - Optional --resize WxH to LANCZOS-resample the image before applying
      (uses Pillow if available; silently skipped if Pillow is missing).
    - Optional --to-jpg to convert PNG/other formats to JPG first, which is
      the most compatible format for older Windows versions.
    - Usable from CLI or as a library (`from set_wallpaper import set_wallpaper`).

Examples:
    python set_wallpaper.py "E:/path/to/pic.png"
    python set_wallpaper.py "E:/path/to/pic.png" --style fit
    python set_wallpaper.py "E:/path/to/pic.png" --resize 1920x1080
    python set_wallpaper.py "E:/path/to/pic.png" --resize 1920x1080 --to-jpg
"""

from __future__ import annotations

import argparse
import ctypes
import os
import platform
import sys
from pathlib import Path
from typing import Optional, Tuple


SPI_SETDESKWALLPAPER = 0x0014
SPIF_UPDATEINIFILE = 0x01
SPIF_SENDCHANGE = 0x02

DESKTOP_REG_PATH = r"Control Panel\Desktop"

STYLE_MAP = {
    "fill":    ("10", "0"),
    "fit":     ("6",  "0"),
    "stretch": ("2",  "0"),
    "tile":    ("0",  "1"),
    "center":  ("0",  "0"),
    "span":    ("22", "0"),
}


def _assert_windows() -> None:
    if platform.system() != "Windows":
        raise RuntimeError(
            f"set_wallpaper only supports Windows, current OS: {platform.system()}"
        )


def _parse_size(text: str) -> Tuple[int, int]:
    """Parse a size string like '1920x1080' into (1920, 1080)."""
    sep = "x" if "x" in text.lower() else "*"
    parts = text.lower().split(sep)
    if len(parts) != 2:
        raise ValueError(f"invalid size: {text!r}, expected like '1920x1080'")
    w, h = int(parts[0]), int(parts[1])
    if w <= 0 or h <= 0:
        raise ValueError(f"size must be positive: {text!r}")
    return w, h


def _resize_image(src: Path, size: Tuple[int, int]) -> Path:
    """Return a resized copy of `src` next to it; falls back to src on error."""
    try:
        from PIL import Image
    except ImportError:
        print("[warn] Pillow not installed; skipping --resize. "
              "Install with: pip install Pillow")
        return src

    w, h = size
    dst = src.with_name(f"{src.stem}__{w}x{h}{src.suffix}")
    img = Image.open(src).convert("RGB").resize((w, h), Image.LANCZOS)
    img.save(dst, optimize=True)
    print(f"[resize] {src.name} -> {dst.name} ({w}x{h})")
    return dst


def _to_jpg(src: Path, quality: int = 95) -> Path:
    """Convert any image to a JPG copy next to the original."""
    try:
        from PIL import Image
    except ImportError:
        print("[warn] Pillow not installed; skipping --to-jpg. "
              "Install with: pip install Pillow")
        return src

    if src.suffix.lower() in {".jpg", ".jpeg"}:
        return src
    dst = src.with_suffix(".jpg")
    Image.open(src).convert("RGB").save(dst, "JPEG", quality=quality, optimize=True)
    print(f"[convert] {src.name} -> {dst.name}")
    return dst


def _apply_style(style: str) -> None:
    """Write WallpaperStyle / TileWallpaper to the registry."""
    import winreg

    if style not in STYLE_MAP:
        raise ValueError(
            f"unknown style: {style!r}. Choose from: {sorted(STYLE_MAP)}"
        )
    wp_style, tile = STYLE_MAP[style]
    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER, DESKTOP_REG_PATH, 0, winreg.KEY_SET_VALUE
    ) as key:
        winreg.SetValueEx(key, "WallpaperStyle", 0, winreg.REG_SZ, wp_style)
        winreg.SetValueEx(key, "TileWallpaper",  0, winreg.REG_SZ, tile)
    print(f"[style] {style} -> WallpaperStyle={wp_style}, TileWallpaper={tile}")


def set_wallpaper(
    image_path: str | os.PathLike,
    style: str = "fill",
    resize: Optional[Tuple[int, int]] = None,
    to_jpg: bool = False,
) -> Path:
    """Set the desktop wallpaper to `image_path`.

    Args:
        image_path: Absolute or relative path to a local image file.
        style: One of fill / fit / stretch / tile / center / span. Default: fill.
        resize: Optional (width, height) tuple to LANCZOS-resample first.
        to_jpg: If True, convert the image to JPG before applying.

    Returns:
        Pathlib path of the image that was actually applied (after optional
        resize / format conversion).
    """
    _assert_windows()

    img = Path(image_path).expanduser().resolve()
    if not img.exists():
        raise FileNotFoundError(f"image not found: {img}")
    if not img.is_file():
        raise IsADirectoryError(f"not a file: {img}")

    if resize is not None:
        img = _resize_image(img, resize)
    if to_jpg:
        img = _to_jpg(img)

    _apply_style(style)

    SystemParametersInfoW = ctypes.windll.user32.SystemParametersInfoW
    SystemParametersInfoW.argtypes = [
        ctypes.c_uint,         # uiAction
        ctypes.c_uint,         # uiParam
        ctypes.c_wchar_p,      # pvParam (path)
        ctypes.c_uint,         # fWinIni
    ]
    SystemParametersInfoW.restype = ctypes.c_int

    flags = SPIF_UPDATEINIFILE | SPIF_SENDCHANGE
    ok = SystemParametersInfoW(SPI_SETDESKWALLPAPER, 0, str(img), flags)
    if not ok:
        err = ctypes.get_last_error()
        raise OSError(
            f"SystemParametersInfoW failed (returned 0). GetLastError={err}. "
            f"path={img}"
        )

    print(f"[ok] wallpaper applied: {img}")
    return img


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Set the Windows desktop wallpaper from a local image.",
    )
    parser.add_argument("image", help="Path to the image file.")
    parser.add_argument(
        "--style", choices=sorted(STYLE_MAP), default="fill",
        help="Display mode (default: fill).",
    )
    parser.add_argument(
        "--resize", type=str, default=None,
        help="Resize the image first, e.g. 1920x1080 (requires Pillow).",
    )
    parser.add_argument(
        "--to-jpg", action="store_true",
        help="Convert to JPG before applying (max compatibility).",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    resize = _parse_size(args.resize) if args.resize else None
    try:
        set_wallpaper(
            image_path=args.image,
            style=args.style,
            resize=resize,
            to_jpg=args.to_jpg,
        )
    except Exception as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
