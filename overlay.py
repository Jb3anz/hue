"""Click-through transparent cyan highlight ring overlay for H.U.E. Mini-Skydive.

Flashes a crisp targeting ring + short label directly on the Windows desktop
where H.U.E. points or clicks, then auto-hides cleanly without stealing focus
or blocking mouse clicks.
"""
import ctypes
import tkinter as tk

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE = 0x08000000
_TRANS_KEY = "#010101"


def show_ring(root: tk.Tk, x: int, y: int, label: str = "", duration_ms: int = 1200):
    """Show a non-blocking cyan target ring centered at desktop pixel (x, y)."""
    w, h = 140, 110
    left = max(0, int(x - w // 2))
    top = max(0, int(y - h // 2))

    win = tk.Toplevel(root)
    win.overrideredirect(True)
    win.attributes("-topmost", True)
    win.attributes("-transparentcolor", _TRANS_KEY)
    win.configure(bg=_TRANS_KEY)
    win.geometry(f"{w}x{h}+{left}+{top}")

    canvas = tk.Canvas(win, width=w, height=h, bg=_TRANS_KEY, highlightthickness=0, bd=0)
    canvas.pack()

    cx, cy = w // 2, h // 2
    r_out, r_in = 28, 16
    canvas.create_oval(cx - r_out, cy - r_out, cx + r_out, cy + r_out, outline="#22d3ee", width=3)
    canvas.create_oval(cx - r_in, cy - r_in, cx + r_in, cy + r_in, outline="#e6edf3", width=1)
    canvas.create_oval(cx - 3, cy - 3, cx + 3, cy + 3, fill="#22d3ee", outline="")
    if label:
        canvas.create_rectangle(cx - 56, cy + r_out + 4, cx + 56, cy + r_out + 22, fill="#0d1117", outline="#22d3ee", width=1)
        canvas.create_text(cx, cy + r_out + 13, text=label[:18], fill="#22d3ee", font=("Consolas", 8, "bold"))

    # Make overlay truly click-through on Windows so clicks pass straight to underlying app
    win.update_idletasks()
    try:
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE)
    except Exception:
        pass

    win.after(duration_ms, lambda: win.winfo_exists() and win.destroy())
