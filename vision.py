"""Vision capture & glare-correction module for H.U.E. (OpenCV + Pillow + Win32 GDI).

Features:
- Screen capture via fast Win32 GDI (zero antivirus false positives)
- Webcam capture via OpenCV DirectShow/MSMF with proper auto-exposure warm-up
  (waits until exposure settles instead of snapping frame #4 washed out!)
- Real anti-glare & low-light pipeline using OpenCV:
  1. Soft highlight roll-off (pulls blown-out window/screen glare down smoothly)
  2. LAB-space CLAHE (balances harsh shadows + bright spots without wrecking color)
  3. Subtle exposure/gamma lift when rooms are dim
  4. Saves the last RAW + FIXED frame bytes so the GUI Vision Preview window
     shows the exact image H.U.E. actually saw
- Falls back cleanly to ffmpeg DirectShow if OpenCV can't open the camera
"""
import base64
import ctypes
from ctypes import wintypes
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import zlib

import cv2
import numpy as np

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32

# Explicit 64-bit Win32 handle signatures (prevents OverflowError when HDC/HBITMAP > 32-bit signed!)
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.GetWindowDC.argtypes = [wintypes.HWND]
user32.GetWindowDC.restype = wintypes.HDC
user32.GetDesktopWindow.argtypes = []
user32.GetDesktopWindow.restype = wintypes.HWND
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int

gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.BitBlt.argtypes = [
    wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD,
]
gdi32.BitBlt.restype = wintypes.BOOL
gdi32.GetDIBits.argtypes = [
    wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
    ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT,
]
gdi32.GetDIBits.restype = ctypes.c_int
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.DeleteDC.restype = wintypes.BOOL

try:
    user32.SetProcessDPIAware()
except Exception:
    pass

SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
DIB_RGB_COLORS = 0
BI_RGB = 0

# Public settings (toggled live from Vision Preview window)
glare_fix_enabled = True
exposure_bias = 0.0  # -3.0 .. +3.0 (used only when OpenCV driver supports manual bias)

_state_lock = threading.Lock()
last_raw_jpeg: bytes | None = None
last_fixed_jpeg: bytes | None = None
last_meta: dict = {}
_on_frame_cb = None  # optional fn() notified when a new frame is captured

# Optional live webcam feed state (thread-safe shared latest frame)
_live_stop = threading.Event()
_live_thread: threading.Thread | None = None
_live_lock = threading.Lock()
_live_latest_bgr: np.ndarray | None = None
_live_friendly = "Webcam"
_live_active = threading.Event()

# Optional live desktop screen feed state (Mini-Skydive mode!)
_scr_stop = threading.Event()
_scr_thread: threading.Thread | None = None
_scr_lock = threading.Lock()
_scr_latest_bgr: np.ndarray | None = None
_scr_active = threading.Event()


def set_on_frame(cb):
    global _on_frame_cb
    _on_frame_cb = cb


def _store_last(raw_jpg: bytes, fixed_jpg: bytes, meta: dict):
    global last_raw_jpeg, last_fixed_jpeg, last_meta
    with _state_lock:
        last_raw_jpeg = raw_jpg
        last_fixed_jpeg = fixed_jpg
        last_meta = dict(meta)
    cb = _on_frame_cb
    if cb:
        try:
            cb()
        except Exception:
            pass


def get_last_frames() -> tuple[bytes | None, bytes | None, dict]:
    with _state_lock:
        return last_raw_jpeg, last_fixed_jpeg, dict(last_meta)


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


def _png_chunk(ctype: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


def _encode_png_rgb(width: int, height: int, rgb_rows: list[bytes]) -> bytes:
    raw = b"".join(b"\x00" + row for row in rgb_rows)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(raw, level=4))
        + _png_chunk(b"IEND", b"")
    )


def _resize_bgr(frame: np.ndarray, max_width: int = 960) -> np.ndarray:
    h, w = frame.shape[:2]
    if w <= max_width:
        return frame
    new_h = max(1, int(round(h * (max_width / float(w)))))
    return cv2.resize(frame, (int(max_width), new_h), interpolation=cv2.INTER_AREA)


