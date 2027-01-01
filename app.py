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

from core import (SCAN_TOP_PCT, START_TEST_DURATION_MS, TEST_DURATION_MS,
                  TEST_TEXT, TranslationCache, blocks_to_text,
                  choose_dialogue_region, fallback_decision, frame_changed,
                  is_meaningful_text, load_settings, normalize_text,
                  overlay_position, save_settings, test_timer_should_hide,
                  text_is_new, translation_font_spec)


def app_dir() -> str:
    """Writable folder for cache.json/settings.json.

    Portable copies keep data beside the exe. Installed copies under
    Program Files (or any non-writable folder) use
    %APPDATA%\\Translator-dz, so cache/settings always save without admin.
    """
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.abspath(__file__))

    protected_roots = [
        os.environ.get("ProgramFiles", ""),
        os.environ.get("ProgramFiles(x86)", ""),
        os.environ.get("SystemRoot", ""),
    ]
    base_norm = os.path.normcase(os.path.abspath(base))
    under_protected = any(
        root and (base_norm == os.path.normcase(os.path.abspath(root))
                  or base_norm.startswith(
                      os.path.normcase(os.path.abspath(root)) + os.sep))
        for root in protected_roots)
    if not under_protected:
        try:
            probe = os.path.join(base, ".write_probe")
            with open(probe, "w") as f:
                f.write("x")
            os.remove(probe)
            return base
        except Exception:
            pass
    appdata = (os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA")
               or os.path.expanduser("~"))
    fallback = os.path.join(appdata, "Translator-dz")
    os.makedirs(fallback, exist_ok=True)
    return fallback


CACHE_PATH = os.path.join(app_dir(), "cache.json")
SETTINGS_PATH = os.path.join(os.path.dirname(CACHE_PATH), "settings.json")
LOG_PATH = os.path.join(os.path.dirname(CACHE_PATH), "translator-dz.log")
_LOG_LOCK = threading.Lock()


def log_event(message):
    """Append a diagnostic line; never let logging break translation."""
    try:
        with _LOG_LOCK:
            if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 1_000_000:
                os.replace(LOG_PATH, LOG_PATH + ".old")
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(f"[{stamp}] {message}\n")
    except Exception:
        pass


