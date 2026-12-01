"""Dinamik model kataloğu, silinmiş model tespiti, öneri ve seçim testleri (issue #392)."""
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import gozlem as GO  # noqa: E402
import modeller as MOD  # noqa: E402
import studio_board as B  # noqa: E402
import studio_ctl as CTL  # noqa: E402
import studio_engine as E  # noqa: E402
import studio_web as W  # noqa: E402

ORNEK_AGY_TAB = (
    "gemini-4-neon-high\tGemini 4 Neon (High)\n"
    "gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)\n"
    "gemini-4-neon-medium\tGemini 4 Neon (Medium)\n"
    "gemini-4-neon-low\tGemini 4 Neon (Low)\n"
    "gemini-4-carbon-medium\tGemini 4 Carbon (Medium)\n"
    "gemini-4-carbon-high\tGemini 4 Carbon (High)\n"
    "gemini-4-carbon-low\tGemini 4 Carbon (Low)\n"
    "gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\n"
    "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
    "gemini-pro-orchestrator-neon\tOrchestrator (Neon)\n"
    "claude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
    "claude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)\n"
)

ORNEK_AGY_TTY = (
    "\r⠋ Fetching available models...\r⠙ Fetching available models...\r"
    "gemini-4-neon-high             Gemini 4 Neon (High)\n"
    "\x1b[32mgemini-4-carbon-high\x1b[0m           Gemini 4 Carbon (High)\n"
)

ORNEK_HATA = (
    'error: invalid model selection (--model "gemini-3.8-flash-high" --effort ""): '
    "model gemini-3.8-flash-high is not recognized as a known model or custom model in settings\n"
    "Available models:\n"
    "  Gemini 4 Neon (High)\n"
    "  Gemini 4 Neon (XHigh)\n"
    "  Gemini 4 Carbon (High)\n"
    "  Gemini 4 Hydrogen (High)\n"
    "  Orchestrator (Neon)\n"
)

ORNEK_DEVIN = (
    "Available models (2 families)\n\n"
    "SWE-2 (swe-2)\n"
    "  aliases: swe\n"
    "  swe-2-high                 SWE-2 High  [262K context]\n"
    "  swe-2-high-lightning       SWE-2 High Ultrafast  [262K context]\n"
    "  swe-2-medium               SWE-2 Medium  [262K context]\n\n"
    "Claude Opus 5 (claude-opus-5)\n"
    "  aliases: opus\n"
    "  claude-opus-5-high         Claude Opus 5 High  [1M context]\n"
)


class ModelAyristirmaVeOneriTest(unittest.TestCase):
    def test_agy_tab_ve_tty_ayristirma(self):
        m_tab = MOD.agy_modelleri_ayristir(ORNEK_AGY_TAB)
        self.assertEqual(len(m_tab), 12)
        self.assertEqual(m_tab[0]["id"], "gemini-4-neon-high")
        self.assertEqual(m_tab[0]["ad"], "Gemini 4 Neon (High)")
        self.assertEqual(m_tab[0]["grup"], "gemini")
        self.assertEqual(m_tab[-1]["grup"], "claude")

        m_tty = MOD.agy_modelleri_ayristir(ORNEK_AGY_TTY)
        self.assertEqual([x["id"] for x in m_tty], ["gemini-4-neon-high", "gemini-4-carbon-high"])

    def test_devin_ayristirma(self):
        modeller, tum = MOD.devin_modelleri_ayristir(ORNEK_DEVIN)
        ids = [m["id"] for m in modeller]
        self.assertIn("swe-2", ids)
        self.assertIn("swe", ids)
        self.assertIn("swe-2-high", ids)
        self.assertIn("opus", ids)
        # lightning varyantı dropdown'ı şişirmez ama doğrulama kümesinde bulunur
        self.assertNotIn("swe-2-high-lightning", ids)
        self.assertIn("swe-2-high-lightning", tum)

    def test_hata_tespiti_ve_available_models_ayristirma(self):
        self.assertTrue(MOD.gecersiz_model_hatasi_mi(ORNEK_HATA))
        self.assertFalse(E.is_limit_error(ORNEK_HATA))
        modeller = MOD.hata_modellerini_ayristir(ORNEK_HATA)
        self.assertGreaterEqual(len(modeller), 4)
        self.assertEqual(modeller[0]["id"], "gemini-4-neon-high")
        self.assertEqual(modeller[0]["ad"], "Gemini 4 Neon (High)")

    def test_silinen_model_oneri_siralamasi(self):
        modeller = MOD.agy_modelleri_ayristir(ORNEK_AGY_TAB)
        # gemini-3.8-flash-high → Gemini + High öncelikli, orchestrator/claude değil
        on_high = MOD.model_oner("agy", "gemini-3.8-flash-high", modeller, limit=3)
        self.assertEqual(on_high[0]["id"], "gemini-4-neon-high")
        for m in on_high:
            self.assertEqual(m["grup"], "gemini")
            self.assertNotIn("orchestrator", m["id"])
            self.assertIn("high", m["id"])

        # gemini-3.8-flash-low → -low tercih edilir
        on_low = MOD.model_oner("agy", "gemini-3.8-flash-low", modeller, limit=3)
        self.assertTrue(on_low[0]["id"].endswith("-low"))

        # claude-opus-4-high → agy altındaki Claude Opus tercih edilir
        on_cl = MOD.model_oner("agy", "claude-opus-4-high", modeller, limit=2)
        self.assertEqual(on_cl[0]["id"], "claude-opus-5-5-high")

        # only_gemini=True → claude filtrelenir
        on_gem = MOD.model_oner("agy", "claude-opus-4-high", modeller, only_gemini=True, limit=2)
        self.assertEqual(on_gem[0]["grup"], "gemini")


class DinamikModelMotorVeBoardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        (self.tmp / "workspace" / ".control").mkdir(parents=True)
        (self.tmp / "workspace" / ".trace").mkdir(parents=True)
        self.eski_b = (B.ROOT, B.DB_PATH, B.CONTROL_DIR, B.MOTOR_ONERI_DOSYA)
        self.eski_e = (E.ROOT, E.TRACE_DIR, E.AGY_MODEL, E.MODEL_OTOMATIK_GECIS, E.MODEL_SECIM_BEKLE, E.find_exe)
        B.ROOT = self.tmp
        B.DB_PATH = self.tmp / "workspace" / "studio.db"
        B.CONTROL_DIR = self.tmp / "workspace" / ".control"
        B.MOTOR_ONERI_DOSYA = B.CONTROL_DIR / "motor_oneri.json"
        B.db_conn().close()
        E.ROOT = self.tmp
        E.TRACE_DIR = self.tmp / "workspace" / ".trace"
        E.AGY_MODEL = ""
        E.MODEL_OTOMATIK_GECIS = False
        E.MODEL_SECIM_BEKLE = 0
        MOD.onbellek_temizle()

        # Gerçekçi sahte agy CLI: `models` → Gemini 4 listesi; geçersiz model → hata; geçerli → JSON
        self.sahte_agy = self.tmp / "sahte_agy"
        self.sahte_agy.write_text(
            "#!/bin/bash\n"
            'if [ "$1" = "models" ]; then\n'
            '  printf "gemini-4-neon-high\\tGemini 4 Neon (High)\\n"\n'
            '  printf "gemini-4-carbon-high\\tGemini 4 Carbon (High)\\n"\n'
            '  printf "gemini-4-neon-low\\tGemini 4 Neon (Low)\\n"\n'
            "  exit 0\n"
            "fi\n"
            'MODEL=""\n'
            'for ((i=1; i<=$#; i++)); do\n'
            '  if [ "${!i}" = "--model" ]; then j=$((i+1)); MODEL="${!j}"; fi\n'
            "done\n"
            'if [ "$MODEL" = "gemini-3.8-flash-high" ]; then\n'
            '  echo "error: invalid model selection (--model \\"$MODEL\\"): model $MODEL is not recognized as a known model" >&2\n'
            '  echo "Available models:" >&2\n'
            '  echo "  Gemini 4 Neon (High)" >&2\n'
            '  echo "  Gemini 4 Carbon (High)" >&2\n'
            "  exit 1\n"
            "fi\n"
            'printf \'{"status":"SUCCESS","response":"MODEL=%s","usage":{"input_tokens":10,"output_tokens":5}}\\n\' "$MODEL"\n',
            encoding="utf-8",
        )
        self.sahte_agy.chmod(self.sahte_agy.stat().st_mode | stat.S_IXUSR)
        eski_find = self.eski_e[5]
        E.find_exe = lambda n: str(self.sahte_agy) if n == "agy" else eski_find(n)

    def tearDown(self):
        B.ROOT, B.DB_PATH, B.CONTROL_DIR, B.MOTOR_ONERI_DOSYA = self.eski_b
        E.ROOT, E.TRACE_DIR, E.AGY_MODEL, E.MODEL_OTOMATIK_GECIS, E.MODEL_SECIM_BEKLE, E.find_exe = self.eski_e
        MOD.onbellek_temizle()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dinamik_varsayilan_ve_gorunen_ad_esleme(self):
        d = MOD.model_dogrula("agy", "", kok=self.tmp, exe=str(self.sahte_agy))
        self.assertTrue(d["gecerli"])
        self.assertTrue(d["dinamik"])
        self.assertEqual(d["cozumlenen"], "gemini-4-neon-high")

        # Görünen adla doğrulama → kanonik kimliğe normalleşir
        d2 = MOD.model_dogrula("agy", "Gemini 4 Carbon (High)", kok=self.tmp, exe=str(self.sahte_agy))
        self.assertTrue(d2["gecerli"])
        self.assertEqual(d2["cozumlenen"], "gemini-4-carbon-high")

    def test_db_varsayilan_model_org_chart_ustune_geler(self):
        rol = {"id": "cto", "model": "gemini-3.8-flash-high", "tools": []}
        b, m, _, _ = E.resolve_engine(rol, {})
        self.assertEqual((b, m), ("agy", "gemini-3.8-flash-high"))

        ok, _ = B.varsayilan_model_ayarla("agy", "gemini-4-carbon-high")
        self.assertTrue(ok)
        self.assertEqual(B.varsayilan_model_al("agy"), "gemini-4-carbon-high")

        b2, m2, _, _ = E.resolve_engine(rol, {})
        self.assertEqual((b2, m2), ("agy", "gemini-4-carbon-high"))

        # auto → dinamik seçime döner
        ok, _ = B.varsayilan_model_ayarla("agy", "auto")
        self.assertTrue(ok)
        self.assertEqual(B.varsayilan_model_al("agy"), "")

    def test_call_agy_silinen_modelde_invalid_model_error_firlatir(self):
        with self.assertRaises(E.InvalidModelError) as ctx:
            E._call_agy("sistem", "merhaba", "high", "gemini-3.8-flash-high", [])
        self.assertEqual(ctx.exception.backend, "agy")
        self.assertEqual(ctx.exception.model, "gemini-3.8-flash-high")
        self.assertEqual(ctx.exception.oneriler[0]["id"], "gemini-4-neon-high")

    def test_query_claude_otomatik_gecis_ile_onerilen_modele_gecer(self):
        E.MODEL_OTOMATIK_GECIS = True
        meta = {"seq": 1, "role": "cto", "title": "CTO", "target": "x.md", "backend": "agy", "model": "gemini-3.8-flash-high"}
        yanit = E.query_claude("sistem", "soru", "agy", "gemini-3.8-flash-high", "high", meta, [])
        self.assertEqual(yanit, "MODEL=gemini-4-neon-high")
        self.assertIsNone(B.motor_oneri_oku())

    def test_query_claude_model_bekle_kullanici_secince_devam_eder(self):
        E.MODEL_SECIM_BEKLE = 15
        meta = {"seq": 2, "role": "cto", "title": "CTO", "target": "x.md",
                "backend": "agy", "model": "gemini-3.8-flash-high", "task": "S1-T1"}

        def kullanici_sec():
            # motor_oneri ve model_secimi_bekliyor yazılana kadar bekle
            for _ in range(30):
                if B.value_of("model_secimi_bekliyor"):
                    break
                time.sleep(0.1)
            oneri = B.motor_oneri_oku()
            self.assertIsNotNone(oneri)
            self.assertEqual(oneri["tur"], "gecersiz_model")
            self.assertEqual(oneri["onerilen"], "gemini-4-neon-high")
            # Kullanıcı panel/CLI'dan yeni model seçiyor
            B.varsayilan_model_ayarla("agy", "gemini-4-carbon-high")

        t = threading.Thread(target=kullanici_sec, daemon=True)
        t.start()
        yanit = E.query_claude("sistem", "soru", "agy", "gemini-3.8-flash-high", "high", meta, [], model_bekle=True)
        t.join(timeout=5)
        self.assertEqual(yanit, "MODEL=gemini-4-carbon-high")
        self.assertFalse(B.value_of("model_secimi_bekliyor"))
        self.assertIsNone(B.motor_oneri_oku())

    def test_gozlem_ve_ctl_gecersiz_model_uyarisi(self):
        B.motor_oneri_yaz("agy", "gemini-3.8-flash-high", "S1-T1", "silindi", ["claude"],
                          tur="gecersiz_model", oneriler=[{"id": "gemini-4-neon-high", "ad": "Gemini 4 Neon (High)"}])
        banner = "\n".join(CTL.motor_banner())
        self.assertIn("gemini-3.8-flash-high", banner)
        self.assertIn("gemini-4-neon-high", banner)
        self.assertIn("--model gemini-4-neon-high agy", banner)

        B.request("model_secimi_bekliyor",
                  json.dumps({"backend": "agy", "model": "gemini-3.8-flash-high", "onerilen": "gemini-4-neon-high"}),
                  kaynak="engine")
        ctrl = B.control_state()
        self.assertTrue(ctrl.get("model_secimi_bekliyor"))
        neden = GO.bekleme_nedeni(None, ctrl, True, None, {}, False)
        B.clear("model_secimi_bekliyor")
        self.assertEqual(neden["kod"], "model_secimi")
        self.assertIn("gemini-4-neon-high", neden["mesaj"])


class WebModellerApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        (self.tmp / "workspace" / ".control").mkdir(parents=True)
        (self.tmp / "workspace" / ".trace").mkdir(parents=True)
        (self.tmp / "workspace" / "docs").mkdir(parents=True)
        # Eski projeyi simüle eden silinmiş modelli org_chart
        (self.tmp / "workspace" / "docs" / "org_chart.json").write_text(
            json.dumps({"hierarchy": [{"id": "cto", "model": "gemini-3.8-flash-high"}]}), encoding="utf-8"
        )
        self.eski_b = (B.ROOT, B.DB_PATH, B.CONTROL_DIR, B.MOTOR_ONERI_DOSYA)
        self.eski_w = (W.ROOT, W.TRACE)
        B.ROOT = self.tmp
        B.DB_PATH = self.tmp / "workspace" / "studio.db"
        B.CONTROL_DIR = self.tmp / "workspace" / ".control"
        B.MOTOR_ONERI_DOSYA = B.CONTROL_DIR / "motor_oneri.json"
        B.db_conn().close()
        W.ROOT = self.tmp
        W.TRACE = self.tmp / "workspace" / ".trace"
        MOD.onbellek_temizle()

        self.sahte_agy = self.tmp / "sahte_agy"
        self.sahte_agy.write_text(
            "#!/bin/bash\n"
            'printf "gemini-4-neon-high\\tGemini 4 Neon (High)\\n"\n'
            'printf "gemini-4-carbon-high\\tGemini 4 Carbon (High)\\n"\n',
            encoding="utf-8",
        )
        self.sahte_agy.chmod(self.sahte_agy.stat().st_mode | stat.S_IXUSR)
        self.env_patch = mock.patch.dict(os.environ, {"STUDIO_AGY_BIN": str(self.sahte_agy), "STUDIO_BACKEND": "agy"})
        self.env_patch.start()

        self.srv = W.StudioServer(("127.0.0.1", 0), W.Handler)
        self.port = self.srv.server_address[1]
        self.th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.th.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.env_patch.stop()
        B.ROOT, B.DB_PATH, B.CONTROL_DIR, B.MOTOR_ONERI_DOSYA = self.eski_b
        W.ROOT, W.TRACE = self.eski_w
        MOD.onbellek_temizle()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _get(self, path: str) -> dict:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))

    def _post(self, path: str, body: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_api_modeller_ve_ozet_silinen_modeli_bildirir_ve_secimle_duzelir(self):
        # 1. GET /api/modeller silinmiş modeli tespit edip öneri döner
        kat = self._get("/api/modeller?yenile=1")
        self.assertTrue(kat["ok"])
        agy = kat["backendler"]["agy"]
        self.assertFalse(agy["gecerli"])
        self.assertEqual(agy["ayarli_model"], "gemini-3.8-flash-high")
        self.assertEqual(agy["oneriler"][0]["id"], "gemini-4-neon-high")
        self.assertEqual(len(agy["modeller"]), 2)

        # 2. GET /api/ozet de model_durumu döndürür
        ozet = self._get("/api/ozet")
        self.assertFalse(ozet["model_durumu"]["gecerli"])
        self.assertEqual(ozet["model_durumu"]["oneriler"][0]["id"], "gemini-4-neon-high")

        # 3. Geçersiz model seçimi reddedilir (400 + öneri)
        kod, resp = self._post("/api/modeller/sec", {"backend": "agy", "model": "olmayan-model-99"})
        self.assertEqual(kod, 400)
        self.assertFalse(resp["ok"])
        self.assertTrue(resp["oneriler"])

        # 4. Geçerli model seçimi kabul edilir, DB'ye yazılır ve /api/ozet düzelir
        B.motor_oneri_yaz("agy", "gemini-3.8-flash-high", "S1-T1", "yok", [], tur="gecersiz_model")
        B.request("model_secimi_bekliyor", "{}", kaynak="engine")
        kod2, resp2 = self._post("/api/modeller/sec", {"backend": "agy", "model": "gemini-4-carbon-high"})
        self.assertEqual(kod2, 200)
        self.assertTrue(resp2["ok"])
        self.assertEqual(B.varsayilan_model_al("agy"), "gemini-4-carbon-high")
        self.assertIsNone(B.motor_oneri_oku())
        self.assertFalse(B.value_of("model_secimi_bekliyor"))

        ozet2 = self._get("/api/ozet")
        self.assertTrue(ozet2["model_durumu"]["gecerli"])
        self.assertEqual(ozet2["model_durumu"]["cozumlenen"], "gemini-4-carbon-high")


    def test_modeller_tracked_files_listesinde(self):
        v = json.loads((ROOT / "studio.version").read_text(encoding="utf-8"))
        self.assertIn("scripts/modeller.py", v.get("tracked_files", []))


if __name__ == "__main__":
    unittest.main()