def _encode_jpg(frame: np.ndarray, quality: int = 86) -> bytes:
    ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    if not ok:
        raise RuntimeError("JPEG encoding failed")
    return buf.tobytes()


def reduce_glare_bgr(frame: np.ndarray) -> tuple[np.ndarray, dict]:
    """OpenCV anti-glare & exposure-balancing pipeline.

    Returns (processed_bgr, stats_dict) where stats reports mean brightness and
    percentage of blown-out (>242) pixels before/after correction.
    """
    img = frame.astype(np.float32) / 255.0
    gray_before = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    mean_before = float(np.mean(gray_before))
    blown_before = float(np.mean(gray_before >= 242) * 100.0)

    # 1. Soft highlight compression (Reinhard-style knee above 0.68)
    #    Pulls bright window/phone glare down while keeping midtones natural.
    if blown_before > 1.5 or float(np.percentile(gray_before, 96)) > 225:
        knee = 0.68
        hi = np.maximum(img - knee, 0.0)
        compressed = knee + (hi / (1.0 + hi * 2.2)) * (1.0 - knee)
        img = np.where(img > knee, compressed, img)

    # 2. Gentle gamma lift only if image is noticeably underexposed
    out_u8 = np.clip(img * 255.0, 0, 255).astype(np.uint8)
    lab = cv2.cvtColor(out_u8, cv2.COLOR_BGR2LAB)
    l_ch, a_ch, b_ch = cv2.split(lab)

    med_l = float(np.median(l_ch))
    if med_l < 95:
        gamma = max(0.62, min(0.92, med_l / 115.0))
        lut = np.array([((i / 255.0) ** gamma) * 255.0 for i in range(256)], dtype=np.uint8)
        l_ch = cv2.LUT(l_ch, lut)

    # 3. CLAHE local contrast on luminance only (preserves natural skin/object color)
    clip = 2.6 if blown_before > 4.0 else 1.8
    clahe = cv2.createCLAHE(clipLimit=clip, tileGridSize=(8, 8))
    l_clahe = clahe.apply(l_ch)
    # Blend CLAHE cleanly so it doesn't look crunchy/HDR-fried
    l_ch = cv2.addWeighted(l_clahe, 0.68, l_ch, 0.32, 0)

    # 4. Suppress bright washed-out ceiling/window highlights gently via bilateral tone smoothing
    merged = cv2.cvtColor(cv2.merge((l_ch, a_ch, b_ch)), cv2.COLOR_LAB2BGR)
    # Slight desaturation only on very bright pixels reduces ugly color-clipped glare
    hsv = cv2.cvtColor(merged, cv2.COLOR_BGR2HSV).astype(np.float32)
    mask = np.clip((hsv[:, :, 2] - 215.0) / 40.0, 0.0, 1.0)
    hsv[:, :, 2] = hsv[:, :, 2] - mask * 26.0
    fixed = cv2.cvtColor(np.clip(hsv, 0, 255).astype(np.uint8), cv2.COLOR_HSV2BGR)

    gray_after = cv2.cvtColor(fixed, cv2.COLOR_BGR2GRAY)
    stats = {
        "mean_before": round(mean_before, 1),
        "mean_after": round(float(np.mean(gray_after)), 1),
        "blown_before_pct": round(blown_before, 1),
        "blown_after_pct": round(float(np.mean(gray_after >= 242) * 100.0), 1),
    }
    return fixed, stats


