#!/usr/bin/env python3
"""
tests/test_canli_dagitim.py
İzole Dal (bug/feature) Yaşam Döngüsü, Canlıya Dağıtım ve GitHub Issue Yönetimi Birim Testleri.
"""

import unittest
from unittest.mock import patch, MagicMock
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import canli_dagitim as CD


class TestCanliDagitim(unittest.TestCase):

    @patch("subprocess.run")
    def test_ana_dal_bul_master_varsa(self, mock_run):
        def side_effect(cmd, **kwargs):
            m = MagicMock()
            if "refs/heads/master" in cmd:
                m.returncode = 0
            elif "refs/heads/main" in cmd:
                m.returncode = 1
            else:
                m.returncode = 0
            return m
        mock_run.side_effect = side_effect
        self.assertEqual(CD.ana_dal_bul(ROOT), "master")

    @patch("subprocess.run")
    def test_ana_dal_bul_main_varsayilan(self, mock_run):
        def side_effect(cmd, **kwargs):
            m = MagicMock()
            if "refs/heads/master" in cmd or "refs/remotes/origin/master" in cmd:
                m.returncode = 1
            else:
                m.returncode = 0
            return m
        mock_run.side_effect = side_effect
        self.assertEqual(CD.ana_dal_bul(ROOT), "main")

    def test_gorev_dali_adi_tipleri(self):
        # 1. Hata ve issue numaralı
        self.assertEqual(CD.gorev_dali_adi({"tur": "HATA", "github_issue_number": 261}), "bug/261")
        # 2. Geliştirme ve issue numaralı
        self.assertEqual(CD.gorev_dali_adi({"tur": "GELISTIRME", "github_issue_number": 262}), "feature/262")
        # 3. Metinden #issue yakalama
        self.assertEqual(CD.gorev_dali_adi({"title": "fix: bellek sizintisi (#263)", "tur": "HATA"}), "bug/263")
        # 4. Talep numarası
        self.assertEqual(CD.gorev_dali_adi({"id": "TALEP-018", "tur": "HATA"}), "bug/18")
        # 5. Sprint görevi
        self.assertEqual(CD.gorev_dali_adi({"id": "S16-T2", "title": "BBox Harita API"}), "feature/s16-t2")
        # 6. Talep ilişkili görev (talep_id ile)
        with patch("musteri_talepleri.getir", return_value={"id": "TALEP-035", "tur": "HATA", "github_issue_number": 276}):
            self.assertEqual(CD.gorev_dali_adi({"id": "S52-T1", "talep_id": "TALEP-035"}), "bug/276")
            self.assertEqual(CD.gorev_dali_adi({"id": "S52-T2", "title": "[TALEP-035] UAT Kabul"}), "bug/276")

    @patch("shutil.which", return_value="/usr/local/bin/gh")
    @patch("canli_dagitim.ana_dal_bul", return_value="master")
    @patch("subprocess.run")
    def test_talep_pr_olustur_mevcut_pr(self, mock_run, mock_ana, mock_which):
        def side_effect(cmd, **kwargs):
            m = MagicMock()
            if "show-ref" in cmd:
                m.returncode = 0
            elif "pr" in cmd and "list" in cmd:
                m.returncode = 0
                m.stdout = '[{"number": 278, "url": "https://github.com/cihan53/repo/pull/278", "state": "OPEN"}]'
            else:
                m.returncode = 0
                m.stdout = ""
            return m
        mock_run.side_effect = side_effect

        res = CD.talep_pr_olustur({"id": "TALEP-035", "tur": "HATA", "github_issue_number": 276}, ROOT)
        self.assertTrue(res["ok"])
        self.assertEqual(res["pr_number"], 278)
        self.assertIn("pull/278", res["pr_url"])

    @patch("canli_dagitim.ana_dal_bul", return_value="master")
    @patch("subprocess.run")
    def test_gorev_dali_hazirla(self, mock_run, mock_ana):
        m = MagicMock()
        m.returncode = 0
        mock_run.return_value = m

        res = CD.gorev_dali_hazirla({"tur": "HATA", "github_issue_number": 261}, ROOT)
        self.assertTrue(res["ok"])
        self.assertEqual(res["dal"], "bug/261")
        self.assertEqual(res["ana_dal"], "master")

    @patch("canli_dagitim.ana_dal_bul", return_value="master")
    @patch("subprocess.run")
    def test_gorev_dali_birlestir_basarili(self, mock_run, mock_ana):
        m = MagicMock()
        m.returncode = 0
        mock_run.return_value = m

        with patch("github_issue_bridge.github_issue_kapat", return_value=True):
            res = CD.gorev_dali_birlestir("bug/261", issue_number=261, cwd=ROOT)
            self.assertTrue(res["ok"])
            self.assertIn("başarıyla 'master' dalına birleştirildi", res["mesaj"])

    @patch("canli_dagitim.issuelari_kapat")
    @patch("canli_dagitim.mevcut_dal_bul", return_value="studio/calisma")
    @patch("canli_dagitim.ana_dal_bul", return_value="master")
    @patch("subprocess.run")
    def test_canliya_dagit_hepsi_basarili(self, mock_run, mock_ana, mock_mevcut, mock_issues):
        mock_issues.return_value = {"ok": True, "kapatilanlar": [101]}
        m = MagicMock()
        m.returncode = 0
        m.stdout = ""
        mock_run.return_value = m

        res = CD.canliya_dagit_hepsi(ROOT)
        self.assertTrue(res["ok"])
        self.assertIn("başarıyla 'master' dalına birleştirildi", res["mesaj"])

    @patch("canli_dagitim.mevcut_dal_bul", return_value="studio/calisma")
    @patch("canli_dagitim.ana_dal_bul", return_value="master")
    @patch("subprocess.run")
    def test_canliya_dagit_tekil_commit_bulunamazsa(self, mock_run, mock_ana, mock_mevcut):
        def side_effect(cmd, **kwargs):
            m = MagicMock()
            if "show-ref" in cmd:
                m.returncode = 1  # İzole dal yok, fallback'e gir
            elif "git" in cmd and "log" in cmd:
                m.returncode = 0
                m.stdout = ""   # Commit bulunamadı
            else:
                m.returncode = 0
                m.stdout = ""
            return m
        mock_run.side_effect = side_effect

        res = CD.canliya_dagit_tekil("TALEP-999", ROOT)
        self.assertFalse(res["ok"])
        self.assertIn("commit bulunamadı", res["mesaj"])

    @patch("canli_dagitim.mevcut_dal_bul", return_value="studio/calisma")
    @patch("canli_dagitim.ana_dal_bul", return_value="master")
    @patch("subprocess.run")
    def test_canliya_dagit_tekil_basarili(self, mock_run, mock_ana, mock_mevcut):
        def side_effect(cmd, **kwargs):
            m = MagicMock()
            m.returncode = 0
            if "show-ref" in cmd:
                m.returncode = 1  # Fallback
            elif "git" in cmd and "log" in cmd:
                m.stdout = "a1b2c3d4e5f6\n"
            else:
                m.stdout = ""
            return m
        mock_run.side_effect = side_effect

        res = CD.canliya_dagit_tekil("TALEP-014", ROOT)
        self.assertTrue(res["ok"])
        self.assertIn("başarıyla 'master' dalına aktarıldı", res["mesaj"])

    @patch("canli_dagitim.ana_dal_bul", return_value="master")
    @patch("subprocess.run")
    def test_canliya_dagit_tetikle(self, mock_run, mock_ana):
        m = MagicMock()
        m.returncode = 0
        mock_run.return_value = m

        res_web = CD.canliya_dagit_tetikle("web", cwd=ROOT)
        self.assertTrue(res_web["ok"])
        self.assertIn("Web & Backend", res_web["mesaj"])

        res_mob = CD.canliya_dagit_tetikle("mobil", kanal="beta", cwd=ROOT)
        self.assertTrue(res_mob["ok"])
        self.assertIn("Mobil Uygulama", res_mob["mesaj"])

    @patch("github_issue_bridge.gh_mevcut_mu", return_value=True)
    @patch("musteri_talepleri.db_tum_talepler")
    @patch("subprocess.run")
    def test_issuelari_kapat_senkronizasyon(self, mock_run, mock_db, mock_gh):
        mock_db.return_value = [
            {"id": "TALEP-001", "durum": "COZULDU", "github_issue_number": 201},
            {"id": "TALEP-002", "durum": "COZULDU", "github_issue_number": 202},
            {"id": "TALEP-003", "durum": "GELISTIRILIYOR", "github_issue_number": 203},
        ]
        def side_effect(cmd, **kwargs):
            m = MagicMock()
            m.returncode = 0
            if "gh" in cmd and "list" in cmd:
                m.stdout = '[{"number": 201}]'
            return m
        mock_run.side_effect = side_effect

        with patch("github_issue_bridge.github_issue_kapat", return_value=True):
            res = CD.issuelari_kapat(ROOT)
            self.assertTrue(res["ok"])
            self.assertEqual(res["kapatilanlar"], [201])

    @patch("subprocess.run")
    def test_ana_dala_gec_dogrudan_basarili(self, mock_run):
        m = MagicMock()
        m.returncode = 0
        mock_run.return_value = m
        ok, err = CD.ana_dala_gec(ROOT, "master")
        self.assertTrue(ok)
        self.assertEqual(err, "")

    @patch("subprocess.run")
    @patch("pathlib.Path.exists", return_value=True)
    def test_ana_dala_gec_worktree_kurtarma(self, mock_exists, mock_run):
        call_count = 0
        def side_effect(cmd, **kwargs):
            nonlocal call_count
            call_count += 1
            m = MagicMock()
            if call_count == 1:
                # İlk checkout master hatası
                m.returncode = 1
                m.stderr = "fatal: 'master' is already used by worktree at '/Volumes/KIOXIA/test-wt'"
            elif "status" in cmd:
                # Worktree temiz
                m.returncode = 0
                m.stdout = ""
            elif "--detach" in cmd:
                # Detach başarılı
                m.returncode = 0
            elif call_count == 4 and "checkout" in cmd and "master" in cmd:
                # İkinci deneme başarılı
                m.returncode = 0
            else:
                m.returncode = 0
            return m

        mock_run.side_effect = side_effect
        ok, err = CD.ana_dala_gec(ROOT, "master")
        self.assertTrue(ok)
        self.assertEqual(err, "")

    @patch("subprocess.run")
    @patch("pathlib.Path.exists", return_value=True)
    def test_ana_dala_gec_worktree_kirli_hata(self, mock_exists, mock_run):
        def side_effect(cmd, **kwargs):
            m = MagicMock()
            if "status" in cmd:
                m.returncode = 0
                m.stdout = " M modified_file.py\n"
            elif "--detach" in cmd:
                m.returncode = 0
            else:
                m.returncode = 1
                m.stderr = "fatal: 'master' is already used by worktree at '/Volumes/KIOXIA/test-wt'"
            return m

        mock_run.side_effect = side_effect
        ok, err = CD.ana_dala_gec(ROOT, "master")
        self.assertFalse(ok)
        self.assertIn("kaydedilmemiş değişiklikler var", err)


