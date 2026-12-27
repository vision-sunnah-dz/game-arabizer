import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core import (TranslationCache, frame_changed, frame_signature,
                  normalize_text, text_is_new)


class TestNormalize(unittest.TestCase):
    def test_collapses_whitespace_and_case(self):
        self.assertEqual(normalize_text("  Hello\n  WORLD "), "hello world")

    def test_empty(self):
        self.assertEqual(normalize_text(""), "")
        self.assertEqual(normalize_text(None), "")


class TestFrameChanged(unittest.TestCase):
    def test_first_frame_counts_as_changed(self):
        self.assertTrue(frame_changed(None, [10, 20, 30]))

    def test_identical_frame_unchanged(self):
        self.assertFalse(frame_changed([100] * 100, [100] * 100))

    def test_small_noise_unchanged(self):
        self.assertFalse(frame_changed([100] * 100, [102] * 100, threshold=5.0))

    def test_big_change_detected(self):
        self.assertTrue(frame_changed([0] * 100, [255] * 100))

    def test_signature_stable(self):
        self.assertEqual(frame_signature([1, 2, 3]), frame_signature([1, 2, 3]))
        self.assertNotEqual(frame_signature([1, 2, 3]), frame_signature([1, 2, 4]))


class TestTextIsNew(unittest.TestCase):
    def test_same_text_not_new(self):
        self.assertFalse(text_is_new("Hello there", "hello   there"))

    def test_empty_not_new(self):
        self.assertFalse(text_is_new("Hello", "  "))

    def test_different_text_new(self):
        self.assertTrue(text_is_new("Hello there", "Where are you going?"))

    def test_ocr_jitter_not_new(self):
        self.assertFalse(text_is_new("Hello there friend", "Hello there friend."))


class TestCache(unittest.TestCase):
    def test_put_get_and_persist(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "cache.json")
            cache = TranslationCache(path)
            self.assertIsNone(cache.get("Hello"))
            cache.put("Hello", "مرحبًا")
            self.assertEqual(cache.get("  hello "), "مرحبًا")
            # Reload from disk
            cache2 = TranslationCache(path)
            self.assertEqual(cache2.get("HELLO"), "مرحبًا")
            self.assertEqual(len(cache2), 1)

    def test_corrupt_cache_file_tolerated(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "cache.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write("not json{{{")
            cache = TranslationCache(path)
            self.assertEqual(len(cache), 0)


if __name__ == "__main__":
    unittest.main()