def _grab_desktop_bgr(max_width: int = 960) -> np.ndarray:
    """Capture primary Windows desktop as resized BGR numpy array via Win32 GDI."""
    src_w = user32.GetSystemMetrics(0)
    src_h = user32.GetSystemMetrics(1)
    if src_w <= 0 or src_h <= 0:
        raise RuntimeError("Invalid screen dimensions")

    hwnd_for_dc = 0
    src_dc = user32.GetDC(0)
    if not src_dc:
        hwnd_for_dc = user32.GetDesktopWindow()
        src_dc = user32.GetWindowDC(hwnd_for_dc)
    if not src_dc:
        raise RuntimeError("No active display context (is Windows screen locked?)")
    mem_dc = gdi32.CreateCompatibleDC(src_dc)
    bmp = gdi32.CreateCompatibleBitmap(src_dc, src_w, src_h)
    old_obj = gdi32.SelectObject(mem_dc, bmp)

    try:
        ok = gdi32.BitBlt(mem_dc, 0, 0, src_w, src_h, src_dc, 0, 0, SRCCOPY | CAPTUREBLT)
        if not ok:
            ok = gdi32.BitBlt(mem_dc, 0, 0, src_w, src_h, src_dc, 0, 0, SRCCOPY)
        if not ok:
            raise RuntimeError("BitBlt failed (screen may be locked, asleep, or on a protected window)")

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = src_w
        bmi.bmiHeader.biHeight = -src_h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        buf_size = src_w * src_h * 4
        bgra = ctypes.create_string_buffer(buf_size)
        if gdi32.GetDIBits(mem_dc, bmp, 0, src_h, bgra, ctypes.byref(bmi), DIB_RGB_COLORS) == 0:
            raise RuntimeError("GetDIBits failed")
        arr = np.frombuffer(bgra.raw, dtype=np.uint8).reshape((src_h, src_w, 4))
        bgr = arr[:, :, :3].copy()
    finally:
        gdi32.SelectObject(mem_dc, old_obj)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(hwnd_for_dc, src_dc)

    return _resize_bgr(bgr, max_width=max_width)


def is_live_screen_running() -> bool:
    return _scr_active.is_set()


def start_live_screen(fps: float = 4.0, max_width: int = 960):
    """Stream live desktop screen frames for Mini-Skydive vision & preview."""
    global _scr_thread
    if _scr_active.is_set():
        return
    # Stop webcam live feed so the preview shows one crisp active stream at a time
    stop_live_webcam()
    _scr_stop.clear()
    _scr_active.set()

    def _loop():
        global _scr_latest_bgr
        interval = 1.0 / max(1.0, float(fps))
        while not _scr_stop.is_set():
            t0 = time.time()
            try:
                bgr = _grab_desktop_bgr(max_width=max_width)
                with _scr_lock:
                    _scr_latest_bgr = bgr
                jpg = _encode_jpg(bgr, quality=76)
                _store_last(jpg, jpg, {
                    "kind": "screen_live",
                    "source": "Desktop",
                    "backend": f"Live Screen ({fps:.0f} FPS)",
                    "ts": time.strftime("%H:%M:%S"),
                })
            except Exception:
                time.sleep(0.25)
                continue
            sleep_left = interval - (time.time() - t0)
            if sleep_left > 0.01:
                time.sleep(sleep_left)
        _scr_active.clear()

    _scr_thread = threading.Thread(target=_loop, daemon=True)
    _scr_thread.start()


def stop_live_screen():
    global _scr_latest_bgr
    _scr_stop.set()
    t = _scr_thread
    if t is not None and t.is_alive():
        t.join(timeout=1.5)
    with _scr_lock:
        _scr_latest_bgr = None
    _scr_active.clear()


def screen_fingerprint(bgr: np.ndarray | None = None) -> np.ndarray:
    """Tiny 32x20 grayscale thumbnail for fast stuck/no-change detection between agent steps."""
    if bgr is None:
        bgr = _grab_desktop_bgr(max_width=320)
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    return cv2.resize(gray, (32, 20), interpolation=cv2.INTER_AREA).astype(np.float32)


def screen_diff(fp_a: np.ndarray | None, fp_b: np.ndarray | None) -> float:
    """Mean absolute pixel diff (0..255). Values < 1.2 mean the screen effectively did not change."""
    if fp_a is None or fp_b is None or fp_a.shape != fp_b.shape:
        return 999.0
    return float(np.mean(np.abs(fp_a - fp_b)))


