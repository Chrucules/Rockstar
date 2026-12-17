import unittest
from config import EMBED_COLOR, FOOTER_TEXT
from utils.embeds import branded_embed, section_helpers

class EmbedBrandingTests(unittest.TestCase):
    def test_feature_signatures(self):
        for section in ("Casino", "Economy", "Banking", "Marketplace", "Security", "Entertainment", "Giveaways"):
            with self.subTest(section=section):
                create, success, error, info = section_helpers(section)
                for embed in (branded_embed(section=section, title="Test"), create("Test", "Body"), success("OK"), error("Error"), info("Info")):
                    self.assertEqual(embed.color.value, EMBED_COLOR)
                    self.assertEqual(embed.footer.text, f"⭐ Rockstar {section}\n{FOOTER_TEXT}")

if __name__ == "__main__":
    unittest.main()