def resource_path(name: str) -> str:
    """Bundled resource path (PyInstaller onefile extracts to sys._MEIPASS)."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)

VERSION = "0.1.8"

# Professional Arabic fonts bundled with the program (Tajawal + Cairo,
# OFL-licensed; see fonts/*-OFL.txt). Registered privately on Windows so
# nothing is installed system-wide; falls back to Segoe UI if unavailable.
FONT = "Tajawal"
FONT_TITLE = "Cairo ExtraBold"
_FONT_FILES = ("Tajawal-Regular.ttf", "Tajawal-Medium.ttf",
               "Tajawal-Bold.ttf", "Cairo-ExtraBold.ttf")


def register_bundled_fonts(root=None):
    """Register bundled fonts; return (ui_family, title_family)."""
    global FONT, FONT_TITLE
    if sys.platform.startswith("win"):
        try:
            import ctypes
            FR_PRIVATE = 0x10
            for name in _FONT_FILES:
                path = resource_path(os.path.join("fonts", name))
                if os.path.exists(path):
                    ctypes.windll.gdi32.AddFontResourceExW(path, FR_PRIVATE, 0)
        except Exception:
            pass
    try:
        import tkinter.font as tkfont
        families = set(tkfont.families(root)) if root is not None else set()
    except Exception:
        families = set()
    if families and "Tajawal" not in families:
        FONT = FONT
    if families and not any(f.startswith("Cairo") for f in families):
        FONT_TITLE = FONT
    elif families:
        FONT_TITLE = next(f for f in families if f.startswith("Cairo"))
    return FONT, FONT_TITLE


def enable_dpi_awareness():
    """Match mss physical pixels with Tk coordinates on scaled displays
    (125%/150%), otherwise the overlay lands in the wrong place."""
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor aware
    except Exception:
        try:
            import ctypes
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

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

# Translation-font weight: canonical value (settings.json) <-> Arabic label.
WEIGHT_LABELS = {"normal": "عادي", "medium": "متوسط", "bold": "عريض"}
WEIGHT_VALUES = {label: value for value, label in WEIGHT_LABELS.items()}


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
        self.name = "غير متاح"
        self.error = ""
        self.last_error = ""
        try:
            from rapidocr_onnxruntime import RapidOCR
            kwargs = {}
            # In a PyInstaller onefile build models live under sys._MEIPASS;
            # pass them explicitly so RapidOCR never looks beside the .exe.
            model_dirs = []
            meipass = getattr(sys, "_MEIPASS", None)
            if meipass:
                model_dirs.append(os.path.join(
                    meipass, "rapidocr_onnxruntime", "models"))
            try:
                import rapidocr_onnxruntime as _rapid_pkg
                model_dirs.append(os.path.join(
                    os.path.dirname(_rapid_pkg.__file__), "models"))
            except Exception:
                pass
            wanted = {
                "det_model_path": ("ch_PP-OCRv3_det_infer.onnx", "det.onnx"),
                "cls_model_path": ("ch_ppocr_mobile_v2.0_cls_infer.onnx", "cls.onnx"),
                "rec_model_path": ("ch_PP-OCRv3_rec_infer.onnx", "rec.onnx"),
            }
            for param, names in wanted.items():
                for folder in model_dirs:
                    found = next((os.path.join(folder, n) for n in names
                                  if os.path.exists(os.path.join(folder, n))), None)
                    if found:
                        kwargs[param] = found
                        break
            self.engine = RapidOCR(**kwargs)
            self.name = "RapidOCR"
            log_event(f"OCR engine ready: RapidOCR models={kwargs or 'package defaults'}")
            return
        except Exception as exc:
            self.error = f"RapidOCR: {type(exc).__name__}: {exc}"
            log_event(f"OCR init failed: {self.error}")
        try:
            import pytesseract  # noqa: F401
            self.engine = "tesseract"
            self.name = "Tesseract"
        except Exception as exc:
            self.engine = None
            self.error = (self.error + f" | Tesseract: {type(exc).__name__}: {exc}").strip(" |")
            log_event(f"OCR fallback unavailable: {self.error}")

    @staticmethod
    def _preprocess(pil_image):
        """Upscale small dialogue strips and boost contrast/sharpness so
        small white subtitles OCR reliably. Returns (image, scale)."""
        from PIL import Image, ImageEnhance, ImageFilter, ImageOps
        img = pil_image.convert("RGB")
        scale = 1.0
        if img.height < 320:
            scale = 2.0
            img = img.resize((int(img.width * scale), int(img.height * scale)),
                             Image.LANCZOS)
        elif img.width > 2200:
            scale = 2200 / img.width
            img = img.resize((2200, int(img.height * scale)), Image.LANCZOS)
        img = ImageOps.autocontrast(img, cutoff=1)
        img = ImageEnhance.Sharpness(img).enhance(1.6)
        img = img.filter(ImageFilter.UnsharpMask(radius=2, percent=80))
        return img, scale

    def read_blocks(self, pil_image):
        """OCR blocks with positions: dicts x/y/w/h/text/confidence (pixels
        inside pil_image). Empty list if engine unavailable.
        Tries a preprocessed copy first, then the original image."""
        if self.engine is None:
            return []
        try:
            processed, scale = self._preprocess(pil_image)
        except Exception:
            processed, scale = pil_image, 1.0
        try:
            blocks = self._read_blocks_raw(processed)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            log_event(f"OCR preprocessed read failed: {self.last_error}")
            blocks = []
        if blocks:
            if scale != 1.0:
                for b in blocks:
                    b["x"] /= scale; b["y"] /= scale
                    b["w"] /= scale; b["h"] /= scale
            return blocks
        try:
            return self._read_blocks_raw(pil_image)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            log_event(f"OCR original read failed: {self.last_error}")
            return []

    def _read_blocks_raw(self, pil_image):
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
        return blocks_to_text(self.read_blocks(pil_image))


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
        root.geometry("1040x820")
        root.minsize(960, 700)
        root.configure(bg=BG)
        root.attributes("-topmost", True)

        self.cache = TranslationCache(CACHE_PATH)
        self.ocr = OcrEngine()
        self.translator = Translator(self.cache)
        self.running = False
        self.worker = None
        self.last_frame = None
        self.last_text = ""
        # Persisted appearance settings (fonts/opacity/region), restored.
        self.settings = load_settings(SETTINGS_PATH)
        self.region = tuple(self.settings["region"])
        self.auto_region = tk.BooleanVar(value=self.settings["auto_region"])
        self.detected_region = None
        self.last_scan = 0.0
        self.empty_streak = 0
        self.app_font_size = tk.IntVar(value=self.settings["app_font_size"])
        self.trans_family = tk.StringVar(
            value=self.settings["translation_font_family"])
        self.trans_weight = tk.StringVar(
            value=WEIGHT_LABELS[self.settings["translation_font_weight"]])
        self.font_size = tk.IntVar(
            value=self.settings["translation_font_size"])
        self.opacity = tk.IntVar(value=self.settings["opacity"])
        self.last_ocr_time = 0.0
        self._overlay_token = 0
        self._overlay_visible = False
        self._test_visible = False
        self._real_shown = False
        self._start_generation = 0
        self._save_after_id = None
        self.hotkey_error = ""
        self.hotkeys_ready = False
        register_bundled_fonts(root)

        self._style()
        self._build_ui()
        self._build_overlay()
        self._bind_hotkeys()
        self._record_base_fonts()
        self._apply_app_font_size()
        self._apply_overlay_style()
        for var in (self.app_font_size, self.trans_family, self.trans_weight,
                    self.font_size, self.opacity):
            var.trace_add("write", lambda *_a: self._on_font_settings_changed())
        self._refresh_stats()
        if self.ocr.engine is None:
            self.set_status("تنبيه: محرك قراءة النص غير متاح، لن تعمل الترجمة.")
            self.set_diag(f"سبب تعذّر القراءة: {self.ocr.error or 'غير معروف'}")
        else:
            self.set_status("جاهز. اضغط «اختبار ظهور الترجمة» لمعاينة حجم الملصق وشكله، أو اضغط F أو F8 لبدء الترجمة. اجعل اللعبة في وضع Borderless أو Windowed.")
            self.set_diag("لم يبدأ الفحص بعد. زر F يفعّل الترجمة حتى أثناء تركيز اللعبة." if self.hotkeys_ready else f"تعذّر تفعيل الاختصارات العامة: {self.hotkey_error} — استعمل زر البدء داخل البرنامج.")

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
                     font=(FONT, 12, "bold"), anchor="e").pack(side="right")
            if icon:
                tk.Button(head, text=icon, command=icon_cmd, bg=CARD2, fg=ACCENT_BRIGHT,
                          activebackground=CARD, activeforeground=ACCENT_BRIGHT,
                          relief="flat", font=(FONT, 13), padx=8, pady=2,
                          cursor="hand2").pack(side="left")
        return frame

    def _slider(self, parent, label, var, lo, hi, cmd=None, suffix=""):
        row = tk.Frame(parent, bg=CARD)
        row.pack(fill="x", pady=6)
        top = tk.Frame(row, bg=CARD)
        top.pack(fill="x")
        tk.Label(top, text=label, bg=CARD, fg=TEXT, anchor="e",
                 font=(FONT, 11)).pack(side="right")
        val = tk.Label(top, bg=CARD, fg=ACCENT_BRIGHT,
                       font=(FONT, 11, "bold"))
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
            font=(FONT, 11, "bold"), padx=14, pady=7, cursor="hand2")
        self.status_pill.pack(side="left", padx=(0, 10))
        self.gear_btn = tk.Button(
            left_head, text="⚙", command=self._toggle_advanced,
            bg=CARD, fg=TEXT, activebackground=CARD2, activeforeground=TEXT,
            relief="flat", highlightbackground=BORDER, highlightthickness=1,
            font=(FONT, 15), padx=12, pady=3, cursor="hand2")
        self.gear_btn.pack(side="left")
        # right: logo + name + slogan (logo click = overlay preview)
        right_head = tk.Frame(header, bg=BG)
        right_head.pack(side="right")
        try:
            img = tk.PhotoImage(file=resource_path("icon.png"))
            self._logo_img = img.subsample(max(1, img.width() // 92))
            logo = tk.Label(right_head, image=self._logo_img, bg=BG, cursor="hand2")
            logo.pack(side="right", padx=(14, 0))
            logo.bind("<Button-1>", lambda e: self._show_test_overlay())
        except Exception:
            self._logo_img = None
        titles = tk.Frame(right_head, bg=BG)
        titles.pack(side="right")
        tk.Label(titles, text="Translator dz", bg=BG, fg=TEXT,
                 font=(FONT_TITLE, 26, "bold"), anchor="e").pack(anchor="e")
        tk.Label(titles, text="ترجمة فورية • دقيقة • بدون تعقيد",
                 bg=BG, fg=MUTED, font=(FONT, 11), anchor="e").pack(anchor="e")
        tk.Label(titles, text="English → العربية  •  اللعبة Windowed أو Borderless  •  إنترنت للجمل الجديدة",
                 bg=BG, fg=MUTED, font=(FONT, 9), anchor="e").pack(anchor="e", pady=(3, 0))

        # ---------- two columns ----------
        cols = tk.Frame(self.root, bg=BG)
        cols.pack(fill="both", expand=True, padx=22, pady=4)
        main_col = tk.Frame(cols, bg=BG)
        main_col.pack(side="right", fill="both", expand=True, padx=(8, 0))
        side_col = tk.Frame(cols, bg=BG, width=380)
        side_col.pack(side="left", fill="y", padx=(0, 8))
        side_col.pack_propagate(False)

        # main column: actions
        self.start_btn = tk.Button(
            main_col, text="▶   ابدأ الترجمة      (F / F8)", command=self.toggle,
            bg=ACCENT, fg="white", activebackground=ACCENT_D,
            activeforeground="white", relief="flat",
            font=(FONT, 16, "bold"), pady=16, cursor="hand2")
        self.start_btn.pack(fill="x", pady=(0, 10))
        tk.Button(main_col, text="🌐   ترجم الآن      (F9)",
                  command=lambda: self.capture_once(True),
                  bg=CARD, fg=TEXT, activebackground=CARD2, activeforeground=TEXT,
                  relief="flat", highlightbackground=BORDER, highlightthickness=1,
                  font=(FONT, 13, "bold"), pady=12, cursor="hand2").pack(fill="x", pady=(0, 10))
        # permanent appearance test: judge size/shape before real translation
        self.test_btn = tk.Button(
            main_col, text="🧪   اختبار ظهور الترجمة",
            command=lambda: self._show_test_overlay(),
            bg="#2b2108", fg=GOLD, activebackground="#3a2d0c",
            activeforeground=GOLD, relief="flat",
            highlightbackground=GOLD, highlightthickness=1,
            font=(FONT, 13, "bold"), pady=12, cursor="hand2")
        self.test_btn.pack(fill="x", pady=(0, 10))
        self.selftest_btn = tk.Button(
            main_col, text="🩺   فحص شامل للبرنامج",
            command=self._run_self_test,
            bg=CARD, fg=ACCENT_BRIGHT, activebackground=CARD2,
            activeforeground=ACCENT_BRIGHT, relief="flat",
            highlightbackground=BORDER, highlightthickness=1,
            font=(FONT, 12, "bold"), pady=10, cursor="hand2")
        self.selftest_btn.pack(fill="x", pady=(0, 10))

        # auto-detect card (target icon + switch both toggle)
        auto_card = self._card(main_col)
        auto_card.pack(fill="x", pady=(0, 10))
        auto_row = tk.Frame(auto_card, bg=CARD)
        auto_row.pack(fill="x")
        self.target_btn = tk.Button(
            auto_row, text="◎", command=self._flip_auto,
            bg="#0d2b1d", fg=ACCENT_BRIGHT, activebackground="#123a28",
            activeforeground=ACCENT_BRIGHT, relief="flat",
            font=(FONT, 20, "bold"), padx=14, pady=8, cursor="hand2")
        self.target_btn.pack(side="right", padx=(12, 0))
        auto_texts = tk.Frame(auto_card, bg=CARD)
        auto_texts.pack(side="right", fill="x", expand=True)
        tk.Label(auto_texts, text="التعرّف التلقائي على موضع الحوار", bg=CARD, fg=TEXT,
                 font=(FONT, 12, "bold"), anchor="e").pack(fill="x")
        tk.Label(auto_texts, text="اكتشاف تلقائي لمنطقة النص في نافذة اللعبة (يفضّل الأسفل)",
                 bg=CARD, fg=MUTED, font=(FONT, 10), anchor="e",
                 wraplength=330, justify="right").pack(fill="x")
        self.auto_switch = tk.Button(
            auto_row, text="●━━", command=self._flip_auto,
            bg=CARD, fg=ACCENT_BRIGHT, activebackground=CARD,
            activeforeground=ACCENT_BRIGHT, relief="flat",
            font=(FONT, 16, "bold"), cursor="hand2")
        self.auto_switch.pack(side="left")

        tk.Button(main_col, text="↻   إعادة البحث عن موضع الحوار",
                  command=self._rescan_now,
                  bg=CARD, fg=TEXT, activebackground=CARD2, activeforeground=TEXT,
                  relief="flat", highlightbackground=BORDER, highlightthickness=1,
                  font=(FONT, 12), pady=11, cursor="hand2").pack(fill="x", pady=(0, 10))

        # status / last english
        status_card = self._card(main_col)
        status_card.pack(fill="both", expand=True)
        self.status = tk.Label(status_card, text="", bg=CARD, fg=TEXT,
                               wraplength=470, justify="right", anchor="e",
                               font=(FONT, 11))
        self.status.pack(fill="x", pady=2)
        self.last_en = tk.Label(status_card, text="", bg=CARD, fg=MUTED,
                                wraplength=470, justify="left", anchor="w",
                                font=(FONT, 10))
        self.last_en.pack(fill="x", pady=2)
        self.diag = tk.Label(status_card, text="", bg=CARD, fg=GOLD,
                             wraplength=470, justify="right", anchor="e",
                             font=(FONT, 9))
        self.diag.pack(fill="x", pady=(6, 2))

        # settings column: font controls + live preview (eye = test sticker)
        settings = self._card(side_col, "إعدادات الخطوط والترجمة", icon="👁",
                              icon_cmd=self._show_test_overlay)
        settings.pack(fill="both", expand=True)
        for label, var, values in (
                ("خط الترجمة", self.trans_family, ["Tajawal", "Cairo"]),
                ("وزن خط الترجمة", self.trans_weight,
                 [WEIGHT_LABELS[w] for w in ("normal", "medium", "bold")])):
            row = tk.Frame(settings, bg=CARD)
            row.pack(fill="x", pady=4)
            tk.Label(row, text=label, bg=CARD, fg=TEXT, anchor="e",
                     font=(FONT, 11)).pack(side="right", padx=(8, 0))
            ttk.Combobox(row, textvariable=var, values=values,
                         state="readonly", font=(FONT, 11),
                         width=14).pack(side="left", fill="x", expand=True)
        self._slider(settings, "حجم خط الترجمة", self.font_size, 14, 40,
                     suffix=" px")
        self._slider(settings, "شفافية الملصق", self.opacity, 40, 100,
                     suffix="%")
        self._slider(settings, "حجم خط التطبيق", self.app_font_size, 9, 15,
                     suffix=" pt")
        # In-app preview: same text/colors/padding/font as the real sticker.
        self.preview = tk.Label(
            settings, text=shape_arabic(TEST_TEXT),
            bg="black", fg="#ffe9a8", font=(FONT, 22, "bold"),
            padx=18, pady=10, wraplength=320, justify="center",
            highlightbackground=ACCENT_BRIGHT, highlightthickness=1,
            cursor="hand2")
        self.preview.pack(fill="x", pady=(10, 8))
        self.preview.bind("<Button-1>", lambda e: self._show_test_overlay())
        tk.Button(settings, text="🧪  اختبار ظهور الترجمة فوق اللعبة",
                  command=self._show_test_overlay, bg="#2b2108", fg=GOLD,
                  activebackground="#3a2d0c", activeforeground=GOLD,
                  relief="flat", highlightbackground=GOLD,
                  highlightthickness=1,
                  font=(FONT, 11, "bold"), pady=8, cursor="hand2").pack(fill="x")

        # ---------- advanced manual region (gear toggles) ----------
        self.advanced = self._card(self.root, "⚙  إعدادات متقدمة — منطقة الحوار اليدوية")
        self.detected_label = tk.Label(
            self.advanced,
            text="المنطقة المكتشفة: لم تُمسح بعد — شغّل الترجمة أو اضغط إعادة البحث.",
            bg=CARD, fg=GOLD, wraplength=900, justify="right", anchor="e",
            font=(FONT, 10))
        self.detected_label.pack(fill="x", pady=(0, 4))
        self.preset_var = tk.StringVar(value="حوار سفلي (افتراضي)")
        combo = ttk.Combobox(self.advanced, textvariable=self.preset_var,
                             values=list(PRESETS.keys()), state="readonly",
                             font=(FONT, 11))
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
                 font=(FONT, 10)).pack(side="left")
        tk.Label(footer, text="F / F8 بدء وإيقاف  •  F9 ترجمة الآن  •  Esc إخفاء الملصق",
                 bg=BG, fg=MUTED, font=(FONT, 9)).pack(side="left", padx=18)
        # cache stats (list icon opens cache folder)
        cache_box = tk.Frame(footer, bg=BG)
        cache_box.pack(side="right", padx=(18, 0))
        tk.Button(cache_box, text="☰", command=self._open_cache_folder,
                  bg=CARD, fg=ACCENT_BRIGHT, activebackground=CARD2,
                  activeforeground=ACCENT_BRIGHT, relief="flat",
                  highlightbackground=BORDER, highlightthickness=1,
                  font=(FONT, 14), padx=10, pady=4, cursor="hand2").pack(side="right", padx=(8, 0))
        self.cache_stats = tk.Label(cache_box, text="", bg=BG, fg=MUTED,
                                    font=(FONT, 10), anchor="e", justify="right")
        self.cache_stats.pack(side="right")
        # latency (clock icon refreshes stats)
        lat_box = tk.Frame(footer, bg=BG)
        lat_box.pack(side="right")
        tk.Button(lat_box, text="🕐", command=self._refresh_stats,
                  bg=CARD, fg=ACCENT_BRIGHT, activebackground=CARD2,
                  activeforeground=ACCENT_BRIGHT, relief="flat",
                  highlightbackground=BORDER, highlightthickness=1,
                  font=(FONT, 13), padx=10, pady=4, cursor="hand2").pack(side="right", padx=(8, 0))
        self.latency = tk.Label(lat_box, text="زمن الترجمة: —", bg=BG, fg=TEXT,
                                font=(FONT, 12, "bold"), anchor="e")
        self.latency.pack(side="right")
        self._sync_auto_switch()

    # ---------- UI helpers ----------
    def _flip_auto(self):
        self.auto_region.set(not self.auto_region.get())
        self._sync_auto_switch()
        self._schedule_save_settings()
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
            self.root.geometry("1040x820")
        else:
            self.advanced.pack(fill="x", padx=22, pady=6,
                               before=self.footer)
            self._advanced_open = True
            self.root.geometry("1040x1060")

    def _open_cache_folder(self):
        folder = os.path.dirname(CACHE_PATH) or "."
        try:
            if sys.platform.startswith("win"):
                os.startfile(folder)  # noqa: S606 - user-clicked, own folder
            elif sys.platform == "darwin":
                subprocess.Popen(["open", folder])
            else:
                subprocess.Popen(["xdg-open", folder])
            self.set_status("تم فتح مجلد الذاكرة المؤقتة (cache.json).")
        except Exception:
            self.set_status(f"مجلد الذاكرة المؤقتة: {folder}")

    def _sync_running_ui(self):
        if self.running:
            self.start_btn.config(text="⏸   إيقاف الترجمة      (F / F8)", bg=DANGER)
            self.status_pill.config(text="●  الترجمة تعمل", fg="#fca5a5")
        else:
            self.start_btn.config(text="▶   ابدأ الترجمة      (F / F8)", bg=ACCENT)
            self.status_pill.config(text="●  جاهز للترجمة", fg=ACCENT_BRIGHT)

    # ---------- fonts / settings ----------
    def _current_settings(self):
        return {
            "app_font_size": self.app_font_size.get(),
            "translation_font_family": self.trans_family.get(),
            "translation_font_weight": WEIGHT_VALUES.get(
                self.trans_weight.get(), "bold"),
            "translation_font_size": self.font_size.get(),
            "opacity": self.opacity.get(),
            "auto_region": bool(self.auto_region.get()),
            "region": list(self.region),
        }

    def _schedule_save_settings(self):
        if self._save_after_id is not None:
            try:
                self.root.after_cancel(self._save_after_id)
            except Exception:
                pass
        def _save():
            self._save_after_id = None
            try:
                self.settings = save_settings(
                    SETTINGS_PATH, self._current_settings())
            except Exception:
                pass  # appearance still applies for this session
        self._save_after_id = self.root.after(400, _save)

    def _translation_font(self):
        family, size, weight = translation_font_spec(self._current_settings())
        # Resolve against actually-registered families (bundled on Windows;
        # fall back gracefully elsewhere).
        try:
            import tkinter.font as tkfont
            families = set(tkfont.families(self.root))
        except Exception:
            families = set()
        if families and family not in families:
            if family.startswith("Cairo"):
                family = next((f for f in families if f.startswith("Cairo")),
                              FONT)
            elif family == "Tajawal Medium":
                family, weight = "Tajawal", "bold"
            else:
                family = FONT
        return (family, size, weight)

    def _record_base_fonts(self):
        """Remember every interface widget's designed font so the app
        font-size control can scale them all proportionally."""
        import tkinter.font as tkfont
        self._base_fonts = []
        def walk(widget):
            for child in widget.winfo_children():
                if child in (self.overlay, self.overlay_label, self.preview):
                    continue
                try:
                    spec = tkfont.Font(font=child.cget("font")).actual()
                    self._base_fonts.append(
                        (child, spec["family"], abs(spec["size"]),
                         spec["weight"]))
                except Exception:
                    pass
                walk(child)
        walk(self.root)

    def _apply_app_font_size(self):
        scale = self.app_font_size.get() / 11.0
        for widget, family, size, weight in getattr(self, "_base_fonts", []):
            try:
                widget.config(font=(family, max(8, round(size * scale)),
                                    weight))
            except Exception:
                pass
        try:
            self.root.option_add("*TCombobox*Listbox.font",
                                 (FONT, self.app_font_size.get()))
        except Exception:
            pass

    def _on_font_settings_changed(self):
        self._apply_app_font_size()
        self._apply_overlay_style()
        self._schedule_save_settings()

    # ---------- overlay sticker + permanent appearance test ----------
    def _build_overlay(self):
        self.overlay = tk.Toplevel(self.root)
        self.overlay.overrideredirect(True)
        self.overlay.attributes("-topmost", True)
        self.overlay.configure(bg="black")
        self.overlay_label = tk.Label(
            self.overlay, text="", bg="black", fg="#ffe9a8",
            font=self._translation_font(),
            wraplength=1200, justify="center", padx=18, pady=10,
            highlightbackground=ACCENT_BRIGHT, highlightthickness=1)
        self.overlay_label.pack()
        self._apply_overlay_style()
        self.overlay.withdraw()

    def _apply_overlay_style(self):
        font = self._translation_font()
        self.overlay_label.config(font=font)
        self.preview.config(font=font)
        try:
            self.overlay.attributes("-alpha", max(0.4, self.opacity.get() / 100))
        except Exception:
            pass
        # Live-update the test sticker while it is on screen, so font /
        # size / opacity changes can be judged immediately.
        if self._test_visible and self._overlay_visible:
            self._position_overlay()
            self.overlay.lift()

    def _region_box_screen(self):
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        x, y, w, h = self.region
        return {"left": int(sw * x / 100), "top": int(sh * y / 100),
                "width": max(50, int(sw * w / 100)),
                "height": max(30, int(sh * h / 100))}

    def _position_overlay(self, box=None):
        box = box or self._region_box_screen()
        wrap = max(320, min(1200, int(box["width"] * 0.92)))
        self.overlay_label.config(wraplength=wrap)
        self.overlay.update_idletasks()
        w, h = self.overlay.winfo_reqwidth(), self.overlay.winfo_reqheight()
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        x, y = overlay_position(box, w, h, sw, sh)
        self.overlay.geometry(f"+{x}+{y}")
        self.overlay.attributes("-topmost", True)

    def _hide_overlay(self):
        self._overlay_token += 1
        self._overlay_visible = False
        self._test_visible = False
        self._real_shown = False
        try:
            self.overlay.withdraw()
        except Exception:
            pass

    def _show_test_overlay(self, duration_ms=TEST_DURATION_MS):
        """Permanent built-in test: realistic Arabic sticker with exactly
        the current translation style, to verify size/shape/appearance
        before real translation is placed over the game."""
        try:
            self._overlay_token += 1
            token = self._overlay_token
            self._real_shown = False
            self.overlay_label.config(text=shape_arabic(TEST_TEXT))
            self._apply_overlay_style()
            self._position_overlay()
            self.overlay.deiconify()
            self.overlay.lift()
            self._overlay_visible = True
            self._test_visible = True
        except Exception as exc:
            self.set_status(f"تعذّر عرض اختبار ظهور الترجمة: {exc}")
            self.set_diag("أعد تشغيل البرنامج، وتأكد أن اللعبة Borderless أو Windowed.")
            return
        family, size, _weight = self._translation_font()
        seconds = max(1, round(duration_ms / 1000))
        self.set_status(
            f"تم عرض اختبار ظهور الترجمة لمدة {seconds} ثوانٍ بنفس الخط "
            "والحجم والشفافية الحالية. إذا لم يظهر فوق اللعبة، اجعلها "
            "في وضع Borderless أو Windowed.")
        self.set_diag(
            f"اختبار المظهر: الخط {family}، الحجم {size}px، "
            f"الشفافية {self.opacity.get()}%. عدّل الإعدادات وسيتحدث الاختبار مباشرة.")
        def _hide_test():
            # Never hide a real translation that replaced the test.
            if test_timer_should_hide(token, self._overlay_token,
                                      self._real_shown):
                self._hide_overlay()
        self.root.after(duration_ms, _hide_test)

    # Backwards-compatible alias (logo/eye/preview clicks).
    _preview_overlay = _show_test_overlay

    def _typing_in_app(self):
        """True only when this app is focused and an editable field has
        focus, so F still works while the game is focused."""
        try:
            focused = self.root.focus_displayof()
            if focused is None:
                return False
            return focused.winfo_class() in (
                "Entry", "Text", "TCombobox", "Combobox")
        except Exception:
            return False

    def _hotkey_toggle(self):
        if self._typing_in_app():
            return
        log_event("Hotkey F/F8 pressed: toggling translation")
        self.toggle()

    def _bind_hotkeys(self):
        self.root.bind("<F8>", lambda e: self._hotkey_toggle())
        self.root.bind("<F9>", lambda e: self.capture_once(True))
        self.root.bind("<Escape>", lambda e: self._hide_overlay())
        self.root.bind("<KeyPress-f>", lambda e: self._hotkey_toggle())
        self.root.bind("<KeyPress-F>", lambda e: self._hotkey_toggle())
        try:
            import keyboard
            keyboard.add_hotkey(
                "f", lambda: self.root.after(0, self._hotkey_toggle),
                suppress=False)
            keyboard.add_hotkey(
                "f8", lambda: self.root.after(0, self._hotkey_toggle))
            keyboard.add_hotkey(
                "f9", lambda: self.root.after(
                    0, lambda: self.capture_once(True)))
            keyboard.add_hotkey(
                "esc", lambda: self.root.after(0, self._hide_overlay))
            self.hotkeys_ready = True
            log_event("Global hotkeys ready: F, F8, F9, Esc")
        except Exception as exc:
            self.hotkeys_ready = False
            self.hotkey_error = f"{type(exc).__name__}: {exc}"
            log_event(f"Global hotkey registration failed: {self.hotkey_error}")

    # ---------- built-in self-test ----------
    def _run_self_test(self):
        self.set_status("جارٍ الفحص الشامل: التقاط الشاشة، قراءة نص إنجليزي، الترجمة، وعرض الملصق…")
        self.set_diag("الفحص الشامل قيد التنفيذ.")
        log_event("Self-test started")
        threading.Thread(target=self._self_test_job, daemon=True).start()

    def _self_test_job(self):
        results = []

        def record(stage, ok, detail):
            results.append((stage, ok, detail))
            log_event(f"SELF-TEST {stage}: {'OK' if ok else 'FAIL'} - {detail}")

        try:
            import mss
            with mss.mss() as sct:
                monitor = sct.monitors[1] if len(sct.monitors) > 1 \
                    else sct.monitors[0]
                img = self._grab(sct, self._region_pixels(monitor))
            record("التقاط الشاشة", img.width > 0 and img.height > 0,
                   f"{img.width}x{img.height}")
        except Exception as exc:
            record("التقاط الشاشة", False, f"{type(exc).__name__}: {exc}")

        sample = "The door is open. Follow me now."
        try:
            if self.ocr.engine is None:
                raise RuntimeError(self.ocr.error or "محرك OCR غير متاح")
            from PIL import Image, ImageDraw, ImageFont
            canvas = Image.new("RGB", (1500, 320), "black")
            draw = ImageDraw.Draw(canvas)
            font = None
            for candidate in (
                    resource_path(os.path.join("fonts", "Tajawal-Bold.ttf")),
                    "arial.ttf", "DejaVuSans-Bold.ttf"):
                try:
                    font = ImageFont.truetype(candidate, 72)
                    break
                except Exception:
                    continue
            draw.text((50, 110), sample, fill="white", font=font)
            ocr_text = self.ocr.read(canvas)
            ok = "door" in ocr_text.lower() and "open" in ocr_text.lower()
            detail = f"النص المقروء: {ocr_text or 'لا شيء'}"
            if self.ocr.last_error:
                detail += f" | خطأ: {self.ocr.last_error}"
            record("قراءة النص OCR", ok, detail)
        except Exception as exc:
            record("قراءة النص OCR", False, f"{type(exc).__name__}: {exc}")

        try:
            arabic, from_cache = self.translator.translate(sample)
            record("الترجمة", bool(arabic),
                   f"{arabic or 'لا نتيجة'} "
                   f"({'من الذاكرة' if from_cache else 'من Google'})")
        except Exception as exc:
            record("الترجمة", False, f"{type(exc).__name__}: {exc}")

        try:
            self.root.after(0, lambda: self._show_test_overlay())
            record("عرض الملصق", True, "تم إرسال ملصق الاختبار إلى الشاشة")
        except Exception as exc:
            record("عرض الملصق", False, f"{type(exc).__name__}: {exc}")

        failed = [r for r in results if not r[1]]
        summary = " • ".join(
            f"{stage}: {'ناجح' if ok else 'فاشل'}"
            for stage, ok, _ in results)
        if failed:
            stage, _, detail = failed[0]
            self.set_status(
                f"الفحص الشامل: توقّف عند مرحلة «{stage}». {detail}")
        else:
            self.set_status(
                "الفحص الشامل ناجح كاملًا: الالتقاط والقراءة والترجمة والملصق تعمل.")
        self.set_diag(summary + f" • السجل: {LOG_PATH}")
        self.root.after(0, lambda: self.last_en.config(
            text=" | ".join(f"{s}: {d}" for s, _, d in results)))

    # ---------- region ----------
    def _toggle_auto(self):
        if self.auto_region.get():
            self.last_scan = 0.0
            self.set_status("تم تفعيل التعرّف التلقائي: جارٍ مسح أسفل الشاشة لتحديد موضع الحوار.")
            self._rescan_now()
        else:
            self.set_status("تم تفعيل الوضع اليدوي: عدّل منطقة الحوار من الإعدادات المتقدمة (⚙).")

    def _rescan_now(self):
        self.last_scan = 0.0
        self.set_status("جارٍ إعادة مسح الشاشة بحثًا عن الحوار…")
        self.capture_once(True)

    def _apply_preset(self, _event=None):
        self.auto_region.set(False)
        self._sync_auto_switch()
        self.region = PRESETS[self.preset_var.get()]
        for key, value in zip("xywh", self.region):
            self.sliders[key].set(value)
        self._schedule_save_settings()
        self.set_status(f"تم اختيار المنطقة اليدوية: {self.preset_var.get()}.")

    def _read_sliders(self):
        if self.auto_region.get():
            self.auto_region.set(False)
            self._sync_auto_switch()
        self.region = tuple(max(1, self.sliders[k].get()) if k in "wh"
                            else self.sliders[k].get() for k in "xywh")
        if hasattr(self, "_save_after_id"):
            self._schedule_save_settings()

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

    def _region_pixels(self, monitor, region=None):
        x, y, w, h = region or self.region
        return {
            "left": monitor["left"] + int(monitor["width"] * x / 100),
            "top": monitor["top"] + int(monitor["height"] * y / 100),
            "width": max(50, int(monitor["width"] * w / 100)),
            "height": max(30, int(monitor["height"] * h / 100)),
        }

    # ---------- status / diagnostics (thread-safe) ----------
    def set_status(self, msg):
        try:
            self.root.after(0, lambda: self.status.config(text=msg))
        except Exception:
            pass

    def set_diag(self, reason=""):
        x, y, w, h = self.region
        text = (f"التشخيص: المحرك {self.ocr.name} • المنطقة "
                f"يسار {x}% أعلى {y}% عرض {w}% ارتفاع {h}%")
        if reason:
            text += f" • {reason}"
        try:
            self.root.after(0, lambda: self.diag.config(text=text))
        except Exception:
            pass

    # ---------- capture / OCR / translate ----------
    def toggle(self):
        if self.running:
            self.running = False
            self._start_generation += 1
            self._sync_running_ui()
            log_event("Translation stopped")
            self.set_status("تم إيقاف الترجمة.")
            self._hide_overlay()
        else:
            if self.ocr.engine is None:
                self.set_status("تعذّر البدء: محرك قراءة النص غير متاح في هذا الإصدار.")
                self.set_diag(f"سبب تعذّر القراءة: {self.ocr.error or 'غير معروف'}")
                return
            log_event(f"Start requested. OCR={self.ocr.name} region={self.region} auto={self.auto_region.get()}")
            self.running = True
            self.last_frame = None
            self.last_text = ""
            self.last_scan = 0.0
            self.last_ocr_time = 0.0
            self.empty_streak = 0
            self._sync_running_ui()
            # Brief appearance test first, so size/shape/visibility are
            # verified before scanning; then the worker starts (the scan
            # itself hides the sticker so it is never OCR'd).
            self._start_generation += 1
            generation = self._start_generation
            self._show_test_overlay(duration_ms=START_TEST_DURATION_MS)
            self.set_diag("اختبار المظهر أولًا، ثم يبدأ مسح الحوار مباشرة.")
            def _begin_scan():
                if not self.running or generation != self._start_generation:
                    return
                self._hide_overlay()
                self.set_status("جارٍ بدء الترجمة: مسح فوري لأسفل الشاشة بحثًا عن الحوار…")
                self.worker = threading.Thread(target=self._loop, daemon=True)
                self.worker.start()
            self.root.after(START_TEST_DURATION_MS, _begin_scan)

    def _loop(self):
        import mss
        while self.running:
            try:
                with mss.mss() as sct:
                    monitor = sct.monitors[1] if len(sct.monitors) > 1 \
                        else sct.monitors[0]
                    while self.running:
                        try:
                            self._capture_and_process(sct, monitor, force=False)
                        except Exception as exc:
                            self.set_status(f"حدث خطأ أثناء الفحص: {exc}")
                            self.set_diag("سيُعاد المحاولة تلقائيًا. تأكد أن اللعبة Borderless أو Windowed.")
                            time.sleep(1.0)
                        time.sleep(0.25)
            except Exception as exc:
                # Capture itself failed (e.g. exclusive fullscreen / display
                # change): say so visibly and keep retrying, never die silently.
                self.set_status(f"تعذّر التقاط الشاشة: {exc}")
                self.set_diag("اجعل اللعبة في وضع Borderless أو Windowed ثم انتظر إعادة المحاولة.")
                time.sleep(2.0)

    def capture_once(self, force=False):
        def job():
            try:
                import mss
                with mss.mss() as sct:
                    monitor = sct.monitors[1] if len(sct.monitors) > 1 \
                        else sct.monitors[0]
                    self._capture_and_process(sct, monitor, force=force)
            except Exception as exc:
                self.set_status(f"تعذّر تنفيذ الفحص: {exc}")
                self.set_diag("تأكد أن اللعبة Borderless أو Windowed وأن البرنامج يعمل بصلاحيات عادية.")
        threading.Thread(target=job, daemon=True).start()

    def _grab(self, sct, box):
        from PIL import Image
        shot = sct.grab(box)
        return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")

    def _scan_dialogue_region(self, sct, monitor):
        """Scan the bottom of the screen, OCR blocks, pick the dialogue
        region (biased to the bottom third). Returns (result, box)."""
        self.root.after(0, self._hide_overlay)
        time.sleep(0.06)
        scan_box = {
            "left": monitor["left"],
            "top": monitor["top"] + int(monitor["height"] * SCAN_TOP_PCT / 100),
            "width": monitor["width"],
            "height": int(monitor["height"] * (100 - SCAN_TOP_PCT) / 100),
        }
        img = self._grab(sct, scan_box)
        blocks = self.ocr.read_blocks(img)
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
            self.region = tuple(result["region"])
            self.root.after(0, self.detected_label.config, {
                "text": "المنطقة المكتشفة: لم يُعثر على حوار واضح تلقائيًا، "
                        "تُستخدم المنطقة السفلية الافتراضية."})
        return result, self._region_pixels(monitor)

    def _translate_and_show(self, text, box, ocr_ms=0):
        self.last_text = text
        log_event(f"OCR text found region={self.region}: {text!r}")
        self.set_status("تم العثور على نص، جارٍ ترجمته الآن…")
        self.set_diag(f"آخر نص إنجليزي: {text[:90]}")
        t1 = time.time()
        try:
            arabic, from_cache = self.translator.translate(text)
        except Exception as exc:
            log_event(f"Translation failed for {text!r}: {type(exc).__name__}: {exc}")
            self.set_status("تعذّرت الترجمة: تحقق من اتصال الإنترنت ثم أعد المحاولة.")
            self.set_diag(f"آخر نص إنجليزي: {text[:70]} • خطأ الترجمة: {exc}")
            return
        if not arabic:
            self.set_status("تعذّرت الترجمة: لم يُرجع محرك الترجمة أي نتيجة. تحقق من الإنترنت.")
            self.set_diag(f"آخر نص إنجليزي: {text[:90]}")
            return
        total = ocr_ms + int((time.time() - t1) * 1000)
        source = "من الذاكرة المؤقتة ⚡" if from_cache else "من الإنترنت"
        self.root.after(0, self._show, text, arabic, total, source, box)

    def _capture_and_process(self, sct, monitor, force=False):
        if self.ocr.engine is None:
            self.set_status("محرك قراءة النص غير متاح، لن تعمل الترجمة.")
            self.set_diag(f"سبب تعذّر القراءة: {self.ocr.error or 'غير معروف'}")
            return

        # --- automatic region: scan, then ALWAYS fall back to OCR of the
        # bottom region instead of doing nothing when auto finds nothing.
        if self.auto_region.get():
            scan_due = (force or self.detected_region is None
                        and time.time() - self.last_scan > 5
                        or time.time() - self.last_scan > 30
                        or self.empty_streak >= 4
                        and time.time() - self.last_scan > 5)
            if scan_due:
                self.set_status("جارٍ مسح أسفل الشاشة بحثًا عن موضع الحوار…")
                result, box = self._scan_dialogue_region(sct, monitor)
                if result["source"] == "auto" and is_meaningful_text(result["text"]):
                    self.empty_streak = 0
                    if force or text_is_new(self.last_text, result["text"]):
                        self._translate_and_show(result["text"], box)
                    else:
                        self.set_status("الحوار نفسه ما يزال ظاهرًا، الترجمة معروضة.")
                        self.root.after(0, self.overlay.deiconify)
                        self.root.after(0, self.overlay.lift)
                        self._overlay_visible = True
                    return
                # Auto found nothing clear: OCR the fallback bottom region now.
                self.set_status("لم يُعثر على حوار واضح تلقائيًا، جارٍ فحص المنطقة السفلية الافتراضية…")
                fallback_box = self._region_pixels(
                    monitor, PRESETS["حوار سفلي (افتراضي)"])
                t0 = time.time()
                fallback_text = self.ocr.read(self._grab(sct, fallback_box))
                self.last_ocr_time = time.time()
                decision = fallback_decision(result, fallback_text)
                if decision["action"] == "translate":
                    self.empty_streak = 0
                    if force or text_is_new(self.last_text, decision["text"]):
                        self._translate_and_show(
                            decision["text"], fallback_box,
                            ocr_ms=int((time.time() - t0) * 1000))
                    return
                self.empty_streak += 1
                log_event(f"No dialogue text found. region={self.region} ocr_error={self.ocr.last_error}")
                self.set_status("لم يُعثر على نص حوار في أسفل الشاشة. تأكد أن الحوار ظاهر وأن اللعبة Borderless أو Windowed، وما يزال الفحص مستمرًا.")
                self.set_diag("آخر فحص: لا نص مقروء في المنطقة السفلية.")
                if force:
                    return
                # fall through to normal region watching below

        # --- watch current region (manual, detected, or fallback) ---
        box = self._region_pixels(monitor)
        sticker_was_visible = self._overlay_visible
        if sticker_was_visible:
            self.root.after(0, self._hide_overlay)
            time.sleep(0.06)
        img = self._grab(sct, box)
        small = img.convert("L").resize((96, 24))
        pixels = list(small.getdata())
        changed = frame_changed(self.last_frame, pixels, threshold=1.2)
        retry_due = time.time() - self.last_ocr_time > 1.5
        if not force and not changed and not retry_due:
            if sticker_was_visible:
                self.root.after(0, self.overlay.deiconify)
                self.root.after(0, self.overlay.lift)
                self._overlay_visible = True
            return
        self.last_frame = pixels
        self.last_ocr_time = time.time()
        t0 = time.time()
        text = self.ocr.read(img)
        ocr_ms = int((time.time() - t0) * 1000)
        if not is_meaningful_text(text):
            self.empty_streak += 1
            if force or self.empty_streak in (1, 4, 12):
                self.set_status("لم يُعثر على نص حوار مقروء في المنطقة الحالية. تأكد أن الحوار ظاهر وأن اللعبة Borderless أو Windowed، وما يزال الفحص مستمرًا.")
                self.set_diag("آخر فحص: لا نص مقروء. جرّب تكبير خط الحوار في إعدادات اللعبة.")
            return
        self.empty_streak = 0
        if not force and not text_is_new(self.last_text, text):
            if sticker_was_visible:
                self.root.after(0, self.overlay.deiconify)
                self.root.after(0, self.overlay.lift)
                self._overlay_visible = True
            return
        self._translate_and_show(text, box, ocr_ms=ocr_ms)

    def _show(self, english, arabic, total_ms, source, box):
        # Real translation replaces any test sticker; bumping the token
        # guarantees the test timer can never hide it.
        self._overlay_token += 1
        self._test_visible = False
        self._real_shown = True
        self.overlay_label.config(text=shape_arabic(arabic))
        self._apply_overlay_style()
        self._position_overlay(box)
        self.overlay.deiconify()
        self.overlay.lift()
        self._overlay_visible = True
        self.latency.config(text=f"زمن الترجمة: {total_ms}ms  ({source})")
        self.last_en.config(text=english)
        log_event(f"Translation shown: {english!r} -> {arabic!r} ({total_ms}ms, {source})")
        self.set_status("تمت الترجمة وعرضها فوق اللعبة.")
        self.set_diag(f"آخر نص إنجليزي: {english[:90]}")
        self._refresh_stats()
        if self.running:
            self.root.after(1200, self._keep_overlay_on_top)

    def _keep_overlay_on_top(self):
        if self.running and self.overlay.winfo_viewable():
            try:
                self.overlay.attributes("-topmost", True)
                self.overlay.lift()
            except Exception:
                pass
            self.root.after(1200, self._keep_overlay_on_top)

    def _refresh_stats(self):
        total = self.translator.hits + self.translator.misses
        rate = f"{round(100 * self.translator.hits / total)}%" if total else "—"
        self.cache_stats.config(
            text=f"الجمل المحفوظة: {len(self.cache)}  •  من الذاكرة: {self.translator.hits}  •  "
                 f"من الإنترنت: {self.translator.misses}  •  نسبة الذاكرة: {rate}")

def main():
    enable_dpi_awareness()
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