def capture_screen_som_b64(elements: list[dict] | None = None, max_width: int = 960) -> tuple[str, np.ndarray]:
    """Capture live screen with Set-of-Mark numbered [id] badges + faint 0..1000 edge ticks.

    Returns (jpeg_b64, fingerprint). Keeps Vision Preview clean (does not mutate raw frame).
    """
    bgr = _grab_desktop_bgr(max_width=max_width)
    fp = screen_fingerprint(bgr)
    sw = max(1, int(user32.GetSystemMetrics(0)))
    sh = max(1, int(user32.GetSystemMetrics(1)))
    h, w = bgr.shape[:2]
    sx = w / float(sw)
    sy = h / float(sh)

    overlay = bgr.copy()
    font = cv2.FONT_HERSHEY_SIMPLEX

    # Crisp 0..1000 coordinate ticks every 100 along edges so click_point hits webpage links accurately
    for step in range(100, 1000, 100):
        gx = int(round((step / 1000.0) * w))
        gy = int(round((step / 1000.0) * h))
        major = (step % 200 == 0)
        tlen = 12 if major else 7
        cv2.line(overlay, (gx, 0), (gx, tlen), (0, 220, 255), 1)
        cv2.line(overlay, (0, gy), (tlen, gy), (0, 220, 255), 1)
        if major:
            s = str(step)
            cv2.putText(overlay, s, (gx + 2, 13), font, 0.36, (0, 0, 0), 2, cv2.LINE_AA)
            cv2.putText(overlay, s, (gx + 2, 13), font, 0.36, (0, 230, 255), 1, cv2.LINE_AA)
            cv2.putText(overlay, s, (2, gy + 11), font, 0.36, (0, 0, 0), 2, cv2.LINE_AA)
            cv2.putText(overlay, s, (2, gy + 11), font, 0.36, (0, 230, 255), 1, cv2.LINE_AA)

    # Numbered Set-of-Mark badges for every live UIA control
    if elements:
        for el in elements[:48]:
            l, t, r, b = el["rect"]
            x1 = max(0, min(w - 1, int(round(l * sx))))
            y1 = max(0, min(h - 1, int(round(t * sy))))
            x2 = max(0, min(w - 1, int(round(r * sx))))
            y2 = max(0, min(h - 1, int(round(b * sy))))
            src = el.get("source")
            color = (0, 120, 255) if src == "popup" else ((0, 180, 255) if src == "taskbar" else (60, 220, 120))
            cv2.rectangle(overlay, (x1, y1), (x2, y2), color, 2 if src == "popup" else 1)
            tag = str(el["id"])
            tw = 9 * len(tag) + 6
            bx1 = max(0, min(w - tw - 1, x1))
            by1 = max(0, min(h - 15, y1))
            cv2.rectangle(overlay, (bx1, by1), (bx1 + tw, by1 + 14), (15, 23, 42), -1)
            cv2.rectangle(overlay, (bx1, by1), (bx1 + tw, by1 + 14), color, 1)
            cv2.putText(overlay, tag, (bx1 + 3, by1 + 11), font, 0.36, (255, 255, 255), 1, cv2.LINE_AA)

    jpg = _encode_jpg(overlay, quality=84)
    # Keep Vision Preview updated with the CLEAN raw frame
    raw_jpg = _encode_jpg(bgr, quality=78)
    _store_last(raw_jpg, jpg, {
        "kind": "agent_som",
        "source": "Desktop (SoM)",
        "backend": f"UIA SoM ({len(elements or [])} marks)",
        "ts": time.strftime("%H:%M:%S"),
    })
    return base64.b64encode(jpg).decode("ascii"), fp


