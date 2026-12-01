"""Teknik SEO bütünlük kapısı (scripts/kalite_kapilari.py) ve motor kuralı testleri (#394)."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import sys
import threading
import unittest
from pathlib import Path
import tempfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import kalite_kapilari as KK


class TestSeoKapisi(unittest.TestCase):
    def setUp(self):
        self._orig_root = KK.ROOT
        self._orig_ws = KK.WORKSPACE
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        KK.ROOT = self.tmp_root
        KK.WORKSPACE = self.tmp_root / "workspace"
        KK.WORKSPACE.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        KK.ROOT = self._orig_root
        KK.WORKSPACE = self._orig_ws
        self._tmp.cleanup()

    def _write(self, rel: str, content: str) -> str:
        p = self.tmp_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return rel

    def test_htaccess_root_200_html_tuzagi_yakalanir(self):
        rel = self._write(
            "workspace/cpanel/.htaccess",
            """
DirectorySlash Off
RewriteEngine On
RewriteCond %{REQUEST_FILENAME} -f
RewriteRule ^ - [L]
RewriteCond %{DOCUMENT_ROOT}/200.html -f
RewriteRule ^(.*)$ /200.html [L]
""",
        )
        errs = KK.seo_butunluk_hatalari([rel])
        self.assertEqual(len(errs), 1)
        self.assertIn("/200.html", errs[0])

    def test_htaccess_root_index_html_once_gelirse_gecer(self):
        rel = self._write(
            "workspace/cpanel/.htaccess",
            """
DirectorySlash Off
RewriteEngine On
RewriteCond %{DOCUMENT_ROOT}/index.html -f
RewriteRule ^$ /index.html [L]
RewriteRule ^([a-z0-9-]+)/sarj-istasyonlari/?$ http://127.0.0.1:4000/api/v1/seo-html/city/$1 [P,L]
RewriteRule ^([a-z0-9-]+)/([a-z0-9-]+)/?$ http://127.0.0.1:4000/api/v1/seo-html/station/$1/$2 [P,L]
RewriteCond %{DOCUMENT_ROOT}/200.html -f
RewriteRule ^(.*)$ /200.html [L]
""",
        )
        errs = KK.seo_butunluk_hatalari([rel])
        self.assertEqual(errs, [])

    def test_htaccess_city_catchall_cakismasi_yakalanir(self):
        rel = self._write(
            "workspace/cpanel/.htaccess",
            """
RewriteEngine On
RewriteRule ^$ /index.html [L]
RewriteRule ^([a-z0-9-]+)/([a-z0-9-]+)/sarj-istasyonlari/?$ http://127.0.0.1:4000/api/v1/seo-html/district/$1/$2 [P,L]
RewriteRule ^([a-z0-9-]+)/([a-z0-9-]+)/?$ http://127.0.0.1:4000/api/v1/seo-html/station/$1/$2 [P,L]
""",
        )
        errs = KK.seo_butunluk_hatalari([rel])
        self.assertEqual(len(errs), 1)
        self.assertIn("seo-html/city", errs[0])

    def test_robots_txt_disallow_api_yakalanir(self):
        rel = self._write(
            "workspace/src/frontend/public/robots.txt",
            "User-agent: *\nAllow: /\nDisallow: /api/\n",
        )
        errs = KK.seo_butunluk_hatalari([rel])
        self.assertEqual(len(errs), 1)
        self.assertIn("Disallow: /api/", errs[0])

    def test_robots_txt_temiz_ise_gecer(self):
        rel = self._write(
            "workspace/src/frontend/public/robots.txt",
            "User-agent: *\nAllow: /\n# API indeksleme engeli X-Robots-Tag ile yapılır\nDisallow: /documentation\n",
        )
        errs = KK.seo_butunluk_hatalari([rel])
        self.assertEqual(errs, [])

    def test_nuxt_config_eksik_html_lang_yakalanir(self):
        rel = self._write(
            "workspace/src/frontend/nuxt.config.ts",
            "export default defineNuxtConfig({ app: { head: { title: 'Test' } } });\n",
        )
        errs = KK.seo_butunluk_hatalari([rel])
        self.assertEqual(len(errs), 1)
        self.assertIn("htmlAttrs.lang", errs[0])

    def test_nuxt_config_html_lang_varsa_gecer(self):
        rel = self._write(
            "workspace/src/frontend/nuxt.config.ts",
            "export default defineNuxtConfig({ app: { head: { htmlAttrs: { lang: 'tr' }, title: 'Test' } } });\n",
        )
        errs = KK.seo_butunluk_hatalari([rel])
        self.assertEqual(errs, [])

    def test_http_check_not_contains_ve_header_contains(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("X-Robots-Tag", "noindex, nofollow")
                self.end_headers()
                self.wfile.write(b'<html lang="tr"><body><h1>Merhaba</h1></body></html>')

            def log_message(self, format, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{port}/"
            self.assertIsNone(
                KK._http_check(
                    {
                        "url": url,
                        "status": 200,
                        "contains": ['lang="tr"', "<h1>"],
                        "not_contains": 'data-ssr="false"',
                        "header_contains": {"x-robots-tag": "noindex"},
                        "min_length": 20,
                    }
                )
            )
            err = KK._http_check({"url": url, "status": 200, "not_contains": "Merhaba"})
            self.assertIsNotNone(err)
            self.assertIn("yasak", err)
            err2 = KK._http_check(
                {"url": url, "status": 200, "header_contains": {"x-robots-tag": "archive"}}
            )
            self.assertIsNotNone(err2)
            self.assertIn("x-robots-tag", err2)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_studio_engine_seo_kurali_mevcut(self):
        engine_src = (ROOT / "studio_engine.py").read_text(encoding="utf-8")
        self.assertIn("SEO_INTEGRITY_RULE", engine_src)
        self.assertIn('"seo başarısız"', engine_src)


if __name__ == "__main__":
    unittest.main()
