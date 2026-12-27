"""Translator dz — live EN->AR overlay translator for PC games (Windows).

Watches only the dialogue region, OCRs English when it changes, translates
online to Arabic (Google, free, with cache), shows Arabic as a sticker
overlay on top of the game. Game must be Windowed/Borderless.
"""
import os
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

# Dark clean palette
BG = "#0f1720"
CARD = "#182331"
CARD2 = "#1e2c3d"
TEXT = "#eef3f8"
MUTED = "#9db2c6"
ACCENT = "#22c55e"
ACCENT_D = "#16a34a"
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
        root.geometry("500x780")
        root.minsize(460, 640)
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

    def _card(self, title):
        frame = tk.Frame(self.root, bg=CARD, padx=14, pady=10)
        frame.pack(fill="x", padx=14, pady=6)
        tk.Label(frame, text=title, bg=CARD, fg=GOLD,
                 font=("Segoe UI", 11, "bold"), anchor="e").pack(fill="x")
        return frame

    def _slider(self, parent, label, var, lo, hi, cmd=None):
        row = tk.Frame(parent, bg=CARD)
        row.pack(fill="x", pady=2)
        tk.Label(row, text=label, bg=CARD, fg=MUTED, width=16, anchor="e",
                 font=("Segoe UI", 10)).pack(side="right")
        val = tk.Label(row, textvariable=var, bg=CARD, fg=TEXT, width=4,
                       font=("Segoe UI", 10, "bold"))
        val.pack(side="left")
        ttk.Scale(row, from_=lo, to=hi, orient="horizontal", variable=var,
                  command=cmd).pack(side="left", fill="x", expand=True, padx=6)

    # ---------- UI ----------
    def _build_ui(self):
        header = tk.Frame(self.root, bg=BG)
        header.pack(fill="x", padx=14, pady=(14, 2))
        tk.Label(header, text="🎮 Translator dz", bg=BG, fg=TEXT,
                 font=("Segoe UI", 20, "bold")).pack(anchor="e")
        tk.Label(header, text="ترجمة حية فوق اللعبة  •  English → العربية  •  مجاني",
                 bg=BG, fg=MUTED, font=("Segoe UI", 10)).pack(anchor="e")
        tk.Label(header, text="اللعبة لازم تكون Windowed أو Borderless، ولازم إنترنت للجمل الجديدة.",
                 bg=BG, fg=MUTED, font=("Segoe UI", 9)).pack(anchor="e")

        # Start / stop
        actions = tk.Frame(self.root, bg=BG)
        actions.pack(fill="x", padx=14, pady=8)
        self.start_btn = tk.Button(
            actions, text="▶  بدء الترجمة   (F8)", command=self.toggle,
            bg=ACCENT, fg="white", activebackground=ACCENT_D, relief="flat",
            font=("Segoe UI", 13, "bold"), pady=10, cursor="hand2")
        self.start_btn.pack(side="right", fill="x", expand=True, padx=(6, 0))
        tk.Button(actions, text="ترجم الآن (F9)", command=lambda: self.capture_once(True),
                  bg=CARD2, fg=TEXT, activebackground=CARD, relief="flat",
                  font=("Segoe UI", 11), pady=10, cursor="hand2").pack(side="left", padx=(0, 6))

        # Region
        region_card = self._card("📍 منطقة الحوار")
        auto_row = tk.Frame(region_card, bg=CARD)
        auto_row.pack(fill="x", pady=(2, 4))
        tk.Checkbutton(
            auto_row, text="🤖 تعرّف تلقائي على موضع الحوار (يفضّل الأسفل)",
            variable=self.auto_region, command=self._toggle_auto,
            bg=CARD, fg=TEXT, activebackground=CARD, activeforeground=TEXT,
            selectcolor=CARD2, font=("Segoe UI", 11, "bold"),
            anchor="e", cursor="hand2").pack(side="right")
        tk.Button(auto_row, text="🔍 إعادة المسح", command=self._rescan_now,
                  bg=CARD2, fg=TEXT, activebackground=CARD, relief="flat",
                  font=("Segoe UI", 10), pady=4, padx=10,
                  cursor="hand2").pack(side="left")
        self.detected_label = tk.Label(
            region_card, text="المنطقة المكتشفة: لم تُمسح بعد — شغّل الترجمة أو اضغط إعادة المسح.",
            bg=CARD, fg=GOLD, wraplength=430, justify="right", anchor="e",
            font=("Segoe UI", 10))
        self.detected_label.pack(fill="x", pady=(0, 4))
        self.preset_var = tk.StringVar(value="حوار سفلي (افتراضي)")
        combo = ttk.Combobox(region_card, textvariable=self.preset_var,
                             values=list(PRESETS.keys()), state="readonly",
                             font=("Segoe UI", 11))
        combo.pack(fill="x", pady=6)
        combo.bind("<<ComboboxSelected>>", self._apply_preset)
        self.sliders = {}
        for key, label, default in [("x", "من اليسار %", self.region[0]),
                                    ("y", "من الأعلى %", self.region[1]),
                                    ("w", "العرض %", self.region[2]),
                                    ("h", "الارتفاع %", self.region[3])]:
            var = tk.IntVar(value=default)
            self.sliders[key] = var
            self._slider(region_card, label, var, 0, 100,
                         cmd=lambda _v: self._read_sliders())

        # Overlay settings + preview
        overlay_card = self._card("🖼️ شكل الترجمة فوق اللعبة")
        self._slider(overlay_card, "حجم الخط", self.font_size, 14, 40,
                     cmd=lambda _v: self._apply_overlay_style())
        self._slider(overlay_card, "الشفافية %", self.opacity, 40, 100,
                     cmd=lambda _v: self._apply_overlay_style())
        tk.Label(overlay_card, text="معاينة:", bg=CARD, fg=MUTED,
                 font=("Segoe UI", 9), anchor="e").pack(fill="x", pady=(6, 2))
        self.preview = tk.Label(
            overlay_card, text=shape_arabic("هكذا تظهر الترجمة فوق اللعبة"),
            bg="black", fg="#ffe9a8", font=("Segoe UI", 22, "bold"),
            padx=14, pady=8, wraplength=420, justify="center")
        self.preview.pack(fill="x")
        tk.Button(overlay_card, text="إظهار المعاينة فوق الشاشة",
                  command=self._preview_overlay, bg=CARD2, fg=TEXT,
                  activebackground=CARD, relief="flat", font=("Segoe UI", 10),
                  pady=6, cursor="hand2").pack(fill="x", pady=(8, 0))

        # Stats
        stats = self._card("📊 الحالة والإحصائيات")
        self.status = tk.Label(stats, text="", bg=CARD, fg=TEXT, wraplength=430,
                               justify="right", anchor="e", font=("Segoe UI", 10))
        self.status.pack(fill="x", pady=2)
        self.latency = tk.Label(stats, text="زمن الترجمة: —", bg=CARD, fg=GOLD,
                                font=("Segoe UI", 12, "bold"), anchor="e")
        self.latency.pack(fill="x", pady=2)
        self.cache_stats = tk.Label(stats, text="", bg=CARD, fg=MUTED,
                                    font=("Segoe UI", 10), anchor="e", justify="right")
        self.cache_stats.pack(fill="x", pady=2)
        self.last_en = tk.Label(stats, text="", bg=CARD, fg=MUTED, wraplength=430,
                                justify="left", anchor="w", font=("Segoe UI", 9))
        self.last_en.pack(fill="x", pady=2)

        tk.Label(self.root,
                 text="F8 بدء/إيقاف  •  F9 ترجمة فورية  •  Esc إخفاء الملصق",
                 bg=BG, fg=MUTED, font=("Segoe UI", 9)).pack(pady=6)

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
        self.region = PRESETS[self.preset_var.get()]
        for key, value in zip("xywh", self.region):
            self.sliders[key].set(value)

    def _read_sliders(self):
        if self.auto_region.get():
            self.auto_region.set(False)
        self.region = tuple(max(1, self.sliders[k].get()) if k in "wh"
                            else self.sliders[k].get() for k in "xywh")

    def _set_region(self, region, detected=False):
        self.region = tuple(region)
        for key, value in zip("xywh", self.region):
            self.sliders[key].set(value)
        # Slider callbacks may have flipped auto off; restore if detection.
        if detected:
            self.auto_region.set(True)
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
            self.start_btn.config(text="▶  بدء الترجمة   (F8)", bg=ACCENT)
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
            self.start_btn.config(text="⏸  إيقاف الترجمة   (F8)", bg=DANGER)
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
            text=f"الترجمات المخزنة: {len(self.cache)} جملة  •  "
                 f"من الذاكرة: {self.translator.hits}  •  "
                 f"من الإنترنت: {self.translator.misses}  •  نسبة الذاكرة: {rate}")

    def set_status(self, msg):
        self.status.config(text=msg)


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