def capture_screen_with_grid_b64(max_width: int = 960) -> str:
    """Return latest screen JPEG with a subtle 0..1000 coordinate grid for accurate VLM clicking.

    The raw preview window stays clean — only the copy sent to the model gets the guide grid.
    """
    if _scr_active.is_set():
        with _scr_lock:
            cached = _scr_latest_bgr.copy() if _scr_latest_bgr is not None else None
        bgr = _resize_bgr(cached, max_width=max_width) if cached is not None else _grab_desktop_bgr(max_width=max_width)
    else:
        bgr = _grab_desktop_bgr(max_width=max_width)

    grid = bgr.copy()
    h, w = grid.shape[:2]
    font = cv2.FONT_HERSHEY_SIMPLEX

    def _label(txt: str, px: int, py: int):
        cv2.putText(grid, txt, (px, py), font, 0.42, (0, 0, 0), 2, cv2.LINE_AA)
        cv2.putText(grid, txt, (px, py), font, 0.42, (0, 235, 255), 1, cv2.LINE_AA)

    for step in range(100, 1000, 100):
        gx = int(round((step / 1000.0) * w))
        gy = int(round((step / 1000.0) * h))
        cv2.line(grid, (gx, 0), (gx, h), (0, 220, 255), 1, cv2.LINE_AA)
        cv2.line(grid, (0, gy), (w, gy), (0, 220, 255), 1, cv2.LINE_AA)
        s = str(step)
        # X labels on BOTH top and bottom edges (crucial for taskbar accuracy)
        _label(s, gx + 2, 15)
        _label(s, gx + 2, h - 6)
        # Y labels on BOTH left and right edges
        _label(s, 4, gy - 4)
        _label(s, max(4, w - 34), gy - 4)

    blended = cv2.addWeighted(grid, 0.50, bgr, 0.50, 0)
    return base64.b64encode(_encode_jpg(blended, quality=86)).decode("ascii")


def capture_screen_b64(max_width: int = 960, **_kwargs) -> str:
    """Capture primary Windows screen (instant if Live Screen is ON!) as base64 JPEG."""
    if _scr_active.is_set():
        with _scr_lock:
            cached = _scr_latest_bgr.copy() if _scr_latest_bgr is not None else None
        if cached is not None:
            bgr = _resize_bgr(cached, max_width=max_width)
            jpg_bytes = _encode_jpg(bgr, quality=84)
            _store_last(jpg_bytes, jpg_bytes, {"kind": "screen_live", "source": "Desktop", "backend": "Live Screen", "ts": time.strftime("%H:%M:%S")})
            return base64.b64encode(jpg_bytes).decode("ascii")

    bgr = _grab_desktop_bgr(max_width=max_width)
    jpg_bytes = _encode_jpg(bgr, quality=84)
    _store_last(jpg_bytes, jpg_bytes, {"kind": "screen", "source": "Desktop", "ts": time.strftime("%H:%M:%S")})
    return base64.b64encode(jpg_bytes).decode("ascii")


def load_image_b64(path: str) -> str:
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode("ascii")


def _find_ffmpeg() -> str | None:
    found = shutil.which("ffmpeg")
    if found:
        return found
    for cand in (r"C:\exe_to_path\ffmpeg.exe",):
        if os.path.isfile(cand):
            return cand
    return None


def list_webcams() -> list[tuple[str, str]]:
    """List Windows DirectShow video devices via ffmpeg. Returns [(friendly_name, input_ref)]."""
    ff = _find_ffmpeg()
    if not ff:
        return []
    res = subprocess.run(
        [ff, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
        capture_output=True,
        text=True,
        timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    out = (res.stderr or "") + "\n" + (res.stdout or "")
    devices = []
    pending_name = None
    skip_audio = False
    for line in out.splitlines():
        low = line.lower()
        if "directshow audio devices" in low:
            skip_audio = True
            pending_name = None
            continue
        if "directshow video devices" in low:
            skip_audio = False
            continue
        if "(audio)" in low:
            pending_name = None
            continue
        m_alt = re.search(r'Alternative name\s+"([^"]+)"', line, re.IGNORECASE)
        if m_alt and pending_name and not skip_audio:
            devices.append((pending_name, m_alt.group(1).strip()))
            pending_name = None
            continue
        m = re.search(r'"([^"]+)"\s*\((video|none)\)', line, re.IGNORECASE)
        if m and not skip_audio:
            if pending_name:
                devices.append((pending_name, pending_name))
            pending_name = m.group(1).strip()
    if pending_name:
        devices.append((pending_name, pending_name))
    return devices


def _grab_frame_opencv(cam_index: int = 0, warmup_frames: int = 18) -> np.ndarray | None:
    """Open webcam via OpenCV (DSHOW then MSMF), warm up AE until brightness stabilizes."""
    for backend in (cv2.CAP_DSHOW, cv2.CAP_MSMF, cv2.CAP_ANY):
        cap = cv2.VideoCapture(cam_index, backend)
        if not cap.isOpened():
            cap.release()
            continue
        try:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
            if abs(exposure_bias) > 0.05:
                cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.25)
                cur_exp = cap.get(cv2.CAP_PROP_EXPOSURE)
                if cur_exp != 0:
                    cap.set(cv2.CAP_PROP_EXPOSURE, cur_exp + exposure_bias)
            else:
                cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.75)

            frame = None
            prev_mean = None
            stable_hits = 0
            for i in range(warmup_frames):
                ok, f = cap.read()
                if not ok or f is None:
                    continue
                frame = f
                if i < 6:
                    continue
                cur_mean = float(np.mean(f))
                if prev_mean is not None and abs(cur_mean - prev_mean) < 1.8:
                    stable_hits += 1
                    if stable_hits >= 3:
                        break
                else:
                    stable_hits = 0
                prev_mean = cur_mean
            if frame is not None and frame.size > 0:
                return frame
        finally:
            cap.release()
    return None


