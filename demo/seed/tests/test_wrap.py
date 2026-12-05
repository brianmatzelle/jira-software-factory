import unittest

from textkit import wrap


class WrapTest(unittest.TestCase):
    def test_wraps(self):
        self.assertEqual(wrap("aaa bbb ccc", 7), "aaa bbb\nccc")

    def test_long_word(self):
        self.assertEqual(wrap("a bbbbbbbbbb c", 4), "a\nbbbbbbbbbb\nc")


if __name__ == "__main__":
    unittest.main()
