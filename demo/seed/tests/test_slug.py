import unittest

from textkit import slugify


class SlugTest(unittest.TestCase):
    def test_words(self):
        self.assertEqual(slugify("Hello, World!"), "hello-world")

    def test_edges(self):
        self.assertEqual(slugify("  --Already Sluggy--  "), "already-sluggy")


if __name__ == "__main__":
    unittest.main()
