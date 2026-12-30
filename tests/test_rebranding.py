import json
import unittest
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path

from scripts import store_publish


ROOT = Path(__file__).resolve().parents[1]


class LinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links.append(dict(attrs).get("href"))


class RebrandingTests(unittest.TestCase):
    def test_website_download_links_target_each_architecture(self):
        page = (ROOT / "docs/index.html").read_text(encoding="utf-8")
        parser = LinkParser()
        parser.feed(page)
        base = "https://github.com/nachlib/FlipOt/releases/latest/download/"
        self.assertEqual(parser.links.count(base + "flipot-x64.exe"), 2)
        self.assertEqual(parser.links.count(base + "flipot-x86.exe"), 1)
        self.assertEqual(parser.links.count("https://apps.microsoft.com/detail/9NBLGHHP9JLQ"), 2)
        self.assertNotIn("גרסה 1.0.0", page)
        self.assertNotIn("גרסה 1.2.1", page)

    def test_store_compatibility_identifiers_match_listing_and_publisher(self):
        ns = {
            "appx": "http://schemas.microsoft.com/appx/manifest/foundation/windows10",
            "desktop": "http://schemas.microsoft.com/appx/manifest/desktop/windows10",
        }
        manifest = ET.parse(ROOT / "msix/AppxManifest.xml").getroot()
        listing = json.loads((ROOT / "store/listing.json").read_text(encoding="utf-8"))
        identity = manifest.find("appx:Identity", ns).get("Name")
        self.assertEqual(identity, "13821NACH.LIB.LangOver")
        self.assertEqual(identity, store_publish.IDENTITY)
        self.assertEqual(identity, listing["packageIdentityName"])
        self.assertEqual(listing["storeId"], "9NBLGHHP9JLQ")
        self.assertEqual(manifest.find(".//appx:Application", ns).get("Id"), "LangOver")
        self.assertEqual(manifest.find(".//desktop:StartupTask", ns).get("TaskId"), "LangOverStartup")


if __name__ == "__main__":
    unittest.main()
