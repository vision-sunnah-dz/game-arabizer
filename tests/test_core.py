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


from core import (DEFAULT_REGION, block_text_quality, candidate_bands,
                  choose_dialogue_region, region_iou, score_block,
                  smooth_region)

W, H = 1920, 1080


def blk(x, y, w, h, text, conf=0.95):
    return {"x": x, "y": y, "w": w, "h": h, "text": text, "confidence": conf}


class TestAutoRegion(unittest.TestCase):
    def test_bottom_subtitle_beats_top_hud(self):
        blocks = [
            blk(40, 30, 300, 30, "Health and stamina bars here"),
            blk(460, 920, 1000, 42, "We need to leave this place before night falls"),
        ]
        r = choose_dialogue_region(blocks, W, H)
        self.assertEqual(r["source"], "auto")
        self.assertGreaterEqual(r["region"][1], 78)
        self.assertIn("leave this place", r["text"])

    def test_dialogue_box_two_lines(self):
        blocks = [
            blk(500, 800, 900, 40, "I have been waiting for you, traveler."),
            blk(560, 848, 780, 40, "The gate to the north is finally open."),
            blk(30, 980, 180, 28, "12 / 30"),
        ]
        r = choose_dialogue_region(blocks, W, H)
        self.assertEqual(r["source"], "auto")
        x, y, w, h = r["region"]
        self.assertTrue(65 <= y <= 78)
        self.assertGreaterEqual(h, 8)
        self.assertIn("waiting for you", r["text"])

    def test_no_text_falls_back(self):
        r = choose_dialogue_region([], W, H)
        self.assertEqual(r["source"], "fallback")
        self.assertEqual(r["region"], DEFAULT_REGION)

    def test_noise_and_numbers_fall_back(self):
        blocks = [blk(900, 950, 200, 30, "123 456", 0.9),
                  blk(200, 900, 120, 24, "xkz qwr", 0.4)]
        r = choose_dialogue_region(blocks, W, H)
        self.assertEqual(r["source"], "fallback")

    def test_low_confidence_ignored(self):
        blocks = [blk(460, 920, 1000, 42,
                      "We need to leave this place before night falls", 0.2)]
        self.assertEqual(choose_dialogue_region(blocks, W, H)["source"],
                         "fallback")

    def test_stability_previous_region_wins_close_call(self):
        prev = (20, 80, 60, 12)
        blocks = [
            blk(420, 900, 1080, 40, "Follow me and stay close to the wall now"),
            blk(420, 700, 1080, 40, "A slightly longer line of dialogue up here ok"),
        ]
        r = choose_dialogue_region(blocks, W, H, previous=prev)
        self.assertGreater(r["region"][1], 74)

    def test_bottom_bias_scoring(self):
        top = score_block(blk(460, 80, 1000, 42, "The same sentence of dialogue here"), W, H)
        bottom = score_block(blk(460, 920, 1000, 42, "The same sentence of dialogue here"), W, H)
        self.assertGreater(bottom, top * 2)

    def test_text_quality(self):
        self.assertGreater(block_text_quality("Where are you going now?"), 0.6)
        self.assertEqual(block_text_quality("12345"), 0.0)
        self.assertLess(block_text_quality("xkzqwr"), 0.3)

    def test_bands_cover_bottom(self):
        bands = candidate_bands()
        self.assertEqual(bands[-1][1], 100)
        self.assertTrue(all(b[0] >= 52 for b in bands))

    def test_iou_and_smooth(self):
        self.assertAlmostEqual(region_iou((0, 0, 50, 50), (0, 0, 50, 50)), 1.0)
        self.assertEqual(region_iou((0, 0, 10, 10), (50, 50, 10, 10)), 0.0)
        self.assertEqual(smooth_region((10, 80, 80, 16), (20, 84, 70, 12)),
                         (15, 82, 75, 14))


class TestFallbackDecision(unittest.TestCase):
    def test_auto_text_wins(self):
        from core import fallback_decision
        r = fallback_decision(
            {"source": "auto", "text": "We must go now"},
            "Some other line here")
        self.assertEqual(r["action"], "translate")
        self.assertEqual(r["source"], "auto")

    def test_fallback_text_used_when_auto_empty(self):
        from core import fallback_decision
        r = fallback_decision(
            {"source": "fallback", "text": ""},
            "Follow me to the village")
        self.assertEqual(r["action"], "translate")
        self.assertEqual(r["source"], "fallback")
        self.assertEqual(r["text"], "Follow me to the village")

    def test_none_when_both_empty_or_noise(self):
        from core import fallback_decision
        self.assertEqual(fallback_decision(
            {"source": "fallback", "text": ""}, "")["action"], "none")
        self.assertEqual(fallback_decision(
            {"source": "fallback", "text": ""}, "123 456")["action"], "none")
        self.assertEqual(fallback_decision(None, "xkz qwr")["action"], "none")

    def test_meaningful_text_filter(self):
        from core import is_meaningful_text
        self.assertTrue(is_meaningful_text("Where are you going?"))
        self.assertTrue(is_meaningful_text("Hello there"))
        self.assertFalse(is_meaningful_text(""))
        self.assertFalse(is_meaningful_text("12345"))
        self.assertFalse(is_meaningful_text("|| :: .."))

    def test_clean_blocks_drops_noise_and_low_confidence(self):
        from core import blocks_to_text, clean_ocr_blocks
        blocks = [
            {"x": 0, "y": 50, "w": 300, "h": 30,
             "text": "second line here", "confidence": 0.9},
            {"x": 0, "y": 10, "w": 300, "h": 30,
             "text": "First line of dialogue", "confidence": 0.9},
            {"x": 0, "y": 90, "w": 100, "h": 20,
             "text": "123 456", "confidence": 0.95},
            {"x": 0, "y": 120, "w": 300, "h": 30,
             "text": "low confidence words here", "confidence": 0.1},
        ]
        self.assertEqual(len(clean_ocr_blocks(blocks)), 2)
        self.assertEqual(blocks_to_text(blocks),
                         "First line of dialogue second line here")
