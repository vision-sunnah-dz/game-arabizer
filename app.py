"""Translator dz — live EN->AR overlay translator for PC games (Windows).

Watches only the dialogue region, OCRs English when it changes, translates
online to Arabic (Google, free, with cache), shows Arabic as a sticker
overlay on top of the game. Game must be Windowed/Borderless.
"""
import os
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk

from core import (SCAN_TOP_PCT, TranslationCache, choose_dialogue_region,
                  frame_changed, normalize_text, text_is_new)


def app_dir() -> str:
    """Folder for cache.json: beside the exe when frozen, else script dir.
    Falls back to %APPDATA%\\Translator-dz if not writable."""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    try:
        probe = os.path.join(base, ".write_probe")
        with open(probe, "w") as f:
            f.write("x")
        os.remove(probe)
        return base
    except Exception:
        fallback = os.path.join(os.environ.get("APPDATA", base), "Translator-dz")
        os.makedirs(fallback, exist_ok=True)
        return fallback


CACHE_PATH = os.path.join(app_dir(), "cache.json")


def resource_path(name: str) -> str:
    """Bundled resource path (PyInstaller onefile extracts to sys._MEIPASS)."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)

VERSION = "0.1.4"

# Dark navy / green palette (approved v0.1.4 mockup)
BG = "#0a111e"
CARD = "#101c2e"
CARD2 = "#16263c"
BORDER = "#1f3a2e"
TEXT = "#eef3f8"
MUTED = "#9db2c6"
ACCENT = "#16b364"
ACCENT_D = "#0e8a4c"
ACCENT_BRIGHT = "#22c55e"
GOLD = "#f5c542"
DANGER = "#ef4444"

PRESETS = {
    "حوار سفلي (افتراضي)": (10, 78, 80, 18),
    "ترجمة مرئية سفلية": (15, 85, 70, 12),
    "نصف سفلي": (5, 55, 90, 40),
    "حوار علوي": (10, 4, 80, 18),
    "وسط الشاشة": (15, 40, 70, 20),
}


def shape_arabic(text: str) -> str:
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display
        return get_display(arabic_reshaper.reshape(text))
    except Exception:
        return text


class OcrEngine:
    def __init__(self):
        self.engine = None
        self.name = "غير متوفر"
        try:
            from rapidocr_onnxruntime import RapidOCR
            self.engine = RapidOCR()
            self.name = "RapidOCR"
            return
        except Exception:
            pass
        try:
            import pytesseract  # noqa: F401
            self.engine = "tesseract"
            self.name = "Tesseract"
        except Exception:
            self.engine = None

    def read_blocks(self, pil_image):
        """OCR blocks with positions: dicts x/y/w/h/text/confidence (pixels
        inside pil_image). Empty list if engine unavailable."""
        if self.engine is None:
            return []
        if self.engine == "tesseract":
            import pytesseract
            data = pytesseract.image_to_data(
                pil_image, lang="eng",
                output_type=pytesseract.Output.DICT)
            blocks = []
            for i, text in enumerate(data.get("text", [])):
                text = (text or "").strip()
                try:
                    conf = float(data["conf"][i]) / 100.0
                except Exception:
                    conf = 0.0
                if text:
                    blocks.append({"x": data["left"][i], "y": data["top"][i],
                                   "w": data["width"][i], "h": data["height"][i],
                                   "text": text, "confidence": conf})
            return blocks
        import numpy as np
        result, _ = self.engine(np.array(pil_image))
        blocks = []
        for item in result or []:
            if not item or len(item) < 2:
                continue
            box, text = item[0], (item[1] or "").strip()
            conf = float(item[2]) if len(item) > 2 else 0.75
            if not text or not box:
                continue
            xs = [p[0] for p in box]
            ys = [p[1] for p in box]
            blocks.append({"x": min(xs), "y": min(ys),
                           "w": max(xs) - min(xs), "h": max(ys) - min(ys),
                           "text": text, "confidence": conf})
        blocks.sort(key=lambda b: (b["y"], b["x"]))
        return blocks

    def read(self, pil_image) -> str:
        return " ".join(b["text"] for b in self.read_blocks(pil_image)).strip()


class Translator:
    """English -> Arabic only (for now), free Google engine + cache."""

    def __init__(self, cache: TranslationCache):
        self.cache = cache
        self._google = None
        self.hits = 0
        self.misses = 0

    def translate(self, text: str):
        cached = self.cache.get(text)
        if cached:
            self.hits += 1
            return cached, True
        self.misses += 1
        if self._google is None:
            from deep_translator import GoogleTranslator
            self._google = GoogleTranslator(source="en", target="ar")
        arabic = self._google.translate(text)
        if arabic:
            self.cache.put(text, arabic)
        return arabic or "", False


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("Translator dz")
        try:
            root.iconphoto(True, tk.PhotoImage(file=resource_path("icon.png")))
        except Exception:
            pass
        root.geometry("980x700")
        root.minsize(900, 620)
        root.configure(bg=BG)
        root.attributes("-topmost", True)

        self.cache = TranslationCache(CACHE_PATH)
        self.ocr = OcrEngine()
        self.translator = Translator(self.cache)
        self.running = False
        self.worker = None
        self.last_frame = None
        self.last_text = ""
        self.region = PRESETS["حوار سفلي (افتراضي)"]
        self.auto_region = tk.BooleanVar(value=True)
        self.detected_region = None
        self.last_scan = 0.0
        self.empty_streak = 0
        self.font_size = tk.IntVar(value=22)
        self.opacity = tk.IntVar(value=88)

        self._style()
        self._build_ui()
        self._build_overlay()
        self._bind_hotkeys()
        self._refresh_stats()
        self.set_status(f"جاهز. محرك القراءة: {self.ocr.name}")

    # ---------- styling ----------
    def _style(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TCombobox", fieldbackground=CARD2, background=CARD2,
                        foreground=TEXT, arrowcolor=TEXT, bordercolor=CARD2)
        style.map("TCombobox", fieldbackground=[("readonly", CARD2)],
                  foreground=[("readonly", TEXT)])
        style.configure("Horizontal.TScale", background=CARD, troughcolor=CARD2)

    def _card(self, parent, title=None, icon=None, icon_cmd=None):
        frame = tk.Frame(parent, bg=CARD, padx=16, pady=12,
                         highlightbackground=BORDER, highlightthickness=1)
        if title:
            head = tk.Frame(frame, bg=CARD)
            head.pack(fill="x", pady=(0, 8))
            tk.Label(head, text=title, bg=CARD, fg=TEXT,
                     font=("Segoe UI", 12, "bold"), anchor="e").pack(side="right")
            if icon:
                tk.Button(head, text=icon, command=icon_cmd, bg=CARD2, fg=ACCENT_BRIGHT,
                          activebackground=CARD, activeforeground=ACCENT_BRIGHT,
                          relief="flat", font=("Segoe UI", 13), padx=8, pady=2,
                          cursor="hand2").pack(side="left")
        return frame

    def _slider(self, parent, label, var, lo, hi, cmd=None, suffix=""):
        row = tk.Frame(parent, bg=CARD)
        row.pack(fill="x", pady=6)
        top = tk.Frame(row, bg=CARD)
        top.pack(fill="x")
        tk.Label(top, text=label, bg=CARD, fg=TEXT, anchor="e",
                 font=("Segoe UI", 11)).pack(side="right")
        val = tk.Label(top, bg=CARD, fg=ACCENT_BRIGHT,
                       font=("Segoe UI", 11, "bold"))
        val.pack(side="left")
        def _sync(*_a):
            val.config(text=f"{var.get()}{suffix}")
        var.trace_add("write", _sync)
        _sync()
        ttk.Scale(row, from_=lo, to=hi, orient="horizontal", variable=var,
                  command=cmd).pack(fill="x", pady=(4, 0))

    # ---------- UI ----------
    def _build_ui(self):
        # ---------- header ----------
        header = tk.Frame(self.root, bg=BG)
        header.pack(fill="x", padx=22, pady=(18, 10))
        # left: status pill + gear (both clickable/useful)
        left_head = tk.Frame(header, bg=BG)
        left_head.pack(side="left", anchor="n")
        self.status_pill = tk.Button(
            left_head, text="●  جاهز للترجمة", command=self.toggle,
            bg="#0d2b1d", fg=ACCENT_BRIGHT, activebackground="#123a28",
            activeforeground=ACCENT_BRIGHT, relief="flat",
            highlightbackground=BORDER, highlightthickness=1,
            font=("Segoe UI", 11, "bold"), padx=14, pady=7, cursor="hand2")
        self.status_pill.pack(side="left", padx=(0, 10))
        self.gear_btn = tk.Button(
            left_head, text="⚙", command=self._toggle_advanced,
            bg=CARD, fg=TEXT, activebackground=CARD2, activeforeground=TEXT,
            relief="flat", highlightbackground=BORDER, highlightthickness=1,
            font=("Segoe UI", 15), padx=12, pady=3, cursor="hand2")
        self.gear_btn.pack(side="left")
        # right: logo + name + slogan (logo click = overlay preview)
        right_head = tk.Frame(header, bg=BG)
        right_head.pack(side="right")
        try:
            img = tk.PhotoImage(file=resource_path("icon.png"))
            self._logo_img = img.subsample(max(1, img.width() // 92))
            logo = tk.Label(right_head, image=self._logo_img, bg=BG, cursor="hand2")
            logo.pack(side="right", padx=(14, 0))
            logo.bind("<Button-1>", lambda e: self._preview_overlay())
        except Exception:
            self._logo_img = None
        titles = tk.Frame(right_head, bg=BG)
        titles.pack(side="right")
        tk.Label(titles, text="Translator dz", bg=BG, fg=TEXT,
                 font=("Segoe UI", 26, "bold"), anchor="e").pack(anchor="e")
        tk.Label(titles, text="ترجمة فورية • دقيقة • بدون تعقيد",
                 bg=BG, fg=MUTED, font=("Segoe UI", 11), anchor="e").pack(anchor="e")
        tk.Label(titles, text="English → العربية  •  اللعبة Windowed أو Borderless  •  إنترنت للجمل الجديدة",
                 bg=BG, fg=MUTED, font=("Segoe UI", 9), anchor="e").pack(anchor="e", pady=(3, 0))

        # ---------- two columns ----------
        cols = tk.Frame(self.root, bg=BG)
        cols.pack(fill="both", expand=True, padx=22, pady=4)
        main_col = tk.Frame(cols, bg=BG)
        main_col.pack(side="right", fill="both", expand=True, padx=(8, 0))
        side_col = tk.Frame(cols, bg=BG, width=360)
        side_col.pack(side="left", fill="y", padx=(0, 8))
        side_col.pack_propagate(False)

        # main column: actions
        self.start_btn = tk.Button(
            main_col, text="▶   ابدأ الترجمة      (F8)", command=self.toggle,
            bg=ACCENT, fg="white", activebackground=ACCENT_D,
            activeforeground="white", relief="flat",
            font=("Segoe UI", 16, "bold"), pady=16, cursor="hand2")
        self.start_btn.pack(fill="x", pady=(0, 10))
        tk.Button(main_col, text="🌐   ترجم الآن      (F9)",
                  command=lambda: self.capture_once(True),
                  bg=CARD, fg=TEXT, activebackground=CARD2, activeforeground=TEXT,
                  relief="flat", highlightbackground=BORDER, highlightthickness=1,
                  font=("Segoe UI", 13, "bold"), pady=12, cursor="hand2").pack(fill="x", pady=(0, 10))

        # auto-detect card (target icon + switch both toggle)
        auto_card = self._card(main_col)
        auto_card.pack(fill="x", pady=(0, 10))
        auto_row = tk.Frame(auto_card, bg=CARD)
        auto_row.pack(fill="x")
        self.target_btn = tk.Button(
            auto_row, text="◎", command=self._flip_auto,
            bg="#0d2b1d", fg=ACCENT_BRIGHT, activebackground="#123a28",
            activeforeground=ACCENT_BRIGHT, relief="flat",
            font=("Segoe UI", 20, "bold"), padx=14, pady=8, cursor="hand2")
        self.target_btn.pack(side="right", padx=(12, 0))
        auto_texts = tk.Frame(auto_card, bg=CARD)
        auto_texts.pack(side="right", fill="x", expand=True)
        tk.Label(auto_texts, text="التعرّف التلقائي على بلاصة الحوار", bg=CARD, fg=TEXT,
                 font=("Segoe UI", 12, "bold"), anchor="e").pack(fill="x")
        tk.Label(auto_texts, text="اكتشاف تلقائي لمنطقة النص في نافذة اللعبة (يفضّل الأسفل)",
                 bg=CARD, fg=MUTED, font=("Segoe UI", 10), anchor="e",
                 wraplength=330, justify="right").pack(fill="x")
        self.auto_switch = tk.Button(
            auto_row, text="●━━", command=self._flip_auto,
            bg=CARD, fg=ACCENT_BRIGHT, activebackground=CARD,
            activeforeground=ACCENT_BRIGHT, relief="flat",
            font=("Segoe UI", 16, "bold"), cursor="hand2")
        self.auto_switch.pack(side="left")

        tk.Button(main_col, text="↻   إعادة البحث عن بلاصة الترجمة",
                  command=self._rescan_now,
                  bg=CARD, fg=TEXT, activebackground=CARD2, activeforeground=TEXT,
                  relief="flat", highlightbackground=BORDER, highlightthickness=1,
                  font=("Segoe UI", 12), pady=11, cursor="hand2").pack(fill="x", pady=(0, 10))

        # status / last english
        status_card = self._card(main_col)
        status_card.pack(fill="both", expand=True)
        self.status = tk.Label(status_card, text="", bg=CARD, fg=TEXT,
                               wraplength=470, justify="right", anchor="e",
                               font=("Segoe UI", 11))
        self.status.pack(fill="x", pady=2)
        self.last_en = tk.Label(status_card, text="", bg=CARD, fg=MUTED,
                                wraplength=470, justify="left", anchor="w",
                                font=("Segoe UI", 10))
        self.last_en.pack(fill="x", pady=2)

        # settings column: sliders + live preview (eye = overlay preview)
        settings = self._card(side_col, "إعدادات الترجمة", icon="👁",
                              icon_cmd=self._preview_overlay)
        settings.pack(fill="both", expand=True)
        self._slider(settings, "حجم خط الترجمة", self.font_size, 14, 40,
                     cmd=lambda _v: self._apply_overlay_style(), suffix=" px")
        self._slider(settings, "شفافية الملصق", self.opacity, 40, 100,
                     cmd=lambda _v: self._apply_overlay_style(), suffix="%")
        self.preview = tk.Label(
            settings, text=shape_arabic("هذا مثال على ترجمة النص داخل اللعبة"),
            bg="#0d2b1d", fg="#ffe9a8", font=("Segoe UI", 22, "bold"),
            padx=14, pady=12, wraplength=300, justify="center", cursor="hand2")
        self.preview.pack(fill="x", pady=(12, 8))
        self.preview.bind("<Button-1>", lambda e: self._preview_overlay())
        tk.Button(settings, text="👁  إظهار المعاينة فوق الشاشة",
                  command=self._preview_overlay, bg=CARD2, fg=TEXT,
                  activebackground=CARD, activeforeground=TEXT, relief="flat",
                  font=("Segoe UI", 11), pady=8, cursor="hand2").pack(fill="x")

        # ---------- advanced manual region (gear toggles) ----------
        self.advanced = self._card(self.root, "⚙  إعدادات متقدمة — منطقة الحوار اليدوية")
        self.detected_label = tk.Label(
            self.advanced,
            text="المنطقة المكتشفة: لم تُمسح بعد — شغّل الترجمة أو اضغط إعادة البحث.",
            bg=CARD, fg=GOLD, wraplength=900, justify="right", anchor="e",
            font=("Segoe UI", 10))
        self.detected_label.pack(fill="x", pady=(0, 4))
        self.preset_var = tk.StringVar(value="حوار سفلي (افتراضي)")
        combo = ttk.Combobox(self.advanced, textvariable=self.preset_var,
                             values=list(PRESETS.keys()), state="readonly",
                             font=("Segoe UI", 11))
        combo.pack(fill="x", pady=6)
        combo.bind("<<ComboboxSelected>>", self._apply_preset)
        self.sliders = {}
        grid = tk.Frame(self.advanced, bg=CARD)
        grid.pack(fill="x")
        cells = [tk.Frame(grid, bg=CARD) for _ in range(2)]
        cells[0].pack(side="right", fill="x", expand=True, padx=(8, 0))
        cells[1].pack(side="left", fill="x", expand=True, padx=(0, 8))
        for i, (key, label, default) in enumerate(
                [("x", "من اليسار", self.region[0]),
                 ("y", "من الأعلى", self.region[1]),
                 ("w", "العرض", self.region[2]),
                 ("h", "الارتفاع", self.region[3])]):
            var = tk.IntVar(value=default)
            self.sliders[key] = var
            self._slider(cells[i % 2], label, var, 0, 100,
                         cmd=lambda _v: self._read_sliders(), suffix="%")
        self._advanced_open = False

        # ---------- footer stats ----------
        footer = tk.Frame(self.root, bg=BG)
        self.footer = footer
        footer.pack(fill="x", padx=22, pady=(8, 14))
        tk.Label(footer, text=f"الإصدار {VERSION}  •  dz", bg=BG, fg=MUTED,
                 font=("Segoe UI", 10)).pack(side="left")
        tk.Label(footer, text="Esc إخفاء الملصق",
                 bg=BG, fg=MUTED, font=("Segoe UI", 9)).pack(side="left", padx=18)
        # cache stats (list icon opens cache folder)
        cache_box = tk.Frame(footer, bg=BG)
        cache_box.pack(side="right", padx=(18, 0))
        tk.Button(cache_box, text="☰", command=self._open_cache_folder,
                  bg=CARD, fg=ACCENT_BRIGHT, activebackground=CARD2,
                  activeforeground=ACCENT_BRIGHT, relief="flat",
                  highlightbackground=BORDER, highlightthickness=1,
                  font=("Segoe UI", 14), padx=10, pady=4, cursor="hand2").pack(side="right", padx=(8, 0))
        self.cache_stats = tk.Label(cache_box, text="", bg=BG, fg=MUTED,
                                    font=("Segoe UI", 10), anchor="e", justify="right")
        self.cache_stats.pack(side="right")
        # latency (clock icon refreshes stats)
        lat_box = tk.Frame(footer, bg=BG)
        lat_box.pack(side="right")
        tk.Button(lat_box, text="🕐", command=self._refresh_stats,
                  bg=CARD, fg=ACCENT_BRIGHT, activebackground=CARD2,
                  activeforeground=ACCENT_BRIGHT, relief="flat",
                  highlightbackground=BORDER, highlightthickness=1,
                  font=("Segoe UI", 13), padx=10, pady=4, cursor="hand2").pack(side="right", padx=(8, 0))
        self.latency = tk.Label(lat_box, text="زمن الترجمة: —", bg=BG, fg=TEXT,
                                font=("Segoe UI", 12, "bold"), anchor="e")
        self.latency.pack(side="right")
        self._sync_auto_switch()

    # ---------- UI helpers ----------
    def _flip_auto(self):
        self.auto_region.set(not self.auto_region.get())
        self._sync_auto_switch()
        self._toggle_auto()

    def _sync_auto_switch(self):
        on = self.auto_region.get()
        if hasattr(self, "auto_switch"):
            self.auto_switch.config(text="━━●" if on else "●━━",
                                    fg=ACCENT_BRIGHT if on else MUTED)
            self.target_btn.config(fg=ACCENT_BRIGHT if on else MUTED)

    def _toggle_advanced(self):
        if self._advanced_open:
            self.advanced.pack_forget()
            self._advanced_open = False
            self.root.geometry("980x700")
        else:
            self.advanced.pack(fill="x", padx=22, pady=6,
                               before=self.footer)
            self._advanced_open = True
            self.root.geometry("980x960")

    def _open_cache_folder(self):
        folder = os.path.dirname(CACHE_PATH) or "."
        try:
            if sys.platform.startswith("win"):
                os.startfile(folder)  # noqa: S606 - user-clicked, own folder
            elif sys.platform == "darwin":
                subprocess.Popen(["open", folder])
            else:
                subprocess.Popen(["xdg-open", folder])
            self.set_status("فتحنا مجلد الذاكرة (cache.json).")
        except Exception:
            self.set_status(f"مجلد الذاكرة: {folder}")

    def _sync_running_ui(self):
        if self.running:
            self.start_btn.config(text="⏸   إيقاف الترجمة      (F8)", bg=DANGER)
            self.status_pill.config(text="●  الترجمة خدامة", fg="#fca5a5")
        else:
            self.start_btn.config(text="▶   ابدأ الترجمة      (F8)", bg=ACCENT)
            self.status_pill.config(text="●  جاهز للترجمة", fg=ACCENT_BRIGHT)

    def _build_overlay(self):
        self.overlay = tk.Toplevel(self.root)
        self.overlay.overrideredirect(True)
        self.overlay.attributes("-topmost", True)
        self.overlay.configure(bg="black")
        self.overlay_label = tk.Label(
            self.overlay, text="", bg="black", fg="#ffe9a8",
            font=("Segoe UI", self.font_size.get(), "bold"),
            wraplength=1200, justify="center", padx=18, pady=10)
        self.overlay_label.pack()
        self._apply_overlay_style()
        self.overlay.withdraw()

    def _apply_overlay_style(self):
        size = int(self.font_size.get())
        self.overlay_label.config(font=("Segoe UI", size, "bold"))
        self.preview.config(font=("Segoe UI", size, "bold"))
        try:
            self.overlay.attributes("-alpha", max(0.4, self.opacity.get() / 100))
        except Exception:
            pass

    def _preview_overlay(self):
        self.overlay_label.config(text=shape_arabic("هكذا تظهر الترجمة فوق اللعبة"))
        self.overlay.update_idletasks()
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        w, h = self.overlay.winfo_reqwidth(), self.overlay.winfo_reqheight()
        x, y, rw, rh = self.region
        cx = int(sw * x / 100) + max(0, (int(sw * rw / 100) - w) // 2)
        cy = int(sh * y / 100) + max(0, int(sh * rh / 100) - h)
        self.overlay.geometry(f"+{cx}+{cy}")
        self.overlay.deiconify()
        self.overlay.lift()
        self.root.after(3000, self.overlay.withdraw)

    def _bind_hotkeys(self):
        self.root.bind("<F8>", lambda e: self.toggle())
        self.root.bind("<F9>", lambda e: self.capture_once(True))
        self.root.bind("<Escape>", lambda e: self.overlay.withdraw())
        try:
            import keyboard
            keyboard.add_hotkey("f8", lambda: self.root.after(0, self.toggle))
            keyboard.add_hotkey("f9", lambda: self.root.after(0, lambda: self.capture_once(True)))
            keyboard.add_hotkey("esc", lambda: self.root.after(0, self.overlay.withdraw))
        except Exception:
            pass

    # ---------- region ----------
    def _toggle_auto(self):
        if self.auto_region.get():
            self.last_scan = 0.0
            self.set_status("التعرّف التلقائي مفعّل: نمسح أسفل الشاشة ونختار موضع الحوار.")
            self._rescan_now()
        else:
            self.set_status("الوضع اليدوي: عدّل المنطقة بالإعدادات والمنزلقات.")

    def _rescan_now(self):
        self.last_scan = 0.0
        self.capture_once(True)

    def _apply_preset(self, _event=None):
        self.auto_region.set(False)
        self._sync_auto_switch()
        self.region = PRESETS[self.preset_var.get()]
        for key, value in zip("xywh", self.region):
            self.sliders[key].set(value)

    def _read_sliders(self):
        if self.auto_region.get():
            self.auto_region.set(False)
            self._sync_auto_switch()
        self.region = tuple(max(1, self.sliders[k].get()) if k in "wh"
                            else self.sliders[k].get() for k in "xywh")

    def _set_region(self, region, detected=False):
        self.region = tuple(region)
        for key, value in zip("xywh", self.region):
            self.sliders[key].set(value)
        # Slider callbacks may have flipped auto off; restore if detection.
        if detected:
            self.auto_region.set(True)
            self._sync_auto_switch()
            self.detected_region = self.region
            x, y, w, h = self.region
            self.detected_label.config(
                text=f"المنطقة المكتشفة: من اليسار {x}%، من الأعلى {y}%، "
                     f"العرض {w}%، الارتفاع {h}%")
            self._show_region_outline()

    def _show_region_outline(self):
        try:
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            x, y, w, h = self.region
            px, py = int(sw * x / 100), int(sh * y / 100)
            pw, ph = int(sw * w / 100), int(sh * h / 100)
            if not hasattr(self, "outline"):
                self.outline = tk.Toplevel(self.root)
                self.outline.overrideredirect(True)
                self.outline.attributes("-topmost", True)
                try:
                    self.outline.attributes("-transparentcolor", "magenta")
                except Exception:
                    pass
                self.outline.configure(bg="magenta")
                self.outline_canvas = tk.Canvas(self.outline, bg="magenta",
                                                highlightthickness=0)
                self.outline_canvas.pack(fill="both", expand=True)
            self.outline.geometry(f"{pw}x{ph}+{px}+{py}")
            self.outline_canvas.delete("all")
            self.outline_canvas.create_rectangle(
                2, 2, pw - 3, ph - 3, outline=ACCENT, width=3)
            self.outline.deiconify()
            self.outline.lift()
            self.root.after(2500, self.outline.withdraw)
        except Exception:
            pass

    def _region_pixels(self, monitor):
        x, y, w, h = self.region
        return {
            "left": monitor["left"] + int(monitor["width"] * x / 100),
            "top": monitor["top"] + int(monitor["height"] * y / 100),
            "width": max(50, int(monitor["width"] * w / 100)),
            "height": max(30, int(monitor["height"] * h / 100)),
        }

    # ---------- capture / OCR / translate ----------
    def toggle(self):
        if self.running:
            self.running = False
            self._sync_running_ui()
            self.set_status("توقفت الترجمة.")
            self.overlay.withdraw()
        else:
            if self.ocr.engine is None:
                self.set_status("محرك القراءة غير متوفر في هذا البناء.")
                return
            self.running = True
            self.last_frame = None
            self.last_scan = 0.0
            self.empty_streak = 0
            self._sync_running_ui()
            self.set_status("الترجمة خدامة… نراقب منطقة الحوار.")
            self.worker = threading.Thread(target=self._loop, daemon=True)
            self.worker.start()

    def _loop(self):
        import mss
        with mss.mss() as sct:
            monitor = sct.monitors[1]
            while self.running:
                try:
                    self._capture_and_process(sct, monitor, force=False)
                except Exception as exc:
                    self.root.after(0, self.set_status, f"خطأ: {exc}")
                time.sleep(0.25)

    def capture_once(self, force=False):
        def job():
            import mss
            with mss.mss() as sct:
                self._capture_and_process(sct, sct.monitors[1], force=force)
        threading.Thread(target=job, daemon=True).start()

    def _scan_dialogue_region(self, sct, monitor):
        """Scan the bottom of the screen, OCR blocks, pick the dialogue
        region (biased to the bottom third). Returns (result, box) where
        result is from choose_dialogue_region; box is the region pixels."""
        from PIL import Image
        # Hide our own sticker so it is not OCR'd as game text.
        self.root.after(0, self.overlay.withdraw)
        time.sleep(0.06)
        scan_box = {
            "left": monitor["left"],
            "top": monitor["top"] + int(monitor["height"] * SCAN_TOP_PCT / 100),
            "width": monitor["width"],
            "height": int(monitor["height"] * (100 - SCAN_TOP_PCT) / 100),
        }
        shot = sct.grab(scan_box)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        blocks = self.ocr.read_blocks(img)
        # Blocks are relative to the scan image; make them screen-relative.
        y_off = scan_box["top"] - monitor["top"]
        for b in blocks:
            b["y"] += y_off
        result = choose_dialogue_region(
            blocks, monitor["width"], monitor["height"],
            previous=self.detected_region,
            fallback=PRESETS["حوار سفلي (افتراضي)"])
        self.last_scan = time.time()
        if result["source"] == "auto":
            self.root.after(0, self._set_region, result["region"], True)
            self.region = tuple(result["region"])
        else:
            self.root.after(0, self.detected_label.config, {
                "text": "المنطقة المكتشفة: ما لقينا حوار واضح، نستعمل المنطقة الافتراضية السفلية."})
            self.region = tuple(result["region"])
        return result, self._region_pixels(monitor)

    def _capture_and_process(self, sct, monitor, force=False):
        from PIL import Image
        scan_text = ""
        if self.auto_region.get():
            due = (time.time() - self.last_scan > 30
                   or self.detected_region is None
                   or self.empty_streak >= 3)
            if force or due:
                result, box = self._scan_dialogue_region(sct, monitor)
                scan_text = result["text"] if result["source"] == "auto" else ""
                self.empty_streak = 0
                if scan_text and not force and not text_is_new(self.last_text, scan_text):
                    scan_text = ""
                if scan_text:
                    self.last_text = scan_text
                    t1 = time.time()
                    try:
                        arabic, from_cache = self.translator.translate(scan_text)
                    except Exception:
                        self.root.after(0, self.set_status,
                                        "تعذّرت الترجمة — تحقق من الإنترنت.")
                        return
                    total = int((time.time() - t1) * 1000)
                    source = "من الذاكرة ⚡" if from_cache else "من الإنترنت"
                    self.root.after(0, self._show, scan_text, arabic, total,
                                    source, box)
                    return
                if force:
                    self.root.after(0, self.set_status,
                                    "مسحنا أسفل الشاشة: ما كاش حوار واضح درك.")
                    return
        box = self._region_pixels(monitor)
        shot = sct.grab(box)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        small = img.convert("L").resize((64, 16))
        pixels = list(small.getdata())
        if not force and not frame_changed(self.last_frame, pixels, threshold=5.0):
            return
        self.last_frame = pixels

        t0 = time.time()
        text = self.ocr.read(img)
        ocr_ms = int((time.time() - t0) * 1000)
        if not text or len(normalize_text(text)) < 3:
            self.empty_streak += 1
            return
        self.empty_streak = 0
        if not force and not text_is_new(self.last_text, text):
            return
        self.last_text = text

        t1 = time.time()
        try:
            arabic, from_cache = self.translator.translate(text)
        except Exception:
            self.root.after(0, self.set_status, "تعذّرت الترجمة — تحقق من الإنترنت.")
            return
        total = ocr_ms + int((time.time() - t1) * 1000)
        source = "من الذاكرة ⚡" if from_cache else "من الإنترنت"
        self.root.after(0, self._show, text, arabic, total, source, box)

    def _show(self, english, arabic, total_ms, source, box):
        self.overlay_label.config(text=shape_arabic(arabic))
        self.overlay.update_idletasks()
        w, h = self.overlay.winfo_reqwidth(), self.overlay.winfo_reqheight()
        x = box["left"] + max(0, (box["width"] - w) // 2)
        y = box["top"] + max(0, box["height"] - h)
        self.overlay.geometry(f"+{x}+{y}")
        self.overlay.deiconify()
        self.overlay.lift()
        self.latency.config(text=f"زمن الترجمة: {total_ms}ms  ({source})")
        self.last_en.config(text=english)
        self.set_status("تمت الترجمة.")
        self._refresh_stats()

    def _refresh_stats(self):
        total = self.translator.hits + self.translator.misses
        rate = f"{round(100 * self.translator.hits / total)}%" if total else "—"
        self.cache_stats.config(
            text=f"المخزنة: {len(self.cache)} جملة  •  ذاكرة: {self.translator.hits}  •  "
                 f"إنترنت: {self.translator.misses}  •  النسبة: {rate}")

    def set_status(self, msg):
        self.status.config(text=msg)


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