def _grab_frame_ffmpeg(cams: list[tuple[str, str]]) -> tuple[np.ndarray, str]:
    ff = _find_ffmpeg()
    if not ff:
        raise RuntimeError("ffmpeg not found on PATH.")
    friendly, alt = cams[0]
    tmp_jpg = tempfile.mktemp(suffix=".jpg")
    last_err = "webcam capture failed"
    try:
        for ref, vf in (
            (alt, "select=eq(n\\,12),scale='min(1280,iw)':-2"),
            (friendly, "select=eq(n\\,12),scale='min(1280,iw)':-2"),
            (alt, "scale='min(1280,iw)':-2"),
        ):
            cmd = [
                ff, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "dshow", "-i", f"video={ref}",
                "-vf", vf, "-frames:v", "1", "-q:v", "2", tmp_jpg,
            ]
            res = subprocess.run(
                cmd, capture_output=True, text=True, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode == 0 and os.path.exists(tmp_jpg) and os.path.getsize(tmp_jpg) >= 500:
                arr = cv2.imread(tmp_jpg)
                if arr is not None:
                    return arr, friendly
            last_err = (res.stderr or "").strip() or last_err
        raise RuntimeError(f"{friendly}: {last_err}")
    finally:
        try:
            if os.path.exists(tmp_jpg):
                os.remove(tmp_jpg)
        except OSError:
            pass


def is_live_running() -> bool:
    return _live_active.is_set()


def stop_all_live():
    stop_live_screen()
    stop_live_webcam()


def start_live_webcam(fps: float = 12.0, max_width: int = 800):
    """Start a continuous background webcam feed for the Vision Preview window.

    When live feed is running, capture_webcam_b64() grabs the latest frame
    instantly (0ms camera open lag!) and never fights the driver.
    """
    global _live_thread, _live_friendly
    if _live_active.is_set():
        return
    stop_live_screen()
    cams = list_webcams()
    _live_friendly = cams[0][0] if cams else "Webcam"
    _live_stop.clear()
    _live_active.set()

    def _loop():
        global _live_latest_bgr
        cap = None
        for backend in (cv2.CAP_DSHOW, cv2.CAP_MSMF, cv2.CAP_ANY):
            c = cv2.VideoCapture(0, backend)
            if c.isOpened():
                cap = c
                break
            c.release()
        if cap is None:
            _live_active.clear()
            return
        try:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
            interval = 1.0 / max(2.0, float(fps))
            last_notify = 0.0
            while not _live_stop.is_set():
                t0 = time.time()
                ok, frame = cap.read()
                if not ok or frame is None:
                    time.sleep(0.05)
                    continue
                small = _resize_bgr(frame, max_width=max_width)
                with _live_lock:
                    _live_latest_bgr = small.copy()

                # Throttle preview updates cleanly so Tk stays silky smooth
                if t0 - last_notify >= interval:
                    last_notify = t0
                    raw_jpg = _encode_jpg(small, quality=76)
                    if glare_fix_enabled:
                        fixed, stats = reduce_glare_bgr(small)
                        fix_jpg = _encode_jpg(fixed, quality=76)
                    else:
                        fix_jpg = raw_jpg
                        stats = {}
                    meta = {
                        "kind": "webcam_live",
                        "source": _live_friendly,
                        "backend": "Live OpenCV",
                        "glare_fix": glare_fix_enabled,
                        "ts": time.strftime("%H:%M:%S"),
                        **stats,
                    }
                    _store_last(raw_jpg, fix_jpg, meta)
                sleep_left = interval - (time.time() - t0)
                if sleep_left > 0.005:
                    time.sleep(sleep_left)
        finally:
            try:
                cap.release()
            except Exception:
                pass
            _live_active.clear()

    _live_thread = threading.Thread(target=_loop, daemon=True)
    _live_thread.start()


def stop_live_webcam():
    """Stop background live feed and release the webcam cleanly."""
    global _live_latest_bgr
    _live_stop.set()
    t = _live_thread
    if t is not None and t.is_alive():
        t.join(timeout=2.0)
    with _live_lock:
        _live_latest_bgr = None
    _live_active.clear()


def capture_webcam_b64(device_name: str | None = None, max_width: int = 960, apply_glare_fix: bool | None = None) -> tuple[str, str]:
    """Capture webcam frame (instant if live feed is ON!), warm up AE, apply CLAHE glare fix.

    Saves RAW + FIXED JPEGs so the Vision Preview window displays exactly what H.U.E. sees.
    Returns (base64_jpeg, display_label).
    """
    # Fast path: grab latest frame straight from the live feed without reopening driver
    if _live_active.is_set():
        with _live_lock:
            live_frame = _live_latest_bgr.copy() if _live_latest_bgr is not None else None
        if live_frame is not None:
            frame = _resize_bgr(live_frame, max_width=max_width)
            raw_jpg = _encode_jpg(frame, quality=86)
            do_fix = glare_fix_enabled if apply_glare_fix is None else bool(apply_glare_fix)
            stats = {}
            if do_fix:
                fixed, stats = reduce_glare_bgr(frame)
                fixed_jpg = _encode_jpg(fixed, quality=86)
                send_jpg = fixed_jpg
            else:
                fixed_jpg = raw_jpg
                send_jpg = raw_jpg
            _store_last(raw_jpg, fixed_jpg, {
                "kind": "webcam_live", "source": _live_friendly, "backend": "Live OpenCV",
                "glare_fix": do_fix, "ts": time.strftime("%H:%M:%S"), **stats,
            })
            return base64.b64encode(send_jpg).decode("ascii"), _live_friendly

    cams = list_webcams()
    friendly = cams[0][0] if cams else "Webcam"
    if device_name and cams:
        for fn, _ in cams:
            if device_name.lower() in fn.lower():
                friendly = fn
                break

    frame = _grab_frame_opencv(0)
    backend_used = "OpenCV"
    if frame is None:
        if not cams:
            raise RuntimeError("No webcam detected (check Windows Camera privacy settings or shutter).")
        frame, friendly = _grab_frame_ffmpeg(cams)
        backend_used = "ffmpeg"

    frame = _resize_bgr(frame, max_width=max_width)
    raw_jpg = _encode_jpg(frame, quality=86)

    do_fix = glare_fix_enabled if apply_glare_fix is None else bool(apply_glare_fix)
    stats = {}
    if do_fix:
        fixed, stats = reduce_glare_bgr(frame)
        fixed_jpg = _encode_jpg(fixed, quality=86)
        send_jpg = fixed_jpg
    else:
        fixed_jpg = raw_jpg
        send_jpg = raw_jpg

    meta = {
        "kind": "webcam",
        "source": friendly,
        "backend": backend_used,
        "glare_fix": do_fix,
        "ts": time.strftime("%H:%M:%S"),
        **stats,
    }
    _store_last(raw_jpg, fixed_jpg, meta)
    return base64.b64encode(send_jpg).decode("ascii"), friendly
