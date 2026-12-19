import unittest

from cachebust_readme import pin_token_cards, stamp_image_versions


class CachebustReadmeTests(unittest.TestCase):
    def test_pin_replaces_only_our_token_card_links_and_survives_rerenders(self):
        repo = "maxmoneycash/maxmoneycash"
        raw = f"https://raw.githubusercontent.com/{repo}/"
        source = (
            '<img src="./assets/neofetch.svg?v=123"/>'
            f'<source media="(max-width: 768px)" srcset="{raw}main/assets/tokens-stack.svg?v=123"/>'
            '<img src="./assets/tokens-row.svg?v=123"/>'
            '<img src="./assets/wrapped.svg?v=123"/>'
            f'<a href="{raw}main/assets/wrapped.png?v=123">PNG</a>'
        )
        untouched = (
            '<img src="./assets/heatmap-2026.svg?v=123"/>'
            '<img src="https://commits.sh/api/badge?style=rank&v=123"/>'
            '<img src="https://raw.githubusercontent.com/other/repo/main/assets/wrapped.svg"/>'
        )
        first = pin_token_cards(source + untouched, repo, "a" * 40)
        self.assertEqual(first.count(raw + "a" * 40 + "/assets/"), 5)
        self.assertTrue(first.endswith(untouched))
        self.assertEqual(first, pin_token_cards(first, repo, "a" * 40))
        second = pin_token_cards(stamp_image_versions(first, "456")[0], repo, "b" * 40)
        self.assertNotIn("a" * 40, second)
        self.assertEqual(second.count(raw + "b" * 40 + "/assets/"), 5)
        self.assertNotIn("v=123", second)

    def test_pin_rejects_mutable_or_incomplete_refs(self):
        for ref in ("", "main", "bad/path", "1234567", "x" * 40):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                pin_token_cards("", "owner/repo", ref)

    def test_replaces_complete_local_and_live_versions(self):
        source = "\n".join(
            [
                '<img src="./assets/neofetch.svg?v=123-old-old"/>',
                '<source srcset="https://commits.sh/api/badge?handle=maxmoneycash&style=profile&theme=light&v=old"/>',
                '<img src="https://commits.sh/api/badge?handle=maxmoneycash&style=profile&theme=dark"/>',
            ]
        )

        stamped, count = stamp_image_versions(source, "456")

        self.assertEqual(count, 3)
        self.assertIn("assets/neofetch.svg?v=456", stamped)
        self.assertNotIn("123-old-old", stamped)
        self.assertIn("theme=light&v=456", stamped)
        self.assertIn("theme=dark&v=456", stamped)

    def test_preserves_html_escaped_query_separator(self):
        source = (
            "https://commits.sh/api/badge?handle=maxmoneycash&amp;style=wrapped"
            "&amp;theme=dark&amp;v=old"
        )

        stamped, count = stamp_image_versions(source, "789")

        self.assertEqual(count, 1)
        self.assertEqual(
            stamped,
            "https://commits.sh/api/badge?handle=maxmoneycash&amp;style=wrapped"
            "&amp;theme=dark&amp;v=789",
        )


if __name__ == "__main__":
    unittest.main()