class TestCanliDagitimGercekGit(unittest.TestCase):
    """Gerçek geçici git deposu ile dal izolasyonu, worktree merge ve master senkronizasyonu testleri."""

    def _git(self, cwd: Path, *args: str):
        import subprocess
        res = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr}")
        return res.stdout.strip()

    def _yeni_repo_ve_remote(self, tmp: Path) -> tuple[Path, Path]:
        origin = tmp / "origin.git"
        repo = tmp / "repo"
        origin.mkdir()
        repo.mkdir()
        self._git(origin, "init", "--bare")
        self._git(repo, "init", "-b", "master")
        self._git(repo, "config", "user.email", "test@studio.local")
        self._git(repo, "config", "user.name", "Studio Test")
        self._git(repo, "remote", "add", "origin", str(origin))
        (repo / "index.vue").write_text("button: bg-white/90\n", encoding="utf-8")
        (repo / "workspace").mkdir()
        (repo / "workspace" / "pano_snapshot.json").write_text('{"v": 1}\n', encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-m", "initial")
        self._git(repo, "push", "-u", "origin", "master")
        return repo, origin

    def test_birlestir_aktif_feature_dalini_ve_kirli_dosyalari_bozmaz(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            repo, _ = self._yeni_repo_ve_remote(Path(td))

            # 1. Onaylanacak feature/272 dalını oluştur
            self._git(repo, "checkout", "-b", "feature/272", "master")
            (repo / "talep272.txt").write_text("ok-272\n", encoding="utf-8")
            self._git(repo, "add", "talep272.txt")
            self._git(repo, "commit", "-m", "feat: talep 272")
            self._git(repo, "push", "-u", "origin", "feature/272")

            # 2. Aktif çalışma dalı feature/297'ye geç ve commit edilmemiş blog değişikliği bırak
            self._git(repo, "checkout", "-b", "feature/297", "master")
            (repo / "blog.vue").write_text("<NuxtLink to='/blog'>Blog</NuxtLink>\n", encoding="utf-8")
            self._git(repo, "add", "blog.vue")
            self._git(repo, "commit", "-m", "feat(blog): blog linki")
            (repo / "blog.vue").write_text("<NuxtLink to='/blog'>Blog WIP</NuxtLink>\n", encoding="utf-8")

            # 3. feature/297 aktifken müşteri panelinden feature/272 onaylansın
            res = CD.gorev_dali_birlestir("feature/272", cwd=repo)
            self.assertTrue(res["ok"], res)

            # Aktif dal hâlâ feature/297 olmalı ve WIP blog değişikliği korunmalı
            self.assertEqual(CD.mevcut_dal_bul(repo), "feature/297")
            self.assertIn("Blog WIP", (repo / "blog.vue").read_text(encoding="utf-8"))

            # feature/272 master'a birleşmiş ve silinmiş olmalı
            self.assertFalse(CD._dal_var_mi(repo, "feature/272"))
            master_files = self._git(repo, "ls-tree", "--name-only", "master")
            self.assertIn("talep272.txt", master_files)

    def test_gorev_dali_hazirla_mevcut_dala_guncel_masteri_senkronize_eder(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            repo, _ = self._yeni_repo_ve_remote(Path(td))

            # Eski master'dan feature/297 aç
            self._git(repo, "checkout", "-b", "feature/297", "master")
            (repo / "blog.vue").write_text("blog page\n", encoding="utf-8")
            self._git(repo, "add", "blog.vue")
            self._git(repo, "commit", "-m", "feat(blog): initial")

            # Master'a yeni bugfix (TALEP-042) girsin
            self._git(repo, "checkout", "master")
            (repo / "index.vue").write_text("button: dark:bg-bg-elevated\n", encoding="utf-8")
            self._git(repo, "add", "index.vue")
            self._git(repo, "commit", "-m", "fix(talep-042): dark mode button")
            self._git(repo, "push", "origin", "master")

            # feature/297 tekrar hazırlandığında master'daki TALEP-042 otomatik senkronize edilmeli
            res = CD.gorev_dali_hazirla({"tur": "GELISTIRME", "github_issue_number": 297}, cwd=repo)
            self.assertTrue(res["ok"], res)
            self.assertEqual(CD.mevcut_dal_bul(repo), "feature/297")
            self.assertIn("dark:bg-bg-elevated", (repo / "index.vue").read_text(encoding="utf-8"))
            self.assertTrue((repo / "blog.vue").exists())

    def test_guvenli_merge_kaynak_kod_cakismasini_ezmez_meta_dosyayi_cozer(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            repo, _ = self._yeni_repo_ve_remote(Path(td))

            # 1. Meta dosya çakışması (workspace/pano_snapshot.json) otomatik çözülmeli
            self._git(repo, "checkout", "-b", "feature/meta", "master")
            (repo / "workspace" / "pano_snapshot.json").write_text('{"v": 2}\n', encoding="utf-8")
            self._git(repo, "add", "workspace/pano_snapshot.json")
            self._git(repo, "commit", "-m", "meta branch")

            self._git(repo, "checkout", "master")
            (repo / "workspace" / "pano_snapshot.json").write_text('{"v": 3}\n', encoding="utf-8")
            self._git(repo, "add", "workspace/pano_snapshot.json")
            self._git(repo, "commit", "-m", "meta master")

            ok_meta, err_meta = CD._guvenli_merge(repo, "feature/meta", "merge meta")
            self.assertTrue(ok_meta, err_meta)

            # 2. Kaynak kod çakışması (index.vue) sessizce ezilmemeli, abort edilmeli
            self._git(repo, "checkout", "-b", "feature/kod", "master")
            (repo / "index.vue").write_text("button: old-transparent\n", encoding="utf-8")
            self._git(repo, "add", "index.vue")
            self._git(repo, "commit", "-m", "old index.vue")

            self._git(repo, "checkout", "master")
            (repo / "index.vue").write_text("button: dark-mode-fixed\n", encoding="utf-8")
            self._git(repo, "add", "index.vue")
            self._git(repo, "commit", "-m", "fix dark mode")

            ok_kod, err_kod = CD._guvenli_merge(repo, "feature/kod", "merge kod")
            self.assertFalse(ok_kod)
            self.assertIn("index.vue", err_kod)
            self.assertIn("dark-mode-fixed", (repo / "index.vue").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
