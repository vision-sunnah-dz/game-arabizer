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
