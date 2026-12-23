import os, unittest
os.environ.setdefault("WHATSAPP_TOKEN","test")
os.environ.setdefault("WHATSAPP_PHONE_NUMBER_ID","123")
os.environ.setdefault("WHATSAPP_VERIFY_TOKEN","verify")
import core, whatsapp_bot as wb

class T(unittest.TestCase):
    def test_extract_url(self):
        self.assertEqual(core.platform_of("https://www.tiktok.com/@a/video/1"), "تيك توك")
        self.assertIsNone(core.extract_url("https://example.com/x"))
    def test_clean_username(self):
        self.assertEqual(core.clean_username("@j8i8r"), "j8i8r")
        self.assertEqual(core.clean_username("https://instagram.com/j8i8r/"), "j8i8r")
    def test_profile_text_whatsapp_format(self):
        text = core.profile_text({"platform":"tiktok","name":"A","username":"a","followers":1500,"following":2,"posts":3,"likes":4,"friends":1,"country":"","created":None,"recent":[]})
        self.assertIn("*", text); self.assertNotIn("<b>", text)
    def test_pending_roundtrip(self):
        job = wb.store_pending("9647000000000","https://www.tiktok.com/@a/video/1",{"title":"x"})
        self.assertEqual(wb._pending[job]["platform"], "تيك توك")
    def test_format_selector(self):
        self.assertIn("720", core.format_selector("720"))
if __name__ == "__main__":
    unittest.main()
