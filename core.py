"""Core logic for Translator dz prototype: cache + change detection.

Kept dependency-free so it can be unit-tested anywhere.
"""
import hashlib
import json
import os
import re


def normalize_text(text: str) -> str:
    """Normalize OCR text for cache keys and comparison."""
    if not text:
        return ""
    text = text.replace("\n", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip().lower()


def frame_signature(gray_pixels) -> str:
    """Hash of a small grayscale frame (list/bytes of ints 0-255)."""
    data = bytes(int(p) & 0xFF for p in gray_pixels)
    return hashlib.sha1(data).hexdigest()


def frame_changed(old_pixels, new_pixels, threshold: float = 6.0) -> bool:
    """True if mean absolute pixel difference exceeds threshold.

    Pixels are flat sequences of grayscale values 0-255, same length.
    """
    if old_pixels is None:
        return True
    if len(old_pixels) != len(new_pixels) or len(new_pixels) == 0:
        return True
    total = 0
    for a, b in zip(old_pixels, new_pixels):
        total += abs(int(a) - int(b))
    mean_diff = total / len(new_pixels)
    return mean_diff > threshold


def text_is_new(old_text: str, new_text: str) -> bool:
    """True if normalized new text differs meaningfully from old."""
    old_n = normalize_text(old_text)
    new_n = normalize_text(new_text)
    if not new_n:
        return False
    if old_n == new_n:
        return False
    # Ignore tiny OCR jitter: if one contains the other and lengths close
    if old_n and (old_n in new_n or new_n in old_n):
        if abs(len(old_n) - len(new_n)) <= 3:
            return False
    return True


class TranslationCache:
    """JSON file cache: normalized english -> arabic."""

    def __init__(self, path: str):
        self.path = path
        self.data = {}
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    self.data = loaded
            except Exception:
                self.data = {}

    def get(self, text: str):
        return self.data.get(normalize_text(text))

    def put(self, text: str, translation: str) -> None:
        key = normalize_text(text)
        if not key or not translation:
            return
        self.data[key] = translation
        self.save()

    def save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def __len__(self):
        return len(self.data)


# ---------- automatic dialogue-region detection ----------
# Blocks are dicts: {"x","y","w","h","text","confidence"(0..1 optional)}
# Coordinates are pixels inside the scanned image. Regions returned are
# percentages of the full screen: (x, y, w, h), like the manual presets.

DEFAULT_REGION = (10, 78, 80, 18)
# Scan starts a little above the bottom third so dialogue boxes sitting at
# ~60% height are still found, but scoring strongly prefers the bottom.
SCAN_TOP_PCT = 52
MIN_AUTO_SCORE = 18.0


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def candidate_bands():
    """Overlapping horizontal bands (top_pct, bottom_pct) of the screen,
    densest near the bottom where subtitles usually live."""
    return [(52, 68), (60, 76), (66, 82), (72, 88), (78, 94), (84, 100)]


def block_text_quality(text: str) -> float:
    """0..1: how much this looks like a real English sentence fragment."""
    t = (text or "").strip()
    if len(t) < 3:
        return 0.0
    letters = sum(c.isalpha() for c in t)
    if letters < 3:
        return 0.0
    alpha_ratio = letters / len(t)
    words = [w for w in re.split(r"\s+", t) if any(c.isalpha() for c in w)]
    if not words:
        return 0.0
    avg_word = sum(len(w) for w in words) / len(words)
    # Real words average ~4-5 chars; OCR noise is 1-2 or one giant blob.
    word_score = 1.0 if 3 <= avg_word <= 8 else (0.5 if avg_word >= 2 else 0.15)
    vowel_words = sum(1 for w in words if re.search(r"[aeiouAEIOU]", w))
    vowel_ratio = vowel_words / len(words)
    return _clamp(alpha_ratio, 0, 1) * word_score * (0.25 + 0.75 * vowel_ratio)


def score_block(block, screen_w: int, screen_h: int) -> float:
    """Score one OCR block as dialogue: text amount/quality, confidence,
    bottom bias, horizontal centeredness, sane size."""
    text = block.get("text", "")
    quality = block_text_quality(text)
    if quality <= 0:
        return 0.0
    chars = len(normalize_text(text))
    conf = block.get("confidence")
    conf = 0.75 if conf is None else _clamp(float(conf), 0.0, 1.0)
    if conf < 0.35:
        return 0.0
    cx = (block["x"] + block["w"] / 2) / max(1, screen_w)
    cy = (block["y"] + block["h"] / 2) / max(1, screen_h)
    # Bottom bias: subtitles usually in the bottom third (cy >= 0.67).
    if cy >= 0.67:
        bottom = 1.0 + (cy - 0.67) * 1.2          # up to ~1.4 at very bottom
    elif cy >= 0.52:
        bottom = 0.55 + (cy - 0.52) * 3.0         # rises to 1.0 at 0.67
    else:
        bottom = 0.25                              # top text: HUD/menus, unlikely
    centered = 1.0 - min(1.0, abs(cx - 0.5) * 1.6) * 0.45
    width_frac = block["w"] / max(1, screen_w)
    height_frac = block["h"] / max(1, screen_h)
    size = 1.0
    if width_frac < 0.04 or height_frac < 0.008:
        size = 0.4                                 # tiny: icons/numbers
    if width_frac > 0.95 or height_frac > 0.25:
        size = 0.5                                 # huge: probably not a subtitle line
    return chars * quality * conf * bottom * centered * size


def region_iou(a, b) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ix = max(0, min(ax + aw, bx + bw) - max(ax, bx))
    iy = max(0, min(ay + ah, by + bh) - max(ay, by))
    inter = ix * iy
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def smooth_region(old, new, alpha: float = 0.5):
    """Blend toward the new region so the box does not jump around."""
    if old is None:
        return tuple(int(round(v)) for v in new)
    return tuple(int(round(o + (n - o) * alpha)) for o, n in zip(old, new))


def _blocks_bbox_region(blocks, screen_w, screen_h, pad_x=4.0, pad_y=3.0):
    x1 = min(b["x"] for b in blocks) / screen_w * 100
    y1 = min(b["y"] for b in blocks) / screen_h * 100
    x2 = max(b["x"] + b["w"] for b in blocks) / screen_w * 100
    y2 = max(b["y"] + b["h"] for b in blocks) / screen_h * 100
    x = _clamp(x1 - pad_x, 0, 95)
    y = _clamp(y1 - pad_y, 0, 95)
    w = _clamp((x2 + pad_x) - x, 15, 100 - x)
    h = _clamp((y2 + pad_y) - y, 6, 100 - y)
    return (int(round(x)), int(round(y)), int(round(w)), int(round(h)))


def choose_dialogue_region(blocks, screen_w, screen_h, previous=None,
                           fallback=DEFAULT_REGION):
    """Pick the densest stable dialogue region from OCR blocks.

    Returns dict: region (pct tuple), score, text, source auto/fallback.
    previous: last auto region; gets a stability bonus so a similar-scoring
    band does not steal the box every scan.
    """
    scored = []
    for b in blocks or []:
        s = score_block(b, screen_w, screen_h)
        if s > 0:
            scored.append((s, b))
    if not scored:
        return {"region": tuple(fallback), "score": 0.0, "text": "",
                "source": "fallback"}

    best = None
    for top, bottom in candidate_bands():
        in_band = [(s, b) for s, b in scored
                   if top <= (b["y"] + b["h"] / 2) / screen_h * 100 < bottom
                   or (bottom == 100 and (b["y"] + b["h"] / 2) / screen_h * 100 >= top)]
        if not in_band:
            continue
        band_blocks = [b for _, b in in_band]
        score = sum(s for s, _ in in_band)
        # Density bonus: several lines stacked = dialogue box, not HUD.
        if len(band_blocks) >= 2:
            score *= 1.15
        region = _blocks_bbox_region(band_blocks, screen_w, screen_h)
        if previous is not None:
            score *= 1.0 + 0.35 * region_iou(previous, region)
        if best is None or score > best["score"]:
            text = " ".join(b.get("text", "").strip() for b in
                            sorted(band_blocks, key=lambda b: (b["y"], b["x"])))
            best = {"region": region, "score": score,
                    "text": normalize_text(text) and text.strip(),
                    "source": "auto"}

    if best is None or best["score"] < MIN_AUTO_SCORE:
        return {"region": tuple(fallback),
                "score": 0.0 if best is None else best["score"],
                "text": "", "source": "fallback"}
    if previous is not None and region_iou(previous, best["region"]) > 0.3:
        best["region"] = smooth_region(previous, best["region"])
    return best


# ---------- OCR text filtering / fallback decision ----------

def is_meaningful_text(text: str) -> bool:
    """True if OCR output looks like translatable English, not noise."""
    t = normalize_text(text)
    if len(t) < 3:
        return False
    letters = sum(c.isalpha() for c in t)
    if letters < 3:
        return False
    return block_text_quality(text) >= 0.25


def clean_ocr_blocks(blocks, min_confidence: float = 0.30):
    """Drop low-confidence / noise blocks, keep reading order."""
    kept = []
    for b in blocks or []:
        text = (b.get("text") or "").strip()
        conf = b.get("confidence")
        conf = 0.75 if conf is None else float(conf)
        if conf < min_confidence or not is_meaningful_text(text):
            continue
        kept.append(b)
    kept.sort(key=lambda b: (b.get("y", 0), b.get("x", 0)))
    return kept


def blocks_to_text(blocks) -> str:
    return " ".join((b.get("text") or "").strip()
                    for b in clean_ocr_blocks(blocks)).strip()


# ---------- settings (fonts / appearance) ----------
# Persisted in settings.json beside cache.json. Pure validation here so it
# is unit-testable; app.py only reads/writes the file.

DEFAULT_SETTINGS = {
    "app_font_size": 11,               # interface font size (pt)
    "translation_font_family": "Tajawal",   # Tajawal | Cairo
    "translation_font_weight": "bold",      # normal | medium | bold
    "translation_font_size": 22,       # sticker font size (pt)
    "opacity": 88,                     # sticker opacity %
    "auto_region": True,
    "region": list(DEFAULT_REGION),    # manual/detected region % [x,y,w,h]
}

_FONT_FAMILIES = ("Tajawal", "Cairo")
_FONT_WEIGHTS = ("normal", "medium", "bold")


def _clamp_int(value, lo, hi, default):
    try:
        return int(_clamp(int(round(float(value))), lo, hi))
    except (TypeError, ValueError):
        return default


def normalize_settings(raw) -> dict:
    """Merge raw (possibly corrupt/partial) settings over the defaults,
    clamping every value to a sane range. Never raises."""
    out = dict(DEFAULT_SETTINGS)
    out["region"] = list(DEFAULT_REGION)
    if not isinstance(raw, dict):
        return out
    out["app_font_size"] = _clamp_int(raw.get("app_font_size"), 9, 15, 11)
    out["translation_font_size"] = _clamp_int(
        raw.get("translation_font_size"), 14, 40, 22)
    out["opacity"] = _clamp_int(raw.get("opacity"), 40, 100, 88)
    family = raw.get("translation_font_family")
    if family in _FONT_FAMILIES:
        out["translation_font_family"] = family
    weight = raw.get("translation_font_weight")
    if weight in _FONT_WEIGHTS:
        out["translation_font_weight"] = weight
    if isinstance(raw.get("auto_region"), bool):
        out["auto_region"] = raw["auto_region"]
    region = raw.get("region")
    if isinstance(region, (list, tuple)) and len(region) == 4:
        x, y, w, h = region
        out["region"] = [
            _clamp_int(x, 0, 95, DEFAULT_REGION[0]),
            _clamp_int(y, 0, 95, DEFAULT_REGION[1]),
            _clamp_int(w, 5, 100, DEFAULT_REGION[2]),
            _clamp_int(h, 5, 100, DEFAULT_REGION[3]),
        ]
    return out


def load_settings(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return normalize_settings(json.load(f))
    except Exception:
        return normalize_settings(None)


def save_settings(path: str, settings: dict) -> dict:
    """Write normalized settings atomically; returns what was written."""
    data = normalize_settings(settings)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    return data


def translation_font_spec(settings: dict):
    """(family, size, weight) for the sticker/preview from settings.

    Bundled weights: Tajawal Regular/Medium/Bold, Cairo ExtraBold only,
    so Cairo always renders extra-bold whatever weight is chosen.
    """
    s = normalize_settings(settings)
    size = s["translation_font_size"]
    if s["translation_font_family"] == "Cairo":
        return ("Cairo ExtraBold", size, "bold")
    if s["translation_font_weight"] == "medium":
        return ("Tajawal Medium", size, "normal")
    return ("Tajawal", size, s["translation_font_weight"])


# ---------- permanent appearance test ----------
# A realistic two-line Arabic sample shown with exactly the current
# sticker style, so size/shape/appearance can be judged before real
# translation is placed over the game.
TEST_TEXT = ("اختبار ظهور الترجمة: هكذا سيبدو الحوار مترجمًا فوق اللعبة، "
             "بنفس الخط والحجم والشفافية. "
             "إذا كان هذا النص واضحًا ومقروءًا، فالإعدادات مناسبة.")
TEST_DURATION_MS = 5000        # manual test
START_TEST_DURATION_MS = 1500  # brief test shown when pressing Start


def test_timer_should_hide(test_token: int, current_token: int,
                           real_translation_shown: bool) -> bool:
    """The test timer may hide the sticker only if nothing replaced the
    test meanwhile (a real translation bumps the token and must stay)."""
    return test_token == current_token and not real_translation_shown


def overlay_position(box, sticker_w: int, sticker_h: int,
                     screen_w: int, screen_h: int):
    """Bottom-centre of the dialogue box, clamped fully on-screen."""
    x = box["left"] + max(0, (box["width"] - sticker_w) // 2)
    y = box["top"] + max(0, box["height"] - sticker_h)
    x = max(0, min(x, max(0, screen_w - sticker_w)))
    y = max(0, min(y, max(0, screen_h - sticker_h)))
    return int(x), int(y)


def fallback_decision(auto_result, fallback_text: str) -> dict:
    """Decide what to translate after an auto scan.

    If auto-detection found dialogue, translate it. If it found nothing,
    translate whatever the fallback bottom region contains instead of
    doing nothing. Only report 'none' when both are empty.
    """
    auto_text = (auto_result or {}).get("text", "") if auto_result else ""
    if auto_result and auto_result.get("source") == "auto" \
            and is_meaningful_text(auto_text):
        return {"action": "translate", "text": auto_text.strip(),
                "source": "auto"}
    if is_meaningful_text(fallback_text or ""):
        return {"action": "translate", "text": fallback_text.strip(),
                "source": "fallback"}
    return {"action": "none", "text": "", "source": "none"}
