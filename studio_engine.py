#!/usr/bin/env python3
"""
Sanal Yazılım Stüdyosu — org_chart.json'daki rolleri sırayla Claude'a çalıştıran
doküman/kod üretim boru hattı.

Kullanım:
    pip install anthropic
    export ANTHROPIC_API_KEY=sk-ant-...
    python studio_engine.py                 # kaldığı yerden devam eder
    python studio_engine.py --reset         # state'i sıfırlayıp baştan başlar
    python studio_engine.py --yes           # soru sormadan çalışır
    python studio_engine.py --only cto      # sadece belirtilen rolleri çalıştırır
    python studio_engine.py --dry-run       # API'ye gitmeden planı gösterir
"""

import argparse
import json
import os
import re
import shutil
import signal
import sqlite3
import time
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path

# Log'un tail -f ile anlık izlenebilmesi için satır tamponlama.
sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

import studio_board as B


# -------------------------------------------------------------
# 1. ÇALIŞMA ALANI VE STATE
# -------------------------------------------------------------
ROOT = Path(__file__).resolve().parent
if str(ROOT / "scripts") not in sys.path:      # lazy import'lar (envanter, kapsam, faz planlama...) betik modunda da çözülsün (#279)
    sys.path.insert(0, str(ROOT / "scripts"))
WORKSPACE = ROOT / "workspace"
STATE_FILE = WORKSPACE / ".state.json"
SCRATCH_DIR = WORKSPACE / ".scratch"
TRACE_DIR = WORKSPACE / ".trace"
BRIEF_NAME = "proje_kapsami.md"
# Takvime saygı: sprint planlanan başlangıç tarihinden önce başlatılmaz.
RESPECT_CALENDAR = os.getenv("STUDIO_RESPECT_CALENDAR", "0") == "1"

# Uzak/mutlak yol yazımını engellemek için tüm çıktılar bu köklerin altında olmalı.
ALLOWED_OUTPUT_ROOTS = (WORKSPACE,)
# Tek istisna: kullanıcının elle düzenlediği, rollerin zenginleştirdiği canlı
# kapsam dokümanı proje kökünde durabilir (geriye dönük uyumluluk).
ALLOWED_OUTPUT_FILES = {ROOT / "proje_kapsami.md"}
DOC_DIR = WORKSPACE / "docs"
# Proje dokümanları workspace kuralı gereği workspace/docs/ altında yaşar;
# kökte bulunanlar geriye dönük olarak desteklenir.
WORKSPACE_DOCS = {BRIEF_NAME, "org_chart.json"}


def resolve_doc(name: str) -> Path:
    """Proje dokümanı okuma çözümü: workspace/docs/ öncelikli, kök geri dönüşümlü."""
    p = Path(name)
    if p.is_absolute():
        return p
    alt = DOC_DIR / name
    if alt.exists():
        return alt
    return ROOT / name


def resolve_script(name: str) -> Path:
    """Betik çözümü (yalıtım): projeye özel `workspace/scripts/<name>` öncelikli, yoksa framework `scripts/<name>`."""
    alt = WORKSPACE / "scripts" / name
    return alt if alt.exists() else ROOT / "scripts" / name


def resolve_path(path_str: str) -> Path:
    """org_chart'taki göreli yolu proje köküne göre çözer.

    Proje dokümanları (proje_kapsami.md, org_chart.json) workspace/docs
    altına yazılır; kökte var olanlar geriye dönük olarak oraya gider.
    """
    p = Path(path_str)
    if not p.is_absolute() and path_str in WORKSPACE_DOCS:
        if (DOC_DIR / path_str).exists() or not (ROOT / path_str).exists():
            return (DOC_DIR / path_str).resolve()
    return (ROOT / path_str).resolve()


def check_output_path(path_str: str) -> Path:
    p = resolve_path(path_str)
    if p in ALLOWED_OUTPUT_FILES:
        return p
    if not any(p == root or root in p.parents for root in ALLOWED_OUTPUT_ROOTS):
        raise ValueError(f"Çıktı yolu workspace/ dışına çıkıyor: {path_str}")
    return p


SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
TRACE_DIR.mkdir(parents=True, exist_ok=True)


LOCK_FILE = WORKSPACE / ".lock"


def acquire_lock() -> bool:
    """Tek koşucu garantisi. Zamanlanmış tetikleyici ile elle başlatılan koşu
    aynı anda çalışıp aynı dosyalara yazmasın diye."""
    if LOCK_FILE.exists():
        try:
            pid = int(LOCK_FILE.read_text(encoding="utf-8").strip())
            os.kill(pid, 0)          # süreç yaşıyor mu?
        except (ValueError, ProcessLookupError, PermissionError):
            LOCK_FILE.unlink(missing_ok=True)   # bayat kilit
        else:
            print(f"[i] Başka bir koşucu zaten çalışıyor (pid {pid}); bu tetikleme atlandı.")
            return False
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOCK_FILE.write_text(str(os.getpid()), encoding="utf-8")
    import atexit
    atexit.register(lambda: LOCK_FILE.unlink(missing_ok=True))
    return True


def load_state() -> dict:
    state = {"completed_outputs": [], "completed_steps": []}
    # 1. Önce studio.db'den oku
    try:
        conn = B.db_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT anahtar, deger FROM studio_state WHERE anahtar IN ('completed_outputs', 'completed_steps')")
            rows = dict(cur.fetchall())
            if rows:
                if "completed_outputs" in rows:
                    state["completed_outputs"] = json.loads(rows["completed_outputs"])
                if "completed_steps" in rows:
                    state["completed_steps"] = json.loads(rows["completed_steps"])
                return state
        finally:
            conn.close()
    except Exception:
        pass

    # 2. JSON fallback
    if STATE_FILE.exists():
        try:
            s = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            state["completed_outputs"] = s.get("completed_outputs", [])
            state["completed_steps"] = s.get("completed_steps", [])
            save_state(state)
            return state
        except json.JSONDecodeError:
            print("  [!] .state.json bozuk, sıfırdan başlanıyor.", file=sys.stderr)
    return state


def save_state(state: dict):
    # 1. studio.db'ye yaz
    try:
        conn = B.db_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                "INSERT OR REPLACE INTO studio_state (anahtar, deger) VALUES (?, ?)",
                ("completed_outputs", json.dumps(state.get("completed_outputs", []), ensure_ascii=False))
            )
            cur.execute(
                "INSERT OR REPLACE INTO studio_state (anahtar, deger) VALUES (?, ?)",
                ("completed_steps", json.dumps(state.get("completed_steps", []), ensure_ascii=False))
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"  [UYARI] studio.db state yazma hatası: {e}", file=sys.stderr)

    # 2. JSON'a yaz (Dual-write)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def mark_output_done(state: dict, path_str: str):
    if path_str not in state["completed_outputs"]:
        state["completed_outputs"].append(path_str)
    save_state(state)


def mark_step_done(state: dict, agent_id: str):
    if agent_id not in state["completed_steps"]:
        state["completed_steps"].append(agent_id)
    save_state(state)


def git_auto_commit(mesaj: str):
    """STUDIO_GIT_AUTO açıkken proje dosyalarını çalışma dalına commit'ler.

    .gitignore beyaz listesi sayesinde yalnızca proje çıktıları stage'lenir.
    Repo ana dalındaysa (main/master) önce GIT_BRANCH dalına geçilir —
    symbolic-ref kullanılır, yani çalışma ağacına (açık studio.db dahil)
    dokunulmaz. Ana dala otomatik commit/push yapılmaz; merge kullanıcı
    onayıdır. Repo/git yoksa tamamen no-op olur; git hataları üretimi
    durdurmaz.
    """
    if not GIT_AUTO or not (ROOT / ".git").exists():
        return

    def _git(*args) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=str(ROOT),
                              capture_output=True, text=True, timeout=120)
    try:
        dal = _git("branch", "--show-current").stdout.strip()
        sys.path.insert(0, str(ROOT / "scripts"))
        try:
            import canli_dagitim as CD
            ana_dal = CD.ana_dal_bul(ROOT)
        except Exception:
            ana_dal = "main"

        if not dal or dal in (ana_dal, "main", "master"):
            hedef = GIT_BRANCH
            if _git("rev-parse", "--verify", "--quiet", hedef).returncode != 0:
                if _git("branch", hedef).returncode != 0:
                    return
            if _git("symbolic-ref", "HEAD",
                    f"refs/heads/{hedef}").returncode != 0:
                return
            dal = hedef
        snap = ROOT / "scripts" / "pano_snapshot.py"
        if snap.exists():                          # studio.db git dışı: pano durumu okunabilir snapshot olarak commit'lenir
            try:
                subprocess.run([sys.executable, str(snap), "export"], cwd=str(ROOT), capture_output=True, timeout=30)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if not _git("status", "--porcelain").stdout.strip():
            return
        _git("add", "-A")
        if _git("commit", "-q", "-m", mesaj).returncode != 0:
            return
        if GIT_PUSH:
            _git("push", "-q", "-u", "origin", dal)
    except (OSError, subprocess.TimeoutExpired):
        pass


# -------------------------------------------------------------
# 1b. ORTAM ÖN KONTROLÜ (deterministik — model kullanılmaz)
# -------------------------------------------------------------
ENV_REPORT = ROOT / "workspace" / "docs" / "ortam_raporu.md"

# (komut, sürüm bayrağı) — sürüm komutu GERÇEKTEN çalıştırılır.
# PATH'te bulunmak yetmez: /usr/local/bin/flutter gibi sarmalayıcı betikler
# var olup çalışmayabilir (fvm'e devredip SDK yoksa girdi bekler ve asılır).
ENV_TOOLS = [
    ("node", "--version"), ("npm", "--version"), ("pnpm", "--version"),
    ("python3", "--version"), ("go", "version"), ("rustc", "--version"),
    ("cargo", "--version"), ("java", "-version"), ("dotnet", "--version"),
    ("ruby", "--version"), ("php", "--version"),
    ("flutter", "--version"), ("dart", "--version"), ("fvm", "--version"),
    ("swift", "--version"), ("xcodebuild", "-version"), ("adb", "version"),
    ("docker", "--version"), ("git", "--version"),
    ("cmake", "--version"), ("make", "--version"),
]
ENV_PROBE_TIMEOUT = 12


def probe_tool(name: str, flag: str) -> dict:
    """Aracı gerçekten çalıştırıp kullanılabilirliğini ölçer."""
    path = shutil.which(name)
    if not path:
        return {"tool": name, "status": "YOK", "path": None, "version": None, "note": ""}
    try:
        # stdin kapalı: etkileşimli bir sarmalayıcı soru sorarsa asılmasın, hemen düşsün.
        proc = subprocess.run(
            [name, flag], capture_output=True, text=True,
            timeout=ENV_PROBE_TIMEOUT, stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return {"tool": name, "status": "BOZUK", "path": path, "version": None,
                "note": f"{ENV_PROBE_TIMEOUT}s içinde yanıt vermedi (muhtemelen girdi bekliyor)"}
    except OSError as e:
        return {"tool": name, "status": "BOZUK", "path": path, "version": None, "note": str(e)}

    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    first = out.splitlines()[0][:80] if out else ""
    if proc.returncode != 0 and not first:
        return {"tool": name, "status": "BOZUK", "path": path, "version": None,
                "note": f"çıkış kodu {proc.returncode}"}
    return {"tool": name, "status": "VAR", "path": path, "version": first, "note": ""}


def preflight_env(force: bool = False) -> Path:
    """Araç zinciri envanterini ölçer ve rapora yazar. Token harcamaz."""
    if ENV_REPORT.exists() and not force:
        print(f"  [i] Mevcut ortam raporu kullanılıyor ({ENV_REPORT.name}). "
              f"Yenilemek için --refresh-env.")
        return ENV_REPORT

    print("  [i] Ortam taranıyor (her araç gerçekten çalıştırılıyor)...")
    results = [probe_tool(n, f) for n, f in ENV_TOOLS]

    import platform
    lines = [
        "# Ortam Raporu",
        "",
        "> Bu dosya `studio_engine.py` tarafından **ölçülerek** üretilir; model çıktısı değildir.",
        "> Her araç gerçekten çalıştırılmıştır — PATH'te görünmek kullanılabilir olmak demek değildir.",
        "",
        f"- Tarih: {time.strftime('%Y-%m-%d %H:%M')}",
        f"- İşletim sistemi: {platform.system()} {platform.release()} ({platform.machine()})",
        f"- Python: {platform.python_version()}",
        "",
        "## Araç Zinciri",
        "",
        "| Araç | Durum | Sürüm / Not |",
        "|---|---|---|",
    ]
    for r in results:
        detail = r["version"] or r["note"] or "—"
        lines.append(f"| `{r['tool']}` | **{r['status']}** | {detail} |")

    usable = [r["tool"] for r in results if r["status"] == "VAR"]
    broken = [r for r in results if r["status"] == "BOZUK"]
    lines += [
        "",
        "## Kısıt",
        "",
        "Seçilecek teknoloji stack'i **bu makinede derlenebilir ve test edilebilir** olmalıdır.",
        "Kullanılabilir araçlar: " + (", ".join(f"`{t}`" for t in usable) or "yok"),
        "",
    ]
    if broken:
        lines.append("**Kurulu görünen ama çalışmayan araçlar** (bunlara güvenilmemeli):")
        lines.append("")
        for r in broken:
            lines.append(f"- `{r['tool']}` → {r['path']} — {r['note']}")
        lines.append("")
    lines.append("Gerekli bir araç eksikse, stack kararı ya onsuz kurulmalı ya da "
                 "`devops_engineer` rolü kurulum adımlarını açıkça yazmalıdır.")

    ENV_REPORT.parent.mkdir(parents=True, exist_ok=True)
    ENV_REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ok = sum(1 for r in results if r["status"] == "VAR")
    print(f"  [✓] {ENV_REPORT.relative_to(ROOT)} — {ok} araç kullanılabilir, "
          f"{len(broken)} bozuk, {len(results) - ok - len(broken)} yok")
    return ENV_REPORT


# -------------------------------------------------------------
# 2. ANTIGRAVITY MOTORU (agy CLI)
# -------------------------------------------------------------
def _proje_backend() -> str:
    """STUDIO_BACKEND yoksa proje yapılandırması (workspace/studio.config.json → deney.backend), o da yoksa agy."""
    try:
        d = json.loads((ROOT / "workspace" / "studio.config.json").read_text(encoding="utf-8")).get("deney") or {}
        return d.get("backend") or "agy"
    except (OSError, ValueError):
        return "agy"


BACKEND = (os.getenv("STUDIO_BACKEND") or _proje_backend()).lower()
ONLY_GEMINI = bool(os.getenv("STUDIO_ONLY_GEMINI") == "1")
AGY_MODEL = os.getenv("STUDIO_AGY_MODEL", "")   # boş = agy models listesinden dinamik seçilir (#392)
AGY_TIMEOUT = int(os.getenv("STUDIO_AGY_TIMEOUT", "1800"))
AGY_CIKIS_TOLERANSI = int(os.getenv("STUDIO_AGY_CIKIS_TOLERANSI", "15"))      # yanıt JSON'u görüldükten sonra süreç çıkmazsa kesmeden önce beklenecek sn (#313)
MODEL_OTOMATIK_GECIS = os.getenv("STUDIO_MODEL_OTOMATIK_GECIS", "0") == "1"   # 1: silinmiş modelde önerilen ilk modele otomatik geç (#392)
MODEL_SECIM_BEKLE = int(os.getenv("STUDIO_MODEL_BEKLE", "1800"))              # silinmiş modelde panel/CLI seçimini bekleme süresi (sn); 0 = hemen hata ver (#392)
# Devin AI arka ucu (devin CLI, -p print kipi; STUDIO_DEVIN_CLOUD=1 ile bulut oturumu).
DEVIN_MODEL = os.getenv("STUDIO_DEVIN_MODEL", "")   # boş = hesap/CLI varsayılanı
CLAUDE_MODEL = os.getenv("STUDIO_CLAUDE_MODEL", "sonnet")  # sonnet / opus / haiku
DEVIN_TIMEOUT = int(os.getenv("STUDIO_DEVIN_TIMEOUT", "3600"))
# devin -p'de model yanıtı bitip (finish_reason=stop) süreç çıkmadan asılı
# kalabiliyor (ör. otomatik "continue" isteği API'de takılıyor). sessions.db'de
# bu kadar saniye yeni düğüm görünmezse son tamamlanmış asistan mesajı
# kurtarılır ve süreç kesilir.
DEVIN_STALL = int(os.getenv("STUDIO_DEVIN_STALL", "300"))
CLAUDE_TIMEOUT = int(os.getenv("STUDIO_CLAUDE_TIMEOUT", "1800"))
# Evrensel asılı-kalma gözcüsü: bir CLI çağrısı bu kadar saniye boyunca
# hiçbir canlılık sinyali üretmezse (CPU ilerlemesi, stdout baytı, açık
# ESTABLISHED TCP soketi) süreç grubu öldürülür ve CliStalledError fırlatılır.
# 0 = kapalı. Amaç: API isteği ölümcül takıldığında ~60 dk'lık timeout
# beklemek yerine erken fark edip yeniden denemek.
CLI_STALL = int(os.getenv("STUDIO_CLI_STALL", "600"))
# Asılı kalma (CliStalledError) sonrası çağrının en fazla kaç kez otomatik
# yeniden deneneceği. Üst sınır kısır döngüyü engeller; tükenince hata
# çağırana yükselir.
CALL_RETRY = int(os.getenv("STUDIO_CALL_RETRY", "2"))


class CliStalledError(RuntimeError):
    """CLI süreci canlılık sinyali üretmeden asılı kaldı; çağrı tekrarlanabilir."""


class InvalidModelError(RuntimeError):
    """Ayarlı/seçilen model sağlayıcı listesinde artık bulunmuyor (#392)."""

    def __init__(self, backend: str, model: str, message: str,
                 oneriler: list | None = None,
                 mevcut_modeller: list | None = None):
        super().__init__(message)
        self.backend = backend
        self.model = model
        self.oneriler = list(oneriler or [])
        self.mevcut_modeller = list(mevcut_modeller or [])
DEVIN_CLOUD = os.getenv("STUDIO_DEVIN_CLOUD", "0") == "1"
DEVIN_PERMISSION_MODE = os.getenv("STUDIO_DEVIN_PERMISSION_MODE", "dangerous")
EFFORT = os.getenv("STUDIO_EFFORT", "high")   # low | medium | high
MAX_TOKENS = int(os.getenv("STUDIO_MAX_TOKENS", "64000"))

# Otomatik git yedekleme: proje çıktıları her üretimde çalışma dalına
# commit'lenir (repo yoksa no-op). main/master'a asla otomatik yazılmaz —
# ana dala merge kullanıcı onayıdır (./basla.sh --merge).
GIT_AUTO = os.getenv("STUDIO_GIT_AUTO", "1") == "1"
GIT_PUSH = os.getenv("STUDIO_GIT_PUSH", "1") == "1"
GIT_BRANCH = os.getenv("STUDIO_GIT_BRANCH", "studio/calisma")



def _trace_seq() -> int:
    return len(list(TRACE_DIR.glob("[0-9]*.json"))) + 1


def trace_begin(meta: dict) -> Path:
    """Çağrı başlarken 'şu an ne yapılıyor' bilgisini diske yazar."""
    (TRACE_DIR / "current.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    live = TRACE_DIR / "current.out"
    live.write_text("", encoding="utf-8")
    return live


def trace_end(meta: dict, system_prompt: str, user_prompt: str,
              response: str, usage: dict, cost: float, duration: float):
    """Tamamlanan çağrının tamamını (giden + gelen) kalıcı olarak saklar."""
    record = {
        **meta,
        "finished_at": time.time(),
        "duration_s": round(duration, 1),
        "usage": usage,
        "cost_usd": cost,
        "response_chars": len(response),
        "system_prompt": system_prompt,
        "user_prompt": user_prompt,
        "response": response,
    }
    (TRACE_DIR / f"{meta['seq']:04d}.json").write_text(
        json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")

    summary = {k: record[k] for k in
               ("seq", "role", "target", "backend", "model", "effort",
                "duration_s", "cost_usd", "response_chars")}
    summary["tokens_in"] = usage.get("input_tokens", 0)
    summary["tokens_out"] = usage.get("output_tokens", 0)
    summary["tokens_thinking"] = usage.get("thinking_tokens", 0)
    summary["tokens_total"] = usage.get("total_tokens", 0) or (summary["tokens_in"] + summary["tokens_out"])
    with (TRACE_DIR / "index.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(summary, ensure_ascii=False) + "\n")

    # studio.db maliyet_kayitlari tablosuna ekle
    try:
        conn = B.db_conn()
        try:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO maliyet_kayitlari (tarih, rol, backend, model, cost_usd, detay)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                datetime.now().isoformat(),
                summary.get("role"),
                summary.get("backend"),
                summary.get("model"),
                summary.get("cost_usd", 0.0),
                json.dumps(summary, ensure_ascii=False)
            ))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass

    (TRACE_DIR / "current.json").write_text("{}", encoding="utf-8")


def trace_fail(meta: dict, error: str, duration: float):
    """Başarısız çağrıyı kalıcı olarak kaydeder.

    Kritik nokta: current.json 'ended_at' + 'error' ile yazılır ki koşucu
    öldüğünde kontrol ekranı bayat 'started_at'ten sayan donuk bir sayaç
    göstermesin; bunun yerine kesilen çağrı ve sebebi görünsün.
    """
    now = time.time()
    record = {
        **meta,
        "finished_at": now,
        "duration_s": round(duration, 1),
        "error": error[:500],
    }
    try:
        (TRACE_DIR / f"{meta['seq']:04d}.json").write_text(
            json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass

    summary = {k: record.get(k) for k in
               ("seq", "role", "target", "backend", "model", "effort", "duration_s")}
    summary["error"] = error[:200]
    try:
        with (TRACE_DIR / "index.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(summary, ensure_ascii=False) + "\n")
    except OSError:
        pass

    # Kesilen çağrı 'sona erdi' olarak işaretlenir — ctl artık sağlam sayaç yerine
    # sabitlenmiş süre + hata sebebini gösterir.
    ended = {**meta, "ended_at": now, "error": error[:300],
             "duration_s": round(duration, 1)}
    try:
        (TRACE_DIR / "current.json").write_text(
            json.dumps(ended, indent=2, ensure_ascii=False), encoding="utf-8")
        (TRACE_DIR / "current.out").write_text(
            f"[ÇAĞRI KESİLDİ] {error}\n", encoding="utf-8")
    except OSError:
        pass


VALID_BACKENDS = ("agy", "devin", "claude")


def _normalize_dynamic_role(r: dict) -> dict:
    """ekip_yapisi.json rolleri serbest şemalıdır (purpose/responsibilities/deliverables...); org şemasının zorunlu alanlarını doldurur (issue #211)."""
    rid = str(r["id"])
    r.setdefault("title", rid.replace("_", " ").title())
    if not r.get("system_prompt"):
        parca = [f"Sen '{r['title']}' ({rid}) rolüsün."]
        if r.get("purpose"):
            parca.append(f"Amaç: {r['purpose']}")
        gor = r.get("responsibilities")
        if isinstance(gor, list) and gor:
            parca.append("Sorumluluklar:\n" + "\n".join(f"- {g}" for g in gor if isinstance(g, str)))
        elif isinstance(gor, str):
            parca.append(f"Sorumluluklar: {gor}")
        for ek in ("constraint", "note", "decision_gate"):
            if isinstance(r.get(ek), str) and r[ek]:
                parca.append(f"{ek}: {r[ek]}")
        r["system_prompt"] = "\n".join(parca)
    for alan in ("inputs", "outputs", "tools"):
        if not isinstance(r.get(alan), list):
            r[alan] = []
    return r


def load_and_merge_dynamic_roles(org: dict) -> dict:
    """CTO ve Product Owner tarafından tanımlanan ekip_yapisi.json varsa rolleri org şemasına ekler."""
    team_file = WORKSPACE / "docs" / "ekip_yapisi.json"
    if team_file.exists():
        try:
            data = json.loads(team_file.read_text(encoding="utf-8"))
            roles = data.get("roles") or data.get("hierarchy") or []
            existing_ids = {a["id"] for a in org.get("hierarchy", [])}
            for r in roles:
                if isinstance(r, dict) and r.get("id") and r["id"] not in existing_ids:
                    r = _normalize_dynamic_role(r)
                    r.setdefault("stage", "build")
                    r.setdefault("backend", BACKEND)
                    r.setdefault("model", AGY_MODEL)
                    org["hierarchy"].append(r)
                    existing_ids.add(r["id"])
                    print(f"  [i] Dinamik ekip rolü yüklendi: {r['id']} ({r.get('title', '')})")
        except Exception as e:
            print(f"  [!] ekip_yapisi.json okunamadı: {e}", file=sys.stderr)
    return org


def synthesize_role(org: dict, role_id: str) -> dict:
    """Şemada doğrudan yer almayan türetilmiş bir geliştirici veya testçi rolünü dinamik olarak oluşturur."""
    for a in org.get("hierarchy", []):
        if a["id"] == role_id:
            return a

    is_tester = any(k in role_id.lower() for k in ("test", "qa", "auditor", "denet", "screen", "visitor"))
    title = role_id.replace("_", " ").title()

    if is_tester:
        tools = [
            "Read", "Glob", "Grep", "Bash(node:*)", "Bash(npm:*)", "Bash(npx:*)",
            "Bash(curl:*)", "Bash(git status:*)", "Bash(ls:*)", "Bash(cat:*)",
            "Bash(head:*)", "Bash(grep:*)"
        ]
        inputs = [
            "workspace/docs/kabul_kriterleri.md",
            "workspace/docs/ekran_envanteri.md",
            "workspace/docs/ux_akislari.md",
            _uygulama_dizini() + "/",
            "workspace/src/backend/"
        ]
        outputs = ["workspace/docs/test_raporu.md", "workspace/docs/bug_raporlari.md"]
        prompt = (
            f"Sen dinamik olarak ölçeklenmiş uzman '{title}' ({role_id}) testçi rolüsün.\n"
            f"Görevin: Çalışan sistem (localhost:" + " ve ".join(str(p) for p in B.live_ports()) + ") üzerinde kullanıcı kabul kriterlerine, "
            f"ekran envanterine ve kullanıcı akışlarına göre GERÇEK ZİYARETÇİ gözüyle her ekranı, butonu, "
            f"linki ve formu denetlemektir. Mock testlerle yetinmez, DOM'u ve ağ isteklerini zorlarsın. "
            f"Bulduğun her aksaklığı ve eksikliği açıkça raporlarsın."
        )
    else:
        tools = [
            "Read", "Glob", "Grep", "Bash(node:*)", "Bash(npm:*)", "Bash(npx:*)",
            "Bash(curl:*)", "Bash(git status:*)", "Bash(git diff:*)", "Bash(ls:*)",
            "Bash(cat:*)", "Bash(head:*)", "Bash(grep:*)"
        ]
        inputs = [
            "workspace/docs/teknik_mimari_dokumani.md",
            "workspace/docs/tasarim_sistemi.md",
            "workspace/docs/backlog.md",
            "workspace/docs/kabul_kriterleri.md"
        ]
        outputs = ["workspace/src/"]
        prompt = (
            f"Sen dinamik olarak ölçeklenmiş uzman '{title}' ({role_id}) geliştirici rolüsün.\n"
            f"Görevin: Mimariye ve tasarım sistemine tam sadık kalarak sana atanan özellikleri "
            f"veya tespit edilen eksiklikleri kodlamaktır. Mevcut çalışan kodları koruyup genişletirsin."
        )

    synthetic_agent = {
        "id": role_id,
        "title": title,
        "system_prompt": prompt,
        "inputs": inputs,
        "outputs": outputs,
        "stage": "build",
        "backend": BACKEND,
        "model": AGY_MODEL,
        "max_words": 1800,
        "tools": tools,
        "_synthetic": True
    }
    org.setdefault("hierarchy", []).append(synthetic_agent)
    print(f"  [i] Rol dinamik olarak sentezlendi ve yetkilendirildi: {role_id} ({title})")
    return synthetic_agent


def _modeller_mod():
    """scripts/modeller.py modülünü tembel yükler."""
    sp = str(ROOT / "scripts")
    if sp not in sys.path:
        sys.path.insert(0, sp)
    import modeller as MOD  # noqa: E402
    return MOD


def _db_varsayilan_model(backend: str) -> str:
    try:
        return B.varsayilan_model_al(backend) or ""
    except Exception:
        return ""


def _dinamik_agy_model(effort: str = "high", only_gemini: bool = False) -> str:
    """agy için DB varsayılanı > env > canlı `agy models` dinamik varsayılanını döner."""
    db_m = _db_varsayilan_model("agy")
    if db_m:
        return db_m
    env_m = (os.getenv("STUDIO_AGY_MODEL") or AGY_MODEL or "").strip()
    if env_m:
        return env_m
    try:
        return _modeller_mod().varsayilan_model(
            "agy", effort=effort or EFFORT, only_gemini=only_gemini or ONLY_GEMINI,
            kok=ROOT, exe=find_exe("agy"))
    except Exception:
        return ""


def resolve_engine(agent: dict, override: dict | None = None) -> tuple[str, str, str, list]:
    """Rolün motorunu belirler: (backend, model, effort, tools).

    Öncelik zinciri:
      1. Görev/sprint/sohbet override'ı (motor_override tablosu)
      2. DB proje varsayılanı (panel/CLI'dan seçilen VARSAYILAN_<BACKEND>)
      3. Ortam değişkeni (STUDIO_AGY_MODEL / STUDIO_CLAUDE_MODEL / STUDIO_DEVIN_MODEL)
      4. Rol tanımı (org_chart.json → model)
      5. Sağlayıcı CLI'sından dinamik varsayılan (scripts/modeller.py)
    """
    override = override or {}
    effort = override.get("effort") or agent.get("effort") or EFFORT

    if ONLY_GEMINI or os.getenv("STUDIO_ONLY_GEMINI") == "1":
        backend = "agy"
        db_m = _db_varsayilan_model("agy")
        env_m = (os.getenv("STUDIO_AGY_MODEL") or AGY_MODEL or "").strip()
        model = ""
        if override and override.get("backend") in (None, "", "agy") and override.get("model"):
            model = override["model"]
        elif db_m:
            model = db_m
        elif env_m:
            model = env_m
        elif agent.get("backend") in (None, "", "agy") and agent.get("model"):
            model = agent["model"]
        if any(k in (model or "").lower() for k in ("opus", "sonnet", "haiku", "claude", "swe-", "gpt")):
            model = ""
        if not model:
            model = _dinamik_agy_model(effort, only_gemini=True)
        tools = agent.get("tools") or []
        if not isinstance(tools, list):
            raise ValueError(f"'{agent['id']}' rolünde 'tools' liste olmalı")
        return (backend, model, effort, tools)

    backend = (override.get("backend") or agent.get("backend")
               or BACKEND or "agy").lower()
    if backend not in VALID_BACKENDS:
        raise ValueError(
            f"'{agent['id']}' rolünde geçersiz backend '{backend}'. "
            f"Geçerli değerler: {', '.join(VALID_BACKENDS)}")

    db_m = _db_varsayilan_model(backend)
    if backend == "devin":
        env_m = (os.getenv("STUDIO_DEVIN_MODEL") or DEVIN_MODEL or "").strip()
        model = override.get("model") or db_m or env_m or agent.get("devin_model") or ""
    elif backend == "claude":
        env_m = (os.getenv("STUDIO_CLAUDE_MODEL") or CLAUDE_MODEL or "").strip()
        model = (override.get("model") or db_m or agent.get("claude_model")
                 or agent.get("model") or env_m or "sonnet")
        # Rol modeli Gemini ismi taşıyorsa claude karşılığına düş.
        if "gemini" in (model or "").lower():
            model = db_m or env_m or "sonnet"
    else:
        env_m = (os.getenv("STUDIO_AGY_MODEL") or AGY_MODEL or "").strip()
        model = (override.get("model") or db_m or env_m
                 or agent.get("model") or "")
        if not model or model.strip().lower() in ("auto", "varsayilan", "default"):
            model = _dinamik_agy_model(effort, only_gemini=False)

    tools = agent.get("tools") or []
    if not isinstance(tools, list):
        raise ValueError(f"'{agent['id']}' rolünde 'tools' liste olmalı")
    return (backend, model, effort, tools)


class CliResult:
    """CLI yanıtını tutan hafif sarmalayıcı."""

    def __init__(self, text: str, stop_reason: str, cost: float, usage: dict):
        self.text = text
        self.stop_reason = stop_reason
        self.cost = cost
        self.usage = usage


def _json_kurtar(out: str) -> dict | None:
    """Bozuk/kırpık CLI çıktısından ilk geçerli JSON nesnesini söker.

    stdout'a uyarı satırları veya ardışık nesneler karışırsa json.loads
    toptan patlar; baştan tarayarak ilk parse edilebilen {...} bloğu döndürür.
    """
    s = (out or "").strip()
    dec = json.JSONDecoder(strict=False)
    ilk = None
    for i, ch in enumerate(s):
        if ch != "{":
            continue
        try:
            obj, _ = dec.raw_decode(s[i:])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            if ilk is None:
                ilk = obj
            if any(k in obj for k in ("result", "response", "is_error")):
                return obj
    return ilk


class CallAborted(Exception):
    """Çalışan görev/çağrı kontrol isteğiyle kesildi (stop, skip, goto, force).

    RuntimeError'dan ayrı tutulur: kota/limit yeniden deneme döngüsüne
    girmesin, doğrudan koşucunun kontrol işleyicisine ulaşsın.
    """


def _cli_grup_stats(pgid: int) -> tuple[float | None, int]:
    """Süreç grubu için (toplam_cpu_saniye, established_tcp_sayisi).

    pgrep/ps/lsof her 15s'de bir çağrılır — maliyeti ihmal edilebilir.
    Ölçüm başarısızsa cpu None döner (o sinyal atlanır, diğerleri konuşur).
    """
    try:
        out = subprocess.run(["pgrep", "-g", str(pgid)],
                             capture_output=True, text=True, timeout=5).stdout
        pids = [p for p in out.split() if p.strip().isdigit()]
    except (OSError, subprocess.SubprocessError):
        pids = []
    if not pids:
        return None, 0
    csvp = ",".join(pids)
    cpu = 0.0
    try:
        out = subprocess.run(["ps", "-o", "time=", "-p", csvp],
                             capture_output=True, text=True, timeout=5).stdout
        for tok in out.split():
            # ps TIME biçimi: [[gg-]ss:]dd:ss  → gün önekinde "-" kullanır
            try:
                vals = [float(x) for x in tok.replace("-", ":").split(":")]
            except ValueError:
                continue
            sn = 0.0
            for v in vals:
                sn = sn * 60 + v
            cpu += sn
    except (OSError, subprocess.SubprocessError):
        cpu = None
    soket = 0
    try:
        out = subprocess.run(
            ["lsof", "-a", "-nP", "-iTCP", "-sTCP:ESTABLISHED", "-p", csvp],
            capture_output=True, text=True, timeout=10).stdout
        soket = out.count("ESTABLISHED")
    except (OSError, subprocess.SubprocessError):
        pass
    return cpu, soket


def _run_cli(cmd: list, cwd: Path, timeout: int, name: str,
             stdin_text: str | None = None,
             on_stdout_line=None,
             kesme=None,
             stall_after: int = CLI_STALL):
    """CLI'yi kesilebilir şekilde çalıştırır.

    Normal akışta subprocess.run ile aynıdır. Farkı: her yarım saniyede
    workspace/.control/force bayrağına bakılır; bayrak varsa süreç grubu
    SIGTERM ile öldürülür ve CallAborted fırlatılır (--gec/--atla --force).
    `stdin_text` verilirse ayrı bir yazıcı iş parçacığıyla sürecin
    stdin'ine beslenir (uzun prompt'lar argv sınırını aşar).
    `on_stdout_line` verilirse stdout satır satır okuyucu iş parçacığıyla
    tüketilir ve her satır geri çağrıya iletilir (canlı akış için).
    `kesme` bir threading.Event ise set edildiğinde süreç grubu SIGTERM ile
    kapatılır; hata fırlatılmaz, çıkış koduyla dönülür (çağıran kurtarma
    mantığını uygular — örn. devin asılı kalma tespiti).
    """
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE if stdin_text is not None else None,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, cwd=str(cwd), start_new_session=True,
    )
    if stdin_text is not None:
        def _besle():
            try:
                proc.stdin.write(stdin_text)
                proc.stdin.close()
            except (OSError, BrokenPipeError):
                pass
        threading.Thread(target=_besle, daemon=True).start()
    # Canlılık sayacı: stdout baytı, CPU ilerlemesi veya açık TCP soketi
    # görüldükçe güncellenir. Hiçbiri stall_after saniyedir yoksa çağrı
    # asılı sayılıp CliStalledError fırlatılır.
    son_canli = [time.time()]
    # stdout/stderr HER ZAMAN arka plan iş parçacığıyla tahliye edilir —
    # on_stdout_line'sız çağrılarda da boru 64 KB'da dolarsa çocuk süreç
    # write()'da bloke olup ana süreçle karşılıklı bekler (pipe deadlock).
    # Okuyucular hem veriyi toplar hem de (varsa) canlı geri çağrıyı besler.
    out_parca, err_parca = [], []
    idle_bg_zamani = [None]

    def _oku_out():
        try:
            if on_stdout_line is not None:
                for satir in proc.stdout:
                    out_parca.append(satir)
                    son_canli[0] = time.time()
                    try:
                        on_stdout_line(satir)
                    except Exception:
                        pass
            else:
                for veri in iter(lambda: proc.stdout.read(4096), ""):
                    if not veri:
                        break
                    out_parca.append(veri)
                    son_canli[0] = time.time()
        except (OSError, ValueError):
            pass

    def _oku_err():
        try:
            for veri in iter(lambda: proc.stderr.read(4096), ""):
                if not veri:
                    break
                err_parca.append(veri)
                if "root agent idle; waiting up to" in veri:
                    idle_bg_zamani[0] = time.time()
                son_canli[0] = time.time()
        except (OSError, ValueError):
            pass

    okuyucular = []
    for hedef in (_oku_out, _oku_err):
        t = threading.Thread(target=hedef, daemon=True)
        t.start()
        okuyucular.append(t)
    deadline = time.time() + timeout
    try:
        son_olcum = {"t": 0.0, "cpu": None}
        while proc.poll() is None:
            if B.is_set("force"):
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except OSError:
                        pass
                raise CallAborted(f"{name} çağrısı kullanıcı isteğiyle kesildi (--force).")
            if kesme is not None and kesme.is_set():
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except OSError:
                        pass
                break
            if idle_bg_zamani[0] is not None and time.time() - idle_bg_zamani[0] > 60:
                print(f"      [{name}] Kök ajan boşta (idle) ve arka plan süreci 60s içinde sonlanmadı; asılı kalmayı önlemek için kesiliyor.", file=sys.stderr)
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except OSError:
                        pass
                break
            if stall_after and time.time() - son_canli[0] > stall_after:
                # 15s'de bir ölç: CPU ilerliyor mu / açık soket var mı.
                # İkisi de yoksa süreç ölü bir beklemede (asılı HTTP isteği)
                # — kesip CliStalledError ile çağıranın tekrarlamasına bırak.
                if time.time() - son_olcum["t"] >= 15:
                    son_olcum["t"] = time.time()
                    try:
                        cpu, soket = _cli_grup_stats(os.getpgid(proc.pid))
                    except OSError:
                        cpu, soket = None, 0
                    if cpu is not None and son_olcum["cpu"] is not None \
                            and cpu > son_olcum["cpu"] + 0.5:
                        son_canli[0] = time.time()   # CPU ilerliyor → canlı
                    elif soket > 0 and name != "agy":
                        son_canli[0] = time.time()   # açık bağlantı var → canlı (agy harici: agy API havuzu kalıcı soket tutar)
                    if cpu is not None:
                        son_olcum["cpu"] = cpu
                if time.time() - son_canli[0] > stall_after:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                        proc.wait(timeout=5)
                    except (OSError, subprocess.TimeoutExpired):
                        try:
                            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                        except OSError:
                            pass
                    raise CliStalledError(
                        f"{name} {stall_after}s boyunca canlılık sinyali "
                        "üretmedi (CPU ilerlemesi/çıktı/açık soket yok).")
            if time.time() > deadline:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except OSError:
                    pass
                raise RuntimeError(f"{name} {timeout}s içinde yanıt vermedi.")
            time.sleep(0.5)
        for t in okuyucular:
            t.join(timeout=10)
        out, err = "".join(out_parca), "".join(err_parca)
        # Yarış: süreç SIGTERM ile zaten ölüp döngüden çıkmış olabilir;
        # yarım kalan çıktı parse hatasına dönüşmesin, CallAborted korunur.
        if B.is_set("force"):
            raise CallAborted(f"{name} çağrısı kullanıcı isteğiyle kesildi (--force).")
    finally:
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                pass
    return proc.returncode, out or "", err or ""


def find_exe(name: str) -> str | None:
    """Komutu bulur. PATH eksik olsa bile STUDIO_<AD>_BIN ve bilinen dizinler taranır."""
    override = os.getenv(f"STUDIO_{name.upper()}_BIN")
    if override and Path(override).exists():
        return override
    found = shutil.which(name)
    if found:
        return found
    for base in ("~/.local/bin", "~/.npm-global/bin", "/usr/local/bin",
                 "/opt/homebrew/bin", "~/.gemini/antigravity/bin",
                 "/Applications/Devin.app/Contents/Resources/app/extensions/windsurf/devin/bin"):
        cand = Path(base).expanduser() / name
        if cand.exists():
            return str(cand)
    return None


def _call_cli(*args, **kwargs):
    raise RuntimeError("Claude CLI kesin olarak devre dışı bırakılmıştır. Tüm süreç Antigravity ile yürütülür.")


def _call_once(*args, **kwargs):
    raise RuntimeError("Anthropic API kesin olarak devre dışı bırakılmıştır. Tüm süreç Antigravity ile yürütülür.")


AGY_EFFORTS = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}


def _gecersiz_model_hatasi_uret(backend: str, model: str, raw_detail: str,
                                effort: str = "", exe: str | None = None) -> InvalidModelError:
    """CLI geçersiz model hatası döndüğünde canlı listeyi sorgulayıp önerili InvalidModelError üretir."""
    oneriler: list = []
    mevcut: list = []
    try:
        MOD = _modeller_mod()
        d = MOD.model_dogrula(backend, model, kok=ROOT, zorla=True, exe=exe,
                              effort=effort, only_gemini=(ONLY_GEMINI and backend == "agy"),
                              hata_metni=raw_detail)
        oneriler = d.get("oneriler") or []
        mevcut = d.get("mevcut_modeller") or []
    except Exception:
        pass
    oneri_str = ", ".join(m["id"] for m in oneriler[:4]) if oneriler else ""
    ozet = f"{backend} modeli '{model}' artık mevcut değil (kaldırılmış veya adı değişmiş)."
    if oneri_str:
        ozet += f" Önerilen: {oneri_str} — Seçmek için: ./basla.sh --model {oneriler[0]['id']} {backend}"
    else:
        ozet += f" Detay: {raw_detail[:260]}"
    return InvalidModelError(backend, model, ozet, oneriler=oneriler, mevcut_modeller=mevcut)


def _call_agy(system_prompt: str, user_prompt: str, effort: str, model: str,
              tools: list | None = None) -> CliResult:
    """Antigravity CLI'yi print kipinde çalıştırır.

    1. agy'de --system-prompt olmadığından rol promptu kullanıcı mesajının başına etiketle eklenir.
    2. Model adı effort içeriyorsa (ör. gemini-4-neon-high), ayrıca --effort argümanı eklenmez.
    3. Rol araç (tools) istiyorsa --dangerously-skip-permissions bayrağıyla araç kullanımına izin verilir
       ve çalışma dizini proje kökü (ROOT) olur. Saf metin üreteçleri ise SCRATCH_DIR'de çalışır.
    """
    exe = find_exe("agy")
    if not exe:
        sys.exit("[HATA] 'agy' bulunamadı. Lütfen Antigravity CLI'nın kurulu olduğundan emin olun (~/.local/bin/agy).")

    model = (model or "").strip()
    if not model or model.lower() in ("auto", "varsayilan", "default"):
        model = _dinamik_agy_model(effort, only_gemini=ONLY_GEMINI)

    merged = (
        f"<rol_tanimi>\n{system_prompt}\n</rol_tanimi>\n\n"
        f"Yukarıdaki rol tanımına göre davran.\n\n{user_prompt}"
    ).replace("\x00", "")
    cmd = [
        exe,
        "--output-format", "stream-json",
        "--disable-slash-commands",
        "--dangerously-skip-permissions",
        "--print-timeout", f"{AGY_TIMEOUT}s",
    ]
    if model:
        cmd += ["--model", model]

    if not model or not model.endswith(("-low", "-medium", "-high", "-xhigh", "-max", "-thinking")):
        cmd += ["--effort", AGY_EFFORTS.get(effort, "high")]
    cmd.append(f"-p={merged}")

    run_cwd = ROOT if tools else SCRATCH_DIR
    live = TRACE_DIR / "current.out"
    try:
        live.write_text("", encoding="utf-8")
    except OSError:
        pass

    canli_kilit = threading.Lock()
    arac_sayac = [0]
    t_start = time.time()
    son_aktivite = [time.time()]
    izle_dur = threading.Event()

    def _arac_olayi_kaydet(ad: str, ozet: str):
        """Ajanın araç çağrısını kalıcı etkinliğe (audit_log) yazar (v2 gözlem, #259); çağrı başına en çok 400."""
        if arac_sayac[0] >= 400:
            return
        arac_sayac[0] += 1
        try:
            sys.path.insert(0, str(ROOT / "scripts"))
            import gozlem as GO
            cur = json.loads((TRACE_DIR / "current.json").read_text(encoding="utf-8") or "{}")
            GO.arac_olayi(ad, ozet, cur.get("task"), cur.get("role"))
        except Exception:
            pass

    def _canli_yaz(satir: str):
        try:
            son_aktivite[0] = time.time()
            with canli_kilit, live.open("a", encoding="utf-8") as f:
                f.write(satir.rstrip() + "\n")
        except OSError:
            pass

    try:
        cwd_rel = str(run_cwd.relative_to(ROOT)) if run_cwd != ROOT else "."
    except (ValueError, AttributeError):
        cwd_rel = str(run_cwd)
    _canli_yaz(
        f"🤖 [AGY / GEMINI AKTİF]\n"
        f"────────────────────────────────────────────────────────────\n"
        f"  • Model        : {model} (effort: {effort})\n"
        f"  • Çalışma Alanı: {cwd_rel}\n"
        f"  • Başlangıç    : {datetime.now().strftime('%H:%M:%S')} (zaman aşımı: {AGY_TIMEOUT}s)\n"
        f"────────────────────────────────────────────────────────────"
    )

    def _agy_nabiz():
        while not izle_dur.is_set():
            gecen = int(time.time() - t_start)
            sessizlik = int(time.time() - son_aktivite[0])
            dakika = gecen // 60
            saniye = gecen % 60
            sure_str = f"{dakika}dk {saniye}sn" if dakika else f"{saniye}sn"
            try:
                os.utime(live, None)
            except OSError:
                pass
            if sessizlik >= 20 and sessizlik % 20 < 4:
                _canli_yaz(f"⏳ [bekleniyor] Model düşünüyor / araç sonucu bekleniyor... ({sure_str})")
            izle_dur.wait(3)

    t_nabiz = threading.Thread(target=_agy_nabiz, daemon=True)
    t_nabiz.start()

    # agy yanıtı (status alanlı tam JSON veya stream-json result) yazıp süreçten çıkmayabiliyor:
    # geçerli çıktıyı yakalar, 15 sn tolerans sonra süreci keser (#313).
    agy_bitti = threading.Event()
    agy_tampon: list = []
    nihai_sonuc = {}

    def _agy_satir(satir):
        agy_tampon.append(satir)
        satir_str = satir.strip()
        if not satir_str:
            return
        try:
            ev = json.loads(satir_str, strict=False)
        except (ValueError, TypeError):
            # Tek büyük bir JSON yanıtıysa veya parçalı geliyorsa geriye dönük uyumluluk
            if not agy_bitti.is_set() and satir.rstrip().endswith("}"):
                try:
                    d = json.loads("".join(agy_tampon), strict=False)
                    if isinstance(d, dict) and ("status" in d or "response" in d):
                        nihai_sonuc["data"] = d
                        threading.Timer(AGY_CIKIS_TOLERANSI, agy_bitti.set).start()
                except (ValueError, TypeError):
                    pass
            return

        if not isinstance(ev, dict):
            return

        # Tek satırda doğrudan eski formatta JSON döndüyse (stream-json olmayan durumlar)
        if "status" in ev and ("response" in ev or "error" in ev):
            nihai_sonuc["data"] = ev
            threading.Timer(AGY_CIKIS_TOLERANSI, agy_bitti.set).start()
            return

        olay = ev.get("event")
        if olay == "step_update":
            su = ev.get("step_update") or {}
            stype = su.get("step_type")
            state = su.get("state")
            tname = su.get("tool_name") or ""
            tinfo = su.get("tool_info") or {}

            if stype == "tool":
                params = tinfo.get("parameters") or {}
                if state == "ACTIVE":
                    ozet = ""
                    if tname == "run_command":
                        cmd_val = params.get("CommandLine") or params.get("command") or ""
                        ozet = f"⚡ {cmd_val}"
                        _canli_yaz(f"⚙ [KOMUT] {cmd_val}")
                    elif tname in ("read_file", "view_file"):
                        p_val = params.get("Path") or params.get("file_path") or ""
                        ozet = f"📖 {p_val}"
                        _canli_yaz(f"📖 [OKU] {p_val}")
                    elif tname in ("write_file", "write_to_file"):
                        p_val = params.get("Path") or params.get("file_path") or ""
                        ozet = f"✏️ {p_val}"
                        _canli_yaz(f"✏️ [YAZ] {p_val}")
                    elif tname in ("edit_file", "replace_file_content", "sed_file", "multi_replace_file_content"):
                        p_val = params.get("Path") or params.get("file_path") or ""
                        ozet = f"📝 {p_val}"
                        _canli_yaz(f"📝 [DÜZENLE] {p_val}")
                    elif tname in ("grep_search", "find_by_name"):
                        pat = params.get("pattern") or params.get("query") or ""
                        ozet = f"🔍 {tname}: {pat}"
                        _canli_yaz(f"🔍 [{tname}] {pat}")
                    else:
                        param_json = json.dumps(params, ensure_ascii=False)
                        ozet = f"{tname}: {param_json[:140]}"
                        _canli_yaz(f"⚙ [{tname}] {param_json[:140]}")

                    _arac_olayi_kaydet(tname, ozet)

                elif state == "DONE":
                    out_val = tinfo.get("output")
                    if out_val:
                        out_str = str(out_val).strip()
                        ilk = out_str.splitlines()[0] if out_str else ""
                        if len(ilk) > 160:
                            ilk = ilk[:160] + "..."
                        _canli_yaz(f"  ✓ {tname or 'araç'} bitti: {ilk}")
                    else:
                        _canli_yaz(f"  ✓ {tname or 'araç'} bitti")
                elif state == "ERROR":
                    err_val = tinfo.get("error") or "bilinmeyen hata"
                    _canli_yaz(f"  ❌ {tname or 'araç'} hata: {str(err_val)[:200]}")

            elif stype == "agent_response":
                delta = su.get("text_delta")
                if delta and delta.strip():
                    _canli_yaz(delta.strip())

        elif olay == "result":
            res = ev.get("result") or {}
            nihai_sonuc["data"] = res
            threading.Timer(AGY_CIKIS_TOLERANSI, agy_bitti.set).start()

    try:
        rc, out, err = _run_cli(cmd, run_cwd, AGY_TIMEOUT + 60, "agy", on_stdout_line=_agy_satir, kesme=agy_bitti)
    finally:
        izle_dur.set()
        t_nabiz.join(timeout=1)

    if rc != 0 and (agy_bitti.is_set() or "root agent idle" in (err or "")) and (nihai_sonuc.get("data") or (out or "").strip()):
        print(f"      [agy] yanıt tamamlandı veya idle kesildi; çıktı kurtarılıyor.", file=sys.stderr)
        rc = 0
    if rc != 0:
        raw_detail = (err or out or "").strip()
        try:
            if _modeller_mod().gecersiz_model_hatasi_mi(raw_detail):
                raise _gecersiz_model_hatasi_uret("agy", model, raw_detail, effort=effort, exe=exe)
        except InvalidModelError:
            raise
        except Exception:
            pass
        detail = raw_detail[:500]
        raise RuntimeError(f"agy hata koduyla çıktı ({rc}): {detail}")

    data = nihai_sonuc.get("data")
    if not data:
        tum_cikti = (out or "".join(agy_tampon)).strip()
        for satir in reversed(tum_cikti.splitlines()):
            s = satir.strip()
            if not s:
                continue
            try:
                ev = json.loads(s, strict=False)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(ev, dict):
                if ev.get("event") == "result" and isinstance(ev.get("result"), dict):
                    data = ev["result"]
                    break
                if "response" in ev or "status" in ev:
                    data = ev
                    break
    if not data:
        try:
            data = json.loads((out or "").strip(), strict=False)
        except json.JSONDecodeError:
            data = _json_kurtar(out or "".join(agy_tampon))

    if not isinstance(data, dict):
        raise RuntimeError(f"agy JSON döndürmedi: {(out or '').strip()[:300]}"
                           f" ...son: {(out or '').strip()[-150:]}")

    text = (data.get("response") or "").strip()
    status = (data.get("status") or "").upper()
    if not text:
        err = data.get("error") or f"durum {status or 'bilinmiyor'}"
        raise RuntimeError(f"agy hata bildirdi (metin üretilmedi): {str(err)[:300]}")
    _canli_yaz(f"\n────────────────────────────────────────────────────────────\n✓ [AGY TAMAMLANDI]\n{text}")
    return CliResult(
        text=text,
        stop_reason="end_turn",
        cost=0.0,
        usage=data.get("usage") or {},
    )


def _html_gecerli(metin: str) -> bool:
    """HTML hedefi için asgari doğrulama: gerçek bir HTML etiketi içermeli (JSON/düz metin değil)."""
    t = (metin or "").lstrip()
    return bool(re.search(r"<(!doctype\s+html|html|body|main|div|section|svg)\b", t[:4000], re.I)) and not t.startswith(("{", "["))


def _call_devin(system_prompt: str, user_prompt: str, effort: str, model: str,
                tools: list | None = None) -> CliResult:
    """Devin CLI'yi print (etkileşimsiz) kipinde çalıştırır.

    1. devin'de ayrı bir system-prompt kanalı olmadığından rol tanımı kullanıcı
       mesajının başına etiketle eklenir (agy ile aynı sözleşme).
    2. Rol araç (tools) istiyorsa STUDIO_DEVIN_PERMISSION_MODE ile araç
       kullanımına izin verilir ve çalışma dizini proje kökü (ROOT) olur.
       Saf metin üreteçleri SCRATCH_DIR'de çalışır.
    3. STUDIO_DEVIN_CLOUD=1 ise oturum Devin Cloud VM'inde yürütülür.
    4. devin -p kullanım istatistiği döndürmez; usage boş bırakılır.
    """
    exe = find_exe("devin")
    if not exe:
        sys.exit("[HATA] 'devin' bulunamadı. Lütfen Devin CLI'nın kurulu olduğundan "
                 "emin olun (~/.local/bin/devin veya Devin Desktop).")

    merged = (
        f"<rol_tanimi>\n{system_prompt}\n</rol_tanimi>\n\n"
        f"Yukarıdaki rol tanımına göre davran.\n\n{user_prompt}"
    ).replace("\x00", "")
    cmd = [exe, "-p", merged, "--respect-workspace-trust", "false"]
    if DEVIN_CLOUD:
        cmd += ["--cloud"]
    if model:
        cmd += ["--model", model]
    # devin etkileşimsiz kipte onay isteyemez; araçsız rollerde bile CLI kendi
    # araçlarını deneyebilir → mod koşulsuz geçilir, yoksa çağrı boş döner.
    cmd += ["--permission-mode", DEVIN_PERMISSION_MODE]

    # devin -p ara çıktı üretmez ve --export -p modunda dosyayı ancak çağrı
    # sonunda yazar (tek tur). Canlı akış için devin CLI'nin anlık mesaj
    # düğümlerini tuttuğu sessions.db sorgulanır: bu çağrının oturumu
    # working_directory + created_at ile bulunur, message_nodes node_id
    # sırasıyla okunup current.out'a render edilir.
    sess_db = Path.home() / ".local/share/devin/cli/sessions.db"
    run_cwd = ROOT if tools else SCRATCH_DIR
    live = TRACE_DIR / "current.out"
    try:
        live.write_text("", encoding="utf-8")
    except OSError:
        pass
    izle_dur = threading.Event()
    # Asılı kalma tespiti: model "stop" ile bitirdikten sonra CLI'nin
    # gönderdiği otomatik "continue" isteği API'de takılırsa süreç sonsuza
    # dek yaşayabilir. Son tamamlanmış asistan mesajını saklayıp
    # DEVIN_STALL saniyedir yeni düğüm gelmiyorsa çağrıyı keseriz.
    asil = threading.Event()
    kurtarilan = {"text": ""}

    def _devin_izle():
        baslangic = int(time.time())
        oturum = None
        onceki = [None]
        # Aynı message_id birden fazla düğüm olarak kaydedilir (kısmi → tam);
        # kimliğe göre tutup yenisiyle ezeceğiz — sıra ilk görülme sırası.
        mesajlar = {}
        son_metin = [""]
        son_node = [0]
        son_degisim = [time.time()]
        son_asistan = {"text": "", "stop": False}
        while not izle_dur.is_set():
            try:
                if sess_db.exists():
                    conn = sqlite3.connect(
                        f"file:{sess_db}?mode=ro", uri=True, timeout=1)
                    try:
                        if onceki[0] is None:
                            # Çağrı başındaki mevcut oturumlar: aynı dizindeki başka bir çağrının
                            # (örn. brief görüşmesi) oturumu bu çağrıya yanlışlıkla bağlanmasın.
                            onceki[0] = {r[0] for r in conn.execute(
                                "SELECT id FROM sessions WHERE working_directory=?",
                                (str(run_cwd),)).fetchall()}
                        if oturum is None:
                            for oid, in conn.execute(
                                    "SELECT id FROM sessions WHERE"
                                    " working_directory=? AND created_at>=?"
                                    " ORDER BY created_at ASC",
                                    (str(run_cwd), baslangic - 2)).fetchall():
                                if oid not in onceki[0]:
                                    oturum = oid
                                    break
                        if oturum:
                            dugumler = conn.execute(
                                "SELECT node_id, chat_message FROM"
                                " message_nodes WHERE session_id=?"
                                " ORDER BY node_id",
                                (oturum,)).fetchall()
                            if dugumler and dugumler[-1][0] > son_node[0]:
                                son_node[0] = dugumler[-1][0]
                                son_degisim[0] = time.time()
                            for dugum_id, mesaj in dugumler:
                                try:
                                    m = json.loads(mesaj)
                                except (ValueError, TypeError):
                                    continue
                                rol = m.get("role")
                                satirlar = []
                                if rol == "assistant":
                                    icerik = (m.get("content") or "").strip()
                                    if icerik:
                                        satirlar.append(icerik)
                                        meta_ = m.get("metadata") or {}
                                        son_asistan["text"] = icerik
                                        son_asistan["stop"] = (
                                            meta_.get("finish_reason")
                                            == "stop")
                                    for tc in m.get("tool_calls") or []:
                                        ad = tc.get("name", "?")
                                        arg = json.dumps(
                                            tc.get("arguments") or {},
                                            ensure_ascii=False)[:200]
                                        satirlar.append(f"⚙ {ad} {arg}")
                                elif rol == "tool":
                                    oz = (m.get("content") or "").strip()
                                    satirlar.append(f"↩ {oz[:200]}")
                                if satirlar:
                                    mesajlar[m.get("message_id") or
                                             len(mesajlar)] = satirlar
                            if mesajlar:
                                duz = [s for l in mesajlar.values()
                                       for s in l]
                                metin = "\n".join(duz)[-12000:]
                                # Değişiklik yoksa yazma — dosyanın mtime'ı
                                # "son aktivite" göstergesi olarak kullanılıyor.
                                if metin != son_metin[0]:
                                    son_metin[0] = metin
                                    live.write_text(
                                        metin, encoding="utf-8")
                    finally:
                        conn.close()
            except (OSError, sqlite3.Error):
                pass
            # Model "stop" ile bitirmiş ama süreç hâlâ dönmediyse ve
            # DEVIN_STALL süredir yeni düğüm yoksa istek asılı demektir —
            # son tamamlanmış mesajı kurtarıp süreci kestir.
            if (son_asistan["stop"] and son_asistan["text"]
                    and time.time() - son_degisim[0] > DEVIN_STALL):
                kurtarilan["text"] = son_asistan["text"]
                asil.set()
                break
            izle_dur.wait(2.0)

    izleyici = threading.Thread(target=_devin_izle, daemon=True)
    izleyici.start()

    try:
        rc, out, err = _run_cli(cmd, run_cwd, DEVIN_TIMEOUT + 60, "devin",
                                kesme=asil)
    finally:
        izle_dur.set()

    # Asılı kalma kurtarması: süreç kesildi ama son tamamlanmış mesaj
    # sessions.db'den alındı — stdout boş geleceği için onu kullan.
    if asil.is_set():
        text = (kurtarilan["text"] or "").strip()
        if not text:
            raise CliStalledError(
                f"devin {DEVIN_STALL}s boyunca yeni çıktı üretmedi ve "
                "kurtarılacak tamamlanmış mesaj bulunamadı.")
        print(f"  [~] devin yanıtı {DEVIN_STALL}s asılı kaldı; tamamlanmış "
              "son asistan mesajı sessions.db'den kurtarıldı.",
              file=sys.stderr)
        (TRACE_DIR / "current.out").write_text(text, encoding="utf-8")
        return CliResult(text=text, stop_reason="stall_recovered",
                         cost=0.0, usage={})

    if rc != 0:
        raw_detail = (err or out or "").strip()
        try:
            if _modeller_mod().gecersiz_model_hatasi_mi(raw_detail):
                raise _gecersiz_model_hatasi_uret("devin", model, raw_detail, effort=effort, exe=exe)
        except InvalidModelError:
            raise
        except Exception:
            pass
        detail = raw_detail[:500]
        raise RuntimeError(f"devin hata koduyla çıktı ({rc}): {detail}")

    text = (out or "").strip()
    if not text:
        detail = (err or "").strip()[:300]
        raise RuntimeError(f"devin metin üretmedi: {detail or 'boş çıktı'}")
    (TRACE_DIR / "current.out").write_text(text, encoding="utf-8")
    return CliResult(text=text, stop_reason="end_turn", cost=0.0, usage={})


def _call_claude(system_prompt: str, user_prompt: str, effort: str, model: str,
                 tools: list | None = None) -> CliResult:
    """Claude Code CLI'yi print (etkileşimsiz) kipinde çalıştırır.

    1. `claude -p --output-format json` stdin'den kullanıcı promptunu okur;
       rol tanımı `--system-prompt` ile geçilir.
    2. Rol araçları org_chart'ta zaten Claude Code adlarıyla yazılıdır
       (Read, Glob, Grep, Bash(x:*), WebSearch...) → doğrudan --allowedTools.
    3. Araçsız roller SCRATCH_DIR'de çalışır; araçlılar ROOT'ta.
    4. JSON çıktısı usage + total_cost_usd içerir.
    """
    exe = find_exe("claude")
    if not exe:
        raise RuntimeError("'claude' bulunamadı. Claude Code CLI kurulu olmalı "
                           "(npm i -g @anthropic-ai/claude-code).")

    # stream-json + verbose: ajanın assistant/tool olayları satır satır akar;
    # her satır Canlı Çıktı'ya (current.out) akıtılır ki panelde çağrı boyunca
    # "çıktı yok" yerine ajanın ne yaptığı görünsün.
    live = TRACE_DIR / "current.out"
    try:
        live.write_text("", encoding="utf-8")
    except OSError:
        pass
    canli_kilit = threading.Lock()
    arac_sayac = [0]

    def _arac_olayi_kaydet(ad: str, ozet: str):
        """Ajanın araç çağrısını kalıcı etkinliğe (audit_log) yazar (v2 gözlem, #259); çağrı başına en çok 400."""
        if arac_sayac[0] >= 400:
            return
        arac_sayac[0] += 1
        try:
            sys.path.insert(0, str(ROOT / "scripts"))
            import gozlem as GO
            cur = json.loads((TRACE_DIR / "current.json").read_text(encoding="utf-8") or "{}")
            GO.arac_olayi(ad, ozet, cur.get("task"), cur.get("role"))
        except Exception:
            pass

    def _canli_yaz(satir: str):
        try:
            with canli_kilit, live.open("a", encoding="utf-8") as f:
                f.write(satir.rstrip() + "\n")
        except OSError:
            pass

    def _canli_satir(ham: str):
        try:
            ev = json.loads(ham)
        except (json.JSONDecodeError, ValueError):
            return
        tur = ev.get("type")
        if tur == "assistant":
            for b in (ev.get("message", {}).get("content") or []):
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and (b.get("text") or "").strip():
                    _canli_yaz(b["text"])
                elif b.get("type") == "tool_use":
                    ozet = json.dumps(b.get("input") or {}, ensure_ascii=False)
                    _canli_yaz(f"⚙ {b.get('name', '?')} {ozet[:140]}")
                    _arac_olayi_kaydet(b.get("name", "?"), ozet)
        elif tur == "user":
            for b in (ev.get("message", {}).get("content") or []):
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    c = b.get("content")
                    s = c if isinstance(c, str) else json.dumps(
                        c, ensure_ascii=False)
                    _canli_yaz(f"  ↩ {str(s).strip()[:200]}")

    cmd = [exe, "-p", "--output-format", "stream-json", "--verbose"]
    if model:
        cmd += ["--model", model]
    if system_prompt:
        cmd += ["--system-prompt", system_prompt.replace("\x00", "")]
    for t in tools or []:
        if t.startswith("!"):                       # '!' öneki: yasak araç/komut (--disallowedTools, izne baskın) — issue #247
            cmd += ["--disallowedTools", t[1:]]
        else:
            cmd += ["--allowedTools", t]
    if tools:
        # Referans (kaynak) proje ajan çalışma dizininin dışındaysa okunamıyordu
        # ('dizin erişimi reddedildi' → yer tutucu üretiliyordu).
        for d in kaynak_dizinleri():
            cmd += ["--add-dir", d]

    run_cwd = ROOT if tools else SCRATCH_DIR
    rc, out, err = _run_cli(cmd, run_cwd, CLAUDE_TIMEOUT + 60, "claude",
                            stdin_text=user_prompt,
                            on_stdout_line=_canli_satir)

    if rc != 0:
        detail = (err or out or "").strip()[:500]
        raise RuntimeError(f"claude hata koduyla çıktı ({rc}): {detail}")

    # NDJSON akışının son 'result' olayı nihai yanıtı taşır; akış yoksa/
    # bozuksa eski tek-JSON formatına geri düşülür.
    data = None
    for satir in reversed((out or "").strip().splitlines()):
        try:
            ev = json.loads(satir.strip(), strict=False)
        except json.JSONDecodeError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "result":
            data = ev
            break
    if data is None:
        try:
            data = json.loads((out or "").strip(), strict=False)
        except json.JSONDecodeError:
            data = _json_kurtar(out)
    if not isinstance(data, dict):
        raise RuntimeError(f"claude JSON döndürmedi: {(out or '').strip()[:300]}"
                           f" ...son: {(out or '').strip()[-150:]}")
    if data.get("is_error"):
        detail = str(data.get("result") or data.get("subtype") or "")
        raise RuntimeError(f"claude hata bildirdi: {detail[:300]}")

    text = (data.get("result") or "").strip()
    if not text:
        raise RuntimeError("claude metin üretmedi (boş sonuç).")
    (TRACE_DIR / "current.out").write_text(text, encoding="utf-8")
    return CliResult(text=text, stop_reason="end_turn",
                     cost=float(data.get("total_cost_usd") or 0.0),
                     usage=data.get("usage") or {})


# Kota/limit ve geçici ağ hatalarında ölmek yerine bekle-ve-devam et.
LIMIT_PATTERNS = (
    "usage limit", "rate limit", "quota", "resets at", "too many requests",
    "429", "limit reached", "kota", "try again later", "overloaded",
    "ayrıntı yok", "api_status=5", "api_status=429", "error_during_execution",
    "agent execution terminated due to error", "terminated due to error",
    "status\": \"error\"", "status\":\"error\"", "hata koduyla çıktı (1)",
    "internal error", "temporarily unavailable", "connection reset",
    "unavailable", "503", "no capacity available", "capacity", "resource exhausted",
    "service unavailable", "model overloaded",
    # --- süreç dışarıdan öldürüldü/kesildi (yeniden başlatma, SIGKILL): görev ölmesin, yeniden denensin (#311) ---
    "hata koduyla çıktı (-9)", "hata koduyla çıktı (-15)", "hata koduyla çıktı (-6)", "error: interrupted", "sigkill", "killed: 9",
    # --- geçici ağ / taşıma katmanı hataları (anlık kopmalar görevi öldürmesin) ---
    "broken pipe", "protocol version", "tls:", "tls handshake", "remote error",
    "unexpected eof", " eof", "eof,", "eof)", "connection refused",
    "connection aborted", "connection timed out", "i/o timeout", "dial tcp",
    "no route to host", "network is unreachable", "deadline exceeded",
    "context deadline", "socket hang", "bad gateway", "502", "504",
    "gateway timeout", "econnreset", "econnrefused", "etimedout", "eai_again",
    "enotfound", "request failed", "streamgeneratecontent",
    "yanıt vermedi", "empty reply", "server disconnected",
    # --- boş sonuç (izin reddi döngüsü / tur tükenmesi): ölümcül değil,
    # taze oturumla yeniden denenmeli ---
    "metin üretmedi", "boş sonuç", "boş metin",
)
MAX_WAIT = int(os.getenv("STUDIO_MAX_WAIT", "18000"))   # varsayılan 5 saat
WAIT_STEP = 20



def is_limit_error(msg: str) -> bool:
    low = msg.lower()
    # Model seçim / parametre hataları kota hatası değildir; kota beklemesine sokulmamalı:
    if any(k in low for k in (
        "not recognized as a known model", "invalid model selection", "unknown model",
        "model not found", "unsupported model", "no longer supported", "deprecated model",
        "artık mevcut değil",
    )):
        return False
    return any(pat in low for pat in LIMIT_PATTERNS)


KOTA_SIFIRLANMA_AZAMI_SAAT = float(os.getenv("STUDIO_KOTA_SIFIRLANMA_AZAMI_SAAT", "192"))      # sağlayıcı sıfırlanma saati verirse en fazla bu kadar beklenir (haftalık pencere)
_SIFIRLANMA_BEKLENEN: set = set()


def _sifirlanmaya_kadar_bekle(reason: str, backend: str, task_id: str) -> bool:
    """Sağlayıcı kalan kullanımı %0 bildiriyorsa sıfırlanma saatine (+60 sn) kadar bekler; panelde nedeni gösterir (#297).
    Beklediyse True. Bilgi yok/zaman geçmiş/aynı hedefi zaten beklediysek False → eski (aralıklı yeniden deneme) davranış."""
    if backend not in ("agy", "claude"):
        return False
    try:
        import kullanim as KU
        hedef, tukenmis = KU.limit_bilgisi(backend, AGY_MODEL if backend == "agy" else CLAUDE_MODEL)
    except Exception as e:                                             # noqa: BLE001
        print(f"      [kota] kullanım bilgisi alınamadı: {e}", file=sys.stderr)
        return False
    if hedef is None:
        return False
    from datetime import datetime as _dt
    simdi = _dt.now(hedef.tzinfo)
    bekle_sn = (hedef - simdi).total_seconds() + 60
    anahtar = (backend, hedef.isoformat())
    if bekle_sn <= 0 or anahtar in _SIFIRLANMA_BEKLENEN or bekle_sn > KOTA_SIFIRLANMA_AZAMI_SAAT * 3600:
        return False
    _SIFIRLANMA_BEKLENEN.add(anahtar)
    yerel = hedef.astimezone().strftime("%d.%m %H:%M")
    ayrinti = ", ".join(f"{r.get('grup')} {r.get('pencere')}" for r in tukenmis)
    print(f"  [⏸ KOTA SIFIRLANMASI BEKLENİYOR] {backend}: {ayrinti} %0; {yerel}'de sıfırlanınca sürecek ({int(bekle_sn // 60)} dk).", file=sys.stderr)
    B.request("limit_bekliyor", json.dumps({"backend": backend, "pencereler": ayrinti, "sifirlanma": yerel, "gorev": task_id}, ensure_ascii=False), kaynak="engine")
    B.audit("engine", "kota_sifirlanma_bekleniyor", gorev_id=task_id or None, detay={"backend": backend, "pencereler": ayrinti, "sifirlanma": yerel})
    bitis = time.time() + bekle_sn
    try:
        while time.time() < bitis:
            if B.is_set("stop"):
                raise RuntimeError("Kota sıfırlanması beklenirken durdurma isteği alındı.")
            if B.is_set("force") or B.is_set("goto") or B.value_of("skip"):
                raise CallAborted("Kota beklemesi sırasında kontrol isteği alındı.")
            if task_id:
                try:
                    ov = B.motor_override(task_id)
                    if ov.get("backend") and ov["backend"] != backend:
                        B.motor_oneri_temizle()
                        raise CallAborted(f"Motor değişimi: {backend} → {ov['backend']} ({ov['hedef']} override)")
                except RuntimeError:
                    pass
            time.sleep(min(15, max(1.0, bitis - time.time())))
    finally:
        B.clear("limit_bekliyor")
    print("  [✓] Kota sıfırlanma zamanı geldi; görev yeniden deneniyor.", file=sys.stderr)
    return True


def wait_for_quota(reason: str, waited: int, backend: str = "",
                   task_id: str = "") -> int:
    """Limit hatasında bekler. Bekleme sırasında durdurma ve motor
    değişikliği isteklerine saygı duyar — görevin override backend'i
    beklenenden farklıysa çağrı kesilir, görev kuyruğa dönüp yeni
    motorla yeniden alınır. Sağlayıcı sıfırlanma saatini bildiriyorsa
    (agy/claude /usage) o saate kadar beklenir (#297)."""
    if _sifirlanmaya_kadar_bekle(reason, backend, task_id):
        return waited
    if waited >= MAX_WAIT:
        raise RuntimeError(
            f"Kota limiti {MAX_WAIT // 3600} saattir açılmadı, vazgeçiliyor. Son hata: {reason}"
        )
    remaining = MAX_WAIT - waited
    step = min(WAIT_STEP, remaining)
    print(f"  [~] Kota/limit hatası. {step}s beklenip tekrar denenecek "
          f"(toplam beklenen {waited // 60}dk, üst sınır {MAX_WAIT // 3600}sa).",
          file=sys.stderr)
    print(f"      {reason[:160]}", file=sys.stderr)

    slept = 0
    while slept < step:
        if B.is_set("stop"):
            raise RuntimeError("Beklerken durdurma isteği alındı.")
        if B.is_set("force") or B.is_set("goto") or B.value_of("skip"):
            raise CallAborted("Kota beklemesi sırasında kontrol isteği alındı.")
        if task_id and backend:
            try:
                ov = B.motor_override(task_id)
                if ov.get("backend") and ov["backend"] != backend:
                    B.motor_oneri_temizle()
                    raise CallAborted(
                        f"Motor değişimi: {backend} → {ov['backend']} "
                        f"({ov['hedef']} override)")
            except RuntimeError:
                pass  # sqlite kilitlenmesi vb. — bir sonraki turda tekrar bakılır
        time.sleep(min(10, step - slept))
        slept += 10
    return waited + step


# Kota beklemesi bu süreyi aşınca ctl/web'de alternatif motor önerilir.
MOTOR_ONERI_ESIK = int(os.getenv("STUDIO_MOTOR_ONERI_ESIK", "120"))


def _motor_alternatifler(current: str) -> list[str]:
    """Kurulu CLI'si bulunan diğer backend'ler (öneri için)."""
    return [b for b in VALID_BACKENDS if b != current and find_exe(b)]


def _model_secimi_bekle(err: InvalidModelError, task_id: str = "") -> tuple[str, str] | None:
    """Silinmiş/geçersiz modelde kullanıcının Web Panel veya CLI'dan yeni model seçmesini bekler (#392).

    Kullanıcı yeni model/motor seçerse `(yeni_backend, yeni_model)` döner;
    süre dolarsa None döner; durdurma/atlama gelirse RuntimeError/CallAborted yükseltir.
    """
    bekle_sn = MODEL_SECIM_BEKLE
    if bekle_sn <= 0:
        return None
    onerilen = err.oneriler[0]["id"] if err.oneriler else ""
    bilgi = {
        "backend": err.backend,
        "model": err.model,
        "gorev": task_id,
        "onerilen": onerilen,
        "oneriler": err.oneriler[:6],
    }
    B.request("model_secimi_bekliyor", json.dumps(bilgi, ensure_ascii=False), kaynak="engine")
    print(f"  [⏸ MODEL SEÇİMİ BEKLENİYOR] {err.backend} modeli '{err.model}' artık mevcut değil.", file=sys.stderr)
    if onerilen:
        print(f"      Önerilen: {', '.join(m['id'] for m in err.oneriler[:4])}", file=sys.stderr)
        print(f"      Seçmek için Web Panel üst uyarı bandı veya: ./basla.sh --model {onerilen} {err.backend}", file=sys.stderr)

    bitis = time.time() + bekle_sn
    try:
        while time.time() < bitis:
            if B.is_set("stop"):
                raise RuntimeError("Model seçimi beklenirken durdurma isteği alındı.")
            if B.is_set("force") or B.is_set("goto") or B.value_of("skip"):
                raise CallAborted("Model seçimi beklemesi sırasında kontrol isteği alındı.")
            # 1) Görev/sprint özel override değişti mi?
            if task_id:
                try:
                    ov = B.motor_override(task_id)
                    yeni_b = (ov.get("backend") or err.backend).lower()
                    yeni_m = (ov.get("model") or "").strip()
                    if yeni_b != err.backend or (yeni_m and yeni_m.lower() != (err.model or "").lower()):
                        B.motor_oneri_temizle()
                        print(f"  [✓] Yeni motor/model seçildi ({ov.get('hedef')}): {yeni_b}/{yeni_m or 'varsayılan'}", file=sys.stderr)
                        return yeni_b, yeni_m
                except Exception:
                    pass
            # 2) Proje geneli backend varsayılanı değişti mi?
            try:
                yeni_vars = B.varsayilan_model_al(err.backend)
                if yeni_vars and yeni_vars.lower() != (err.model or "").lower():
                    B.motor_oneri_temizle()
                    print(f"  [✓] Yeni varsayılan model seçildi: {err.backend}/{yeni_vars}", file=sys.stderr)
                    return err.backend, yeni_vars
                genel = B.motor_override_hedef("GENEL")
                if genel.get("backend") and genel["backend"] != err.backend:
                    B.motor_oneri_temizle()
                    yeni_b = genel["backend"]
                    yeni_m = genel.get("model") or ""
                    print(f"  [✓] Genel motor değiştirildi: {yeni_b}/{yeni_m or 'varsayılan'}", file=sys.stderr)
                    return yeni_b, yeni_m
            except Exception:
                pass
            time.sleep(min(3.0, max(0.5, bitis - time.time())))
    finally:
        B.clear("model_secimi_bekliyor")
    return None


def query_claude(system_prompt: str, user_prompt: str,
                 backend: str, model: str, base_effort: str,
                 trace_meta: dict, tools: list | None = None,
                 model_bekle: bool = False) -> str:
    """Seçilen backend (agy / devin / claude) üzerinden modeli çalıştırıp yanıtı döndürür."""
    meta = dict(trace_meta, effort=base_effort, started_at=time.time(),
                prompt_chars=len(system_prompt) + len(user_prompt))
    trace_begin(meta)
    t0 = time.time()

    waited = 0
    stall_deneme = 0
    zaman_asimi = 0
    try:
        while True:
            try:
                # Ön doğrulama: ayarlı model sağlayıcı listesinden silinmişse çağrı öncesi yakala (#392)
                if backend in ("agy", "devin") and model:
                    try:
                        MOD = _modeller_mod()
                        dogr = MOD.model_dogrula(
                            backend, model, kok=ROOT, zorla=False, exe=find_exe(backend),
                            effort=base_effort, only_gemini=(ONLY_GEMINI and backend == "agy"),
                        )
                        if not dogr.get("gecerli"):
                            raise _gecersiz_model_hatasi_uret(
                                backend, model, dogr.get("neden") or "",
                                effort=base_effort, exe=find_exe(backend),
                            )
                        if (dogr.get("cozumlenen") and not dogr.get("bilinmiyor")
                                and dogr["cozumlenen"] != model):
                            model = dogr["cozumlenen"]
                            meta["model"] = model
                    except InvalidModelError:
                        raise
                    except Exception:
                        pass

                if backend == "devin":
                    res = _call_devin(system_prompt, user_prompt, base_effort, model, tools)
                elif backend == "claude":
                    res = _call_claude(system_prompt, user_prompt, base_effort, model, tools)
                else:
                    res = _call_agy(system_prompt, user_prompt, base_effort, model, tools)
                text = res.text
                u = res.usage
                in_t = u.get("input_tokens", 0)
                out_t = u.get("output_tokens", 0)
                th_t = u.get("thinking_tokens", 0)
                print(f"      ({backend}: {in_t} girdi / {out_t} çıktı / {th_t} düşünce token)")
                B.motor_oneri_temizle()
                break
            except CallAborted:
                (TRACE_DIR / "current.json").write_text("{}", encoding="utf-8")
                raise
            except InvalidModelError as e:
                hedef_id = meta.get("task") or meta.get("sprint") or ""
                B.motor_oneri_yaz(
                    backend, model, hedef_id, str(e), _motor_alternatifler(backend),
                    tur="gecersiz_model", oneriler=e.oneriler, mevcut_modeller=e.mevcut_modeller,
                )
                B.audit("engine", "model_gecersiz", gorev_id=meta.get("task") or None,
                        detay={"backend": backend, "model": model,
                               "oneriler": [m["id"] for m in e.oneriler[:5]]})
                if (MODEL_OTOMATIK_GECIS or os.getenv("STUDIO_MODEL_OTOMATIK_GECIS") == "1") and e.oneriler:
                    yeni_m = e.oneriler[0]["id"]
                    print(f"  [!] '{model}' artık {backend} listesinde yok; otomatik olarak '{yeni_m}' seçildi.",
                          file=sys.stderr)
                    model = yeni_m
                    meta["model"] = model
                    B.motor_oneri_temizle()
                    trace_begin(meta)
                    continue
                if model_bekle and MODEL_SECIM_BEKLE > 0:
                    secim = _model_secimi_bekle(e, meta.get("task") or "")
                    if secim is not None:
                        backend, model = secim
                        meta["backend"] = backend
                        meta["model"] = model
                        trace_begin(meta)
                        continue
                raise
            except CliStalledError as e:
                # Asılı çağrıyı sınırlı sayıda yeniden dene; tükenince
                # alternatif motor öner + hatayı yukarı bırak (kısır döngü yok).
                stall_deneme += 1
                if stall_deneme > CALL_RETRY:
                    B.motor_oneri_yaz(backend, model,
                                      meta.get("task") or meta.get("sprint") or "",
                                      str(e), _motor_alternatifler(backend))
                    raise
                print(f"  [~] {e} — çağrı yeniden deneniyor "
                      f"({stall_deneme}/{CALL_RETRY}).", file=sys.stderr)
                time.sleep(10)
            except RuntimeError as e:
                if not is_limit_error(str(e)):
                    raise
                if "içinde yanıt vermedi" in str(e):                       # zaman aşımı kota değildir: sınırlı yeniden dene, sonra motor öner ve hata ver (#313)
                    zaman_asimi += 1
                    if zaman_asimi > CALL_RETRY:
                        B.motor_oneri_yaz(backend, model, meta.get("task") or meta.get("sprint") or "", str(e), _motor_alternatifler(backend))
                        raise
                waited = wait_for_quota(str(e), waited, backend,
                                        meta.get("task") or "")
                if waited >= MOTOR_ONERI_ESIK:
                    B.motor_oneri_yaz(backend, model,
                                      meta.get("task") or meta.get("sprint") or "",
                                      str(e), _motor_alternatifler(backend))
    except RuntimeError as e:
        # Fatal hata: çağrının 'sona erdiğini' trace'e yaz ki kontrol ekranı
        # bayat started_at'ten sayan donuk bir sayaç göstermesin.
        trace_fail(meta, str(e), time.time() - t0)
        raise

    trace_end(meta, system_prompt, user_prompt, text,
              dict(u) if isinstance(u, dict) else {},
              getattr(res, "cost", 0.0),
              time.time() - t0)

    if not text:
        raise RuntimeError(f"{backend} boş metin döndürdü.")
    return text


query_model = query_claude


# -------------------------------------------------------------
# 3. GİRDİ TOPLAMA
# -------------------------------------------------------------
MAX_DIR_FILES = 30


IGNORE_INPUT_DIRS = {
    "node_modules", ".git", ".nuxt", ".stale", ".history",
    "dist", "build", ".dart_tool", "__pycache__", ".bin", "data"
}


def read_input(path_str: str) -> str:
    """Girdiyi okur. Dizinse içindeki tüm kaynak dosyaları etiketleyerek birleştirir."""
    p = resolve_path(path_str)

    if p.is_dir():
        files = []
        for f in sorted(p.rglob("*")):
            if not f.is_file() or f.name.startswith("."):
                continue
            if any(part in f.parts for part in IGNORE_INPUT_DIRS):
                continue
            files.append(f)

        if not files:
            raise FileNotFoundError(path_str)
        parts = []
        for f in files[:MAX_DIR_FILES]:
            try:
                size = f.stat().st_size
                # 50 KB'tan büyük dosyaları kırp; macOS execve ARG_MAX aşımını önle
                if size > 50_000:
                    raw = f.read_bytes()[:10_000]
                    if b"\x00" in raw:
                        continue
                    content = raw.decode("utf-8", errors="replace") + f"\n\n... [Büyük Veri/Statik Dosya: Toplam {size:,} bayt, ilk 10 KB gösterildi]"
                else:
                    raw = f.read_bytes()
                    if b"\x00" in raw:
                        continue  # İkili (binary) dosyaları atla
                    content = raw.decode("utf-8", errors="replace")
                rel = f.relative_to(ROOT)
                parts.append(f"### Dosya: {rel}\n```\n{content}\n```")
            except Exception:
                continue
        if len(files) > MAX_DIR_FILES:
            parts.append(f"_(+{len(files) - MAX_DIR_FILES} dosya daha var, gösterilmedi)_")
        return "\n\n".join(parts)

    if p.is_file():
        size = p.stat().st_size
        if size > 100_000:
            raw = p.read_bytes()[:20_000]
            if b"\x00" in raw:
                return ""
            return raw.decode("utf-8", errors="replace") + f"\n\n... [Büyük Dosya: Toplam {size:,} bayt, ilk 20 KB gösterildi]"
        raw = p.read_bytes()
        if b"\x00" in raw:
            return ""
        return raw.decode("utf-8", errors="replace")

    raise FileNotFoundError(path_str)


# scripts/kaynak_tarama.py ile üretilen deterministik tarama parçaları —
# var olduklarında design aşaması rollerinin girdilerine otomatik eklenir.
KAYNAK_TARAMA_GLOB = "kaynak_proje_*.md"
KAYNAK_TARAMA_NOTU = (
    "===== KAYNAK TARAMA NOTU =====\n"
    "Girdilerindeki kaynak_proje_*.md dokümanları hedef kaynak projenin "
    "deterministik (LLM'siz) taramasıdır ve OTORİTEDİR: içlerindeki route, "
    "guard, rol, menü ve feature-flag bilgisi tek doğruluk kaynağıdır. "
    "Taramayla çelişen varsayım üretme; taramada olmayan ekran/modül UYDURMA. "
    "Taramadaki her route/ekran için çıktında karşılık üret; bilinçli "
    "dışarıda bıraktığın varsa '> **BİLİNÇLİ DIŞARIDA:** <gerekçe>' ile "
    "işaretle."
)


def kaynak_dizinleri() -> list:
    """Ajanın OKUYABİLMESİ gereken referans (kaynak) proje dizinleri.

    Kaynaklar: STUDIO_KAYNAK_DIRS (os.pathsep ile ayrık), workspace/
    .kaynak_projeler.json ({"dizinler": [...]}) ve workspace/docs/
    kaynak_proje_*.md başlığındaki `/mutlak/yol` (kaynak_tarama.py çıktısı).
    Yalnızca var olan dizinler döner; claude CLI'ya --add-dir ile verilir.
    """
    adaylar = [x for x in os.environ.get("STUDIO_KAYNAK_DIRS", "").split(os.pathsep) if x]
    try:
        d = json.loads((WORKSPACE / ".kaynak_projeler.json").read_text(encoding="utf-8"))
        adaylar += list(d.get("dizinler", []))
    except (OSError, ValueError):
        pass
    for p in sorted(DOC_DIR.glob(KAYNAK_TARAMA_GLOB)):
        try:
            bas = p.read_text(encoding="utf-8")[:1200]
        except OSError:
            continue
        m = re.search(r"`(/[^`\s]+)`", bas)
        if m:
            adaylar.append(m.group(1))
    out = []
    for a in adaylar:
        try:
            yol = str(Path(a).expanduser().resolve())
        except OSError:
            continue
        if yol not in out and Path(yol).is_dir():
            out.append(yol)
    return out


_UAT_KARAR_RE = re.compile(
    r"(?im)^[\s>*_#-]*(?:KARAR|SONU[ÇC]|NİHAİ KARAR)\s*[:：]\s*[*_\s]*"
    r"(RED|KABUL|ONAY|GEÇT|GECT)")


def _sistem_talebi_kabul_kapat(MT, task: dict, karar: str | None) -> bool:
    """Sistemin kendi açtığı talepte ([UAT]/[RENDER]/[BUILD]/[KAYNAK]/[HİJYEN]) müşteri yoktur: UAT KABUL → COZULDU (#319). Kapattıysa True."""
    if karar != "KABUL" or not task.get("talep_id"):
        return False
    baslik = ((MT.getir(task["talep_id"]) or {}).get("baslik") or "")
    if not baslik.startswith(SISTEM_TALEP_ONEKLERI):
        return False
    MT.guncelle(task["talep_id"], durum="COZULDU", studio_notu=f"UAT KABUL ({task['id']}); sistemin kendi açtığı talep otomatik kapatıldı.")
    B.audit("engine", "sistem_talebi_kapandi", gorev_id=task["id"], detay={"talep": task["talep_id"], "karar": "KABUL"})
    print(f"   ✅ [SİSTEM TALEBİ] {task['talep_id']} UAT KABUL → COZULDU (müşteri onayı gerekmez).")
    return True


def uat_karari(rapor_yolu) -> str | None:
    """UAT raporunun kararı: 'RED' | 'KABUL' | None (okunamadı/bulunamadı).

    'KARAR: REDDEDİLDİ…' / 'Sonuç: KABUL EDİLDİ' gibi satırlara bakar;
    raporun ilk 120 satırındaki İLK karar satırı geçerlidir.
    """
    try:
        satirlar = Path(rapor_yolu).read_text(encoding="utf-8").splitlines()[:120]
    except OSError:
        return None
    m = _UAT_KARAR_RE.search("\n".join(satirlar).upper().replace("İ", "I"))
    if not m:
        return None
    if m.group(1).startswith("RED"):
        return "RED"
    # 'KABUL EDİLEMEZ / EDİLMEDİ' olumsuzları RED sayılır
    sonrasi = "\n".join(satirlar).upper().replace("İ", "I")[m.end():m.end() + 24]
    return "RED" if re.match(r"\s*(EDILEMEZ|EDILMEDI|EDILMEZ)", sonrasi) else "KABUL"


SISTEM_TALEP_ONEKLERI = ("[UAT]", "[RENDER]", "[BUILD]", "[KAYNAK]", "[HİJYEN]")      # sistemin kapı/denetimlerden kendi açtığı talepler (müşteri yok)
UAT_RED_LIMIT = 2  # bu kadar UAT reddinden sonra talep insana devredilir


def uat_red_sayisi(gecmis: list) -> int:
    """UAT reddi sayısı: yalnız son insan müdahalesinden (INSAN_GEREKLI ya da 'İnsan:' kaydı) SONRAKİ 'BEKLEMEDE' dönüşleri (#253)."""
    n = 0
    for g in gecmis or []:
        if g.get("durum") == "INSAN_GEREKLI" or str(g.get("eylem", "")).startswith("İnsan"):
            n = 0
        elif g.get("eylem") == "Durum güncellendi: BEKLEMEDE":
            n += 1
    return n


_UAT_BAYAT_RX = re.compile(r"önceki|devral|bu oturumda|çalıştırılamad|çalıştırılmad", re.I)
_UAT_KOTU_RX = re.compile(r"KALDI|BUG|BAŞARISIZ|FAIL", re.I)


def uat_red_gecerli(metin: str, kanit_yesil: bool | None) -> bool:
    """UAT ajanının REDDİ geçerli mi? Motor bu koşuda gerçek kanıtı topladı ve hepsi yeşilse, ret yalnız bu oturumda
    ÇALIŞTIRILMIŞ ve başarısız bir maddeye dayanabilir; 'önceki oturum/çalıştırılamadı' gerekçeleri ret sayılmaz (#253).
    kanit_yesil None (kanıt toplanamadı) veya False ise ajanın kararı geçerlidir."""
    if not kanit_yesil:
        return True
    for l in (metin or "").splitlines():
        if l.lstrip().startswith("|") and _UAT_KOTU_RX.search(l) and not _UAT_BAYAT_RX.search(l):
            return True
    return False


_UAT_KANIT: dict[str, bool | None] = {}


def uat_kaniti_topla(task: dict) -> str:
    """UAT görevinde ajan çalışmadan ÖNCE motor gerçek kanıtı toplar (uygulama testleri, render, canlı UAT betiği) ve ajana girdi verir;
    ajanın araç kısıtından/komut reddinden bağımsız. Sonuç _UAT_KANIT[görev] içinde: True hepsi yeşil, False en az biri kırmızı, None toplanamadı."""
    _UAT_KANIT[task["id"]] = None
    if not (task.get("talep_id") and "uat" in (task.get("role") or "").lower()):
        return ""
    bloklar, yesil = [], True
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        import onarim as ON
        ok, kanit = ON.testleri_kos(ROOT)
        bloklar.append(f"- Uygulama testleri: {'GEÇTİ' if ok else 'BAŞARISIZ'}" + (f"\n```\n{kanit[-1500:]}\n```" if kanit else ""))
        yesil &= ok
    except Exception as e:
        bloklar.append(f"- Uygulama testleri koşturulamadı: {e}")
        yesil = None
    for ad, betik in (("Render kapısı", "render_kapisi.mjs"), ("Canlı UAT betiği", "uat_live_audit.mjs")):
        yol = resolve_script(betik)
        if not yol.exists() or not shutil.which("node"):
            continue
        try:
            r = subprocess.run(["node", str(yol)], cwd=ROOT, capture_output=True, text=True, timeout=300,
                               env={**os.environ, "STUDIO_KOK": str(ROOT)})
            cikti = ((r.stdout or "") + (r.stderr or "")).strip()
            ok = r.returncode == 0
            bloklar.append(f"- {ad}: {'GEÇTİ' if ok else 'BAŞARISIZ (çıkış %d)' % r.returncode}\n```\n{cikti[-1500:]}\n```")
            if yesil is not None:
                yesil &= ok
        except Exception as e:
            bloklar.append(f"- {ad} koşturulamadı: {e}")
            yesil = None
    if not bloklar:
        return ""
    _UAT_KANIT[task["id"]] = yesil
    return ("\n===== MOTORUN BU KOŞUDA TOPLADIĞI KANIT (çalıştırılmış) =====\n" + "\n".join(bloklar) +
            "\nBu kanıt senin yerine ÇALIŞTIRILDI: komut çalıştırman gerekmez. Raporunda bunu kullan; bu kanıtla çelişmeyen, "
            "önceki oturumdan devralınmış kanıtı ret gerekçesi yapma. Ret yalnız çalıştırılmış ve başarısız bir maddeye dayanabilir.\n")



def collect_inputs(agent: dict, strict: bool = True) -> str:
    """Ajanın girdilerini toplar.

    strict=True (doğrusal tasarım aşaması): sıralama girdilerin var olmasını
    garanti eder, eksik girdi hatadır — sessiz placeholder üretmeyiz.

    strict=False (sprint panosu): bir rol herhangi bir sırada çağrılabilir ve
    rol seviyesindeki girdi listesi o an henüz üretilmemiş dokümanlar içerebilir.
    Sıralamayı panonun 'depends_on' alanı yönetir; burada eksik doküman
    engelleyici değil, prompt'a düşülen bir nottur.

    Ayrıca: workspace/docs/ altında kaynak_proje_*.md tarama dosyaları varsa
    design aşamasındaki rollere otomatik girdi olarak eklenir ve otorite notu
    düşülür (scripts/kaynak_tarama.py).
    """
    inputs = list(agent["inputs"])
    scan_injected = False
    if agent.get("stage") == "design":
        for p in sorted(DOC_DIR.glob(KAYNAK_TARAMA_GLOB)):
            rel = f"workspace/docs/{p.name}"
            if rel not in inputs:
                inputs.append(rel)
                scan_injected = True

    blocks = []
    missing = []
    for inp in inputs:
        try:
            content = read_input(inp)
        except FileNotFoundError:
            missing.append(inp)
            continue
        blocks.append(f"===== GİRDİ DOKÜMANI: {inp} =====\n{content}")

    if missing and strict:
        raise FileNotFoundError(
            f"'{agent['id']}' rolünün girdileri eksik: {', '.join(missing)}. "
            "Önceki adımlar tamamlanmadan bu rol çalıştırılamaz."
        )
    if missing:
        if not blocks:
            raise FileNotFoundError(
                f"'{agent['id']}' rolünün HİÇBİR girdisi mevcut değil "
                f"({', '.join(missing)}); görev çalıştırılamaz."
            )
        blocks.append(
            "===== HENÜZ ÜRETİLMEMİŞ GİRDİLER =====\n"
            + "\n".join(f"- {m}" for m in missing)
            + "\nBu dokümanlar bu aşamada mevcut değil. Onlara atıfta bulunma, "
              "içeriklerini uydurma; görevini eldeki girdilerle yap ve eksikten "
              "kaynaklanan varsayımlarını '> **Varsayım:**' ile işaretle."
        )
    if scan_injected:
        blocks.insert(0, KAYNAK_TARAMA_NOTU)
    return "\n\n".join(blocks)


# -------------------------------------------------------------
# 4. ÇIKTI YAZMA (tek dosya + çok dosyalı dizin hedefi)
# -------------------------------------------------------------
FILE_MARKER = re.compile(r"={3,}[ \t]*FILE:[ \t]*([^\n=]+?)[ \t]*={3,}[ \t\r]*$", re.MULTILINE)   # 3+ eşit işareti: modeller '===== FILE: ... =====' da yazabiliyor (#207); işaret satır ortasında (anlatımın hemen ardından) da eşleşir (#301)
FENCE = re.compile(r"^\s*```[a-zA-Z0-9_+-]*\s*\n(.*?)\n\s*```\s*$", re.DOTALL)


def strip_fence(text: str) -> str:
    """Yanıtın tamamı tek bir kod bloğuysa çitleri kaldırır."""
    m = FENCE.match(text.strip())
    return m.group(1) if m else text


_ARTEFAKT_SON = re.compile(r"(?:(?:\s*</(?:antml:)?(?:parameter|invoke|function_calls)>)|(?:\s*<\|[a-z_]{2,20}\|>[A-Za-z_ ]{0,30}))+\s*$")      # </parameter> ve <|close|>…<|sep|> özel-token biçimleri (#315)
_ARTEFAKT_ACILIS = re.compile(r"<(?:antml:)?(?:parameter|invoke|function_calls)\b")


def temizle_arac_artefakti(metin: str, ad: str = "") -> str:
    """Modelin araç çağrısından dosya sonuna sızan kapanış etiketlerini (</parameter></invoke>...) siler (issue #197).
    İçerikte açılış etiketi de varsa (etiketleri anlatan bir doküman) dokunulmaz."""
    if _ARTEFAKT_ACILIS.search(metin):
        return metin
    yeni = _ARTEFAKT_SON.sub("", metin)
    if yeni != metin:
        print(f"  [!] {ad or 'çıktı'}: sonuna sızan araç-çağrısı etiketleri temizlendi.", file=sys.stderr)
    return yeni


_BETIK_UZANTI = (".sh", ".bash", ".zsh", ".mjs", ".cjs", ".js", ".py", ".rb", ".pl")


def shebang_oncesini_at(metin: str, ad: str = "") -> str:
    """Betik dosyasının ilk '#!' satırından önceki anlatımı (ajanın sohbet metni) atar (#255); shebang yoksa ya da betik değilse dokunmaz."""
    if not str(ad).lower().endswith(_BETIK_UZANTI):
        return metin
    satirlar = metin.splitlines(keepends=True)
    for i, l in enumerate(satirlar[:20]):
        if l.startswith("#!"):
            if i and any(x.strip() for x in satirlar[:i]):
                print(f"  [!] {ad}: shebang öncesi {i} satır anlatım atıldı.", file=sys.stderr)
                return "".join(satirlar[i:])
            return metin
    return metin


HISTORY_DIR = WORKSPACE / ".history"


def write_single_file(path_str: str, content: str) -> list[Path]:
    out = check_output_path(path_str)
    out.parent.mkdir(parents=True, exist_ok=True)

    # Üzerine yazmadan önce önceki sürümü sakla. Kapsam dokümanı gibi birden çok
    # rolün sırayla zenginleştirdiği dosyalarda evrimi geriye dönük izlenebilir kılar.
    if out.exists():
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        n = len(list(HISTORY_DIR.glob(f"{out.stem}.*{out.suffix}"))) + 1
        shutil.copy2(out, HISTORY_DIR / f"{out.stem}.{n:02d}{out.suffix}")
    if out.suffix.lower() != ".md":
        content = strip_fence(content)
    content = temizle_arac_artefakti(content, path_str)
    if out.suffix.lower() != ".md":
        content = content.lstrip("\r\n")                                  # shebang 1. satırda kalsın (#243)
        content = shebang_oncesini_at(content, path_str)                  # öncesindeki anlatım (#255)
    out.write_text(content.rstrip() + "\n", encoding="utf-8")
    return [out]


def write_multi_file(dir_str: str, content: str) -> list[Path]:
    """'=== FILE: yol ===' bloklarını ayrıştırıp dizine yazar."""
    base = check_output_path(dir_str)
    matches = list(FILE_MARKER.finditer(content))

    if not matches:
        print(f"  [!] '{dir_str}' için dosya işaretleyicisi bulunamadı; "
              f"tüm çıktı _CIKTI.md'ye yazılıyor.", file=sys.stderr)
        src = (WORKSPACE / "src").resolve()
        if src == base or src in base.parents:
            # Kaynak ağacına yedek döküm bırakma: hijyen kapısı bunu sızıntı sayıp telafi zincirini tüketiyordu (#233).
            slug = re.sub(r"[^A-Za-z0-9]+", "-", str(base.relative_to(WORKSPACE.resolve()))).strip("-").lower() or "cikti"
            notlar = DOC_DIR / "cikti_notlari"
            notlar.mkdir(parents=True, exist_ok=True)
            target = notlar / f"{slug}.md"
        else:
            base.mkdir(parents=True, exist_ok=True)
            target = base / "_CIKTI.md"
        target.write_text(content.rstrip() + "\n", encoding="utf-8")
        return [target]

    # Çoklu sprint ve modüler monolit yapısında dizin toptan taşınmaz;
    # mevcut modüller, kütüphaneler ve şemalar korunarak dosyalar birleştirilir (merge).
    base.mkdir(parents=True, exist_ok=True)

    written = []
    for i, m in enumerate(matches):
        raw_name = m.group(1).strip().lstrip("/")
        body = content[m.end(): matches[i + 1].start() if i + 1 < len(matches) else len(content)]

        target = (base / raw_name).resolve()
        if base not in target.parents and target != base:
            print(f"  [!] '{raw_name}' dizin dışına çıkıyor, atlandı.", file=sys.stderr)
            continue

        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(shebang_oncesini_at(temizle_arac_artefakti(strip_fence(body.lstrip("\r\n")), raw_name).strip("\r\n"), raw_name) + "\n", encoding="utf-8")   # baştaki boş satır shebang'i 2. satıra iter (#243); öncesindeki anlatım atılır (#255)
        written.append(target)
    return written


# -------------------------------------------------------------
# 5. PROMPT KURULUMU
# -------------------------------------------------------------
SYSTEM_SUFFIX = """

--- ÇALIŞMA KURALLARI ---
Otomatik bir boru hattında çalışıyorsun. Karşında cevap verebilecek bir insan YOK.
- ASLA soru sorma, bilgi isteme, "dosyayı paylaşır mısınız" deme.
- Bir bilgi eksikse makul bir varsayım yap, varsayımı çıktının içinde
  "> **Varsayım:**" satırıyla açıkça işaretle ve devam et.
- Yalnızca istenen dosyanın nihai içeriğini üret. "İşte dosya:" gibi giriş cümlesi,
  kapanış özeti veya sohbet metni yazma.
- Cevabın doğrudan dosyaya yazılacak; başka hiçbir yere gitmeyecek.
- Dokümanlarda "(zorunlu)" ibaresi taşıyan her satır kullanıcının KESİN kararıdır:
  seçenek değildir, yeniden değerlendirilmez, alternatifi önerilmez."""

# Doküman çıktıları için varsayılan kelime bütçesi. Rol bazında "max_words"
# ile ezilebilir. Kod/dizin hedeflerine uygulanmaz.
# Kullanıcının kapsam dokümanında "(zorunlu)" yazdığı satır bir KARARDIR,
# tartışılacak bir seçenek değil. Uzun dokümanların içinde kaybolmasın diye
# bu satırlar çıkarılıp prompt'un en başına ayrı blok olarak konur.
MANDATORY_MARKERS = ("(zorunlu)", "(ZORUNLU)", "(Zorunlu)")


def extract_mandatory(text: str) -> list[str]:
    out = []
    for line in text.splitlines():
        stripped = line.strip()
        # Alıntı bloğu (>) dokümanın kullanım talimatıdır, kısıt değil.
        if stripped.startswith(">"):
            continue
        if any(m.lower() in stripped.lower() for m in MANDATORY_MARKERS):
            clean = stripped.lstrip("-*# ").strip()
            if clean and clean not in out:
                out.append(clean)
    return out


DOC_WORD_BUDGET = int(os.getenv("STUDIO_DOC_WORDS", "1800"))
# Rol "max_words" bütçeleri bu çarpanla ölçeklenir (derin analiz için
# --word-scale 3 veya STUDIO_WORD_SCALE=3). 1.0 = org_chart değerleri aynen.
WORD_SCALE = float(os.getenv("STUDIO_WORD_SCALE", "1.0"))


def word_budget(agent: dict) -> int:
    """Rolün etkin kelime bütçesi: max_words (veya varsayılan) × WORD_SCALE."""
    return int((agent.get("max_words") or DOC_WORD_BUDGET) * WORD_SCALE)

LENGTH_RULE = """
--- UZUNLUK DİSİPLİNİ ---
Bu doküman en fazla ~{words} kelime olmalı. KARAR dokümanı yaz, ders kitabı değil:
- Kararı, tek cümlelik gerekçesini ve somut sonucunu yaz.
- Değerlendirilen alternatifleri tek satırda geç; her birini paragraflarla anlatma.
- Aynı bilgiyi hem tabloda hem düz metinde tekrarlama.
- Kod örneği yalnızca karar başka türlü anlaşılmıyorsa, kısa tutulur.
Bu doküman aşağı akıştaki rollere GİRDİ olacak; şişkin doküman onların odağını dağıtır.
"""

# Geliştirme görevlerinde koda eklenen regresyon-farkındalık kuralı.
# Saha gözlemi: ajan bir dosyayı yeniden yazarken önceki sprintin yapısal
# düzeltmesini (ve açıklayıcı TALEP/issue referansını) sessizce silebiliyor.
REGRESSION_GUARD_RULE = """

--- REGRESYON KORUMA KURALI (ZORUNLU) ---
Mevcut bir dosyayı değiştirmeden/yeniden yazmadan ÖNCE `git log -p -- <dosya>`
ile o dosyadaki geçmiş hata düzeltmelerini incele.
- TALEP-XXX, 'closes #N', 'KORUNACAK', 'regresyon' gibi işaretli yorum satırlarını
  ve onların koruduğu yapısal düzenlemeleri (ör. overflow dışına alınmış bir
  dropdown) ASLA silme veya geri alma.
- Bir düzeltmeyi bilinçli kaldırıyorsan yanına nedenini yaz; sessiz kaldırma YASAK.
- Kodun yanına açıklama ekleme serbestliği yoktur; sadece mevcut koruma
  işaretlerini koru, yenilerini ekleme zorunluluğun yok."""

# Saha gözlemleri: araçlı ajanlar yanlış dizinde komut çalıştırıp workspace/
# köküne kırık symlink ve sızıntı artefakt bırakabiliyor; ya da düzeltmeyi
# raporunda anlatıp kaynak dosyaya hiç uygulamayabiliyor (TALEP-041 vakası).
ENV_HYGIENE_RULE = """

--- ÇALIŞMA ORTAMI HİJYENİ (ZORUNLU) ---
- Komutları her zaman doğru dizinde çalıştır; göreli yolları geçerli dizine
  göre iki kez kontrol et. 'workspace/workspace/...' gibi çift yol YASAK.
- workspace/ veya repo köküne dosya, symlink, package.json, node_modules,
  test çıktısı veya geçici artefakt BIRAKMA; her üretim görevin hedef
  dizinine aittir.
- Çözümünü gerçek dosyalara UYGULA (Write/Edit) ya da === FILE: bloklarıyla
  üret. Raporunda kod göstermek kodu uygulamak DEĞİLDİR; anlatılan ama
  yazılmayan düzeltme sistemde mevcut değildir."""

# Saha gözlemi (elektriklioto #308): ajanlar .htaccess / robots.txt / nuxt.config
# düzenlerken kök URL'yi boş SPA kabuğuna düşürüp, API'yi robots ile engelleyip
# siteyi arama sonuçlarından fiilen silebiliyor. Kapı: kalite_kapilari.seo_butunluk_hatalari
SEO_INTEGRITY_RULE = """

--- TEKNİK SEO BÜTÜNLÜĞÜ KURALI (ZORUNLU — web projeleri) ---
.htaccess, robots.txt, nuxt.config, sitemap veya seo-html dosyalarına dokunuyorsan:
- Kök URL (/) her zaman SSR/prerender edilmiş /index.html sunmalı; /200.html (boş
  SPA kabuğu) fallback'i köke ASLA düşmemeli (`RewriteRule ^$ /index.html [L]`).
- robots.txt içine `Disallow: /api/` YAZMA: Googlebot JS render sırasında API'yi
  çekemez. API indekslenmesin isteniyorsa yanıta `X-Robots-Tag: noindex` ekle.
- Var olmayan sayfa HTTP 404 dönmeli (Soft 404 yasak); sitemap'e yalnız 200 dönen,
  içerikli URL'ler girer.
- <html lang> (htmlAttrs.lang), canonical ve tek görünür <h1> kaldırılamaz.
- 2 segmentli genel catch-all kurallar özel rotaları (örn. /<il>/sarj-istasyonlari)
  yutmamalı; özel kural genel kuraldan ÖNCE gelir."""

SCOPE_EDIT_RULE = """
--- KAPSAM DOKÜMANI DÜZENLEME KURALI ---
Bu doküman KULLANICININ dokümanıdır, senin değil. Mevcut bölüm yapısını ve
kullanıcının cümlelerini olduğu gibi koru.
- EN FAZLA 10 madde ekle, toplamda ~400 kelimeyi geçme.
- Yalnızca kendi uzmanlık alanından gerçek bir eksik/risk varsa ekle; yoksa ekleme.
- Her eklemeni '<!-- rol: {rid} -->' ile başlat ve kısa madde işaretiyle yaz.
- Yeni üst başlık (##) AÇMA; mevcut bölümlerin altına ekle.
- Dokümanın tamamını döndür ama uzunluğunu iki katına çıkarma.
"""

SINGLE_FILE_TASK = """
--- ÜRETECEĞİN DOSYA ---
Şu anda TEK bir dosya üretiyorsun: `{path}`
Bu dosyanın tam içeriğini yaz.{extra}

Not: Bu roldeki diğer teslimatlar ({siblings}) ayrı ayrı istenecek —
onların içeriğini buraya karıştırma, bu dosyanın kapsamına odaklan."""

MULTI_FILE_TASK = """
--- ÜRETECEĞİN DOSYALAR ---
`{path}` dizininin içeriğini üreteceksin. Birden fazla kaynak dosya yaz.
Her dosyayı tam olarak şu formatta ayır (dizine göre GÖRELİ yol kullan):

=== FILE: alt/dizin/dosya_adi.uzanti ===
<dosyanın ham içeriği — markdown kod çiti YOK>

=== FILE: diger_dosya.uzanti ===
<...>

Dosya uzantılarını mimari dokümanda seçilen dile/framework'e göre belirle.
İşaretleyici satırları dışında hiçbir açıklama metni yazma.

KENDİ KENDİNE DOĞRULAMA (ZORUNLU):
- Yazdığın her import/require yolunun gerçekten var olan bir dosyaya veya
  kurulu bir pakete işaret ettiğinden emin ol. Var olmayan modül
  ('Cannot find module') üretme; referans vereceğin yardımcı dosya yoksa
  önce onu da üret.
- Görevi bitirmeden önce ürettiğin kodun derlendiğini/projeyle tutarlı
  olduğunu doğrula; görev sonrası deterministik derleme kapısı bu
  dosyaları kontrol eder ve hata bulursa otomatik düzeltme talebi açılır."""

CODE_HINT = "\nBu bir kaynak kod dosyası: markdown kod çiti kullanma, sadece ham kodu yaz."

# Saha gözlemi: Write/Edit aracı olmayan araçlı roller (ör. uat_auditor),
# prompt'ta hedef dosya adını görünce raporu kendileri yazmaya çalışıyor.
# Headless -p kipinde onay veren olmadığından tüm denemeler reddediliyor;
# ajan turlarını bu döngüde harcayıp boş sonuçla bitiriyor.
NO_WRITE_RULE = """

--- DOSYA YAZMA YETKİSİ YOK (ZORUNLU) ---
Bu rolde dosya yazma aracın (Write/Edit) bulunmuyor.
- Dosya oluşturmaya veya güncellemeye ÇALIŞMA; Write/Edit ve geçici probe
  dosyası denemeleri reddedilir ve turlarını boşa harcar.
- Cevabın metin olarak doğrudan hedef dosyaya yazılacak — sen yalnızca
  nihai içeriği çıktı metni olarak döndürürsün."""

WRITE_TOOL_NAMES = ("Write", "Edit", "MultiEdit", "NotebookEdit")


def _yazma_yetkisi(tools: list | None) -> bool:
    """Rolün dosya yazabilecek bir aracı var mı? Kısıtlı Bash(x:*)
    yazma sayılmaz; yalnızca serbest Bash veya Bash(*) sayılır."""
    for t in tools or []:
        t = str(t).strip()
        if t.split("(", 1)[0] in WRITE_TOOL_NAMES:
            return True
        if t in ("Bash", "Bash(*)"):
            return True
    return False


def _kesif_sozlesmesi_gecerli(agent_id: str) -> bool:
    """Keşif rolü, geçerli bir keşif sözleşmesi olmadan ÇALIŞMAZ (issue #130)."""
    SC, scfg = _studio_config()
    errs = ["workspace/studio.config.json yok"] if not scfg else SC.validate_discovery(scfg)
    if errs:
        print(f"\n---> [ATLANDI] {agent_id}: keşif sözleşmesi geçersiz:")
        for e in errs:
            print(f"       - {e}")
        return False
    return True


def _studio_config():
    """scripts/studio_config.py + workspace/studio.config.json (issue #130).
    Modül veya config yoksa None → eski davranış (geriye uyumlu)."""
    try:
        scripts_dir = str(ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import studio_config as SC
        return SC, SC.load_config(WORKSPACE / "studio.config.json")
    except (ImportError, ValueError) as e:
        print(f"    [uyarı] studio.config.json okunamadı: {e}")
        return None, None


def build_prompts(agent: dict, target: str, siblings: list[str], brief: str,
                  inputs_text: str, revision_note: str = "",
                  tools: list | None = None) -> tuple[str, str]:
    SC, scfg = _studio_config()
    system = (SC.render(agent["system_prompt"], scfg) if SC else agent["system_prompt"]) + SYSTEM_SUFFIX
    if SC and scfg:
        system += SC.rules_block(scfg, analysis=bool(agent.get("unit_analysis")),
                                 discovery=bool(agent.get("discovery")))
    if not _yazma_yetkisi(tools):
        system += NO_WRITE_RULE

    is_dir = target.endswith("/")
    # Uzunluk disiplini: kapsam dokümanının kendine özel kuralı var, diğer
    # markdown çıktılarına kelime bütçesi uygulanır, kod dizinlerine uygulanmaz.
    if target == BRIEF_NAME:
        system += SCOPE_EDIT_RULE.format(rid=agent["id"])
    elif not is_dir and target.endswith(".md"):
        words = word_budget(agent)
        system += LENGTH_RULE.format(words=words)

    if is_dir:
        task = MULTI_FILE_TASK.format(path=target)
    else:
        extra = "" if target.endswith(".md") else CODE_HINT
        task = SINGLE_FILE_TASK.format(
            path=target,
            extra=extra,
            siblings=", ".join(f"`{s}`" for s in siblings) if siblings else "yok",
        )

    head = f"===== PROJE ÖZETİ =====\n{brief}\n\n" if brief.strip() else ""

    mandatory = extract_mandatory(brief + "\n" + inputs_text)
    if mandatory:
        items = "\n".join(f"- {m}" for m in mandatory)
        head = ("===== ZORUNLU KISITLAR (TARTIŞMAYA KAPALI) =====\n"
                "Aşağıdakiler kullanıcının verdiği kararlardır. Bunları sorgulamaz, "
                "alternatif önermez, gerekçesini tartışmaz, 'değerlendirilebilir' demezsin. "
                "Tasarımını bunların ÜSTÜNE kurarsın. Bir zorunluluk teknik olarak "
                "imkânsızsa, alternatif seçmek yerine çıktında "
                "'> **ÇATIŞMA:**' satırıyla durumu bildirir ve kullanıcıya bırakırsın.\n"
                f"{items}\n\n") + head
    user = f"""{head}{inputs_text}
{revision_note}
{task}"""
    return system, user


# -------------------------------------------------------------
# 6. BORU HATTI
# -------------------------------------------------------------
def run_agent(agent: dict, brief: str, state: dict, force: bool = False,
              revision_note: str = "", dry_run: bool = False) -> list[Path]:
    """Ajanın her çıktısı için AYRI bir istek atar."""
    def gather() -> str:
        try:
            return collect_inputs(agent)
        except FileNotFoundError:
            if not dry_run:
                raise
            print("    [dry-run] girdiler henüz üretilmemiş, prompt boyutu eksik hesaplanıyor.")
            return ""

    backend, model, effort, tools = resolve_engine(agent)
    # Kapsam dokümanı zaten bu rolün girdisiyse özet bloğunu tekrarlama.
    agent_brief = "" if BRIEF_NAME in agent["inputs"] else brief
    produced = []

    for target in agent["outputs"]:
        # Rol kendi girdisini güncelliyor olabilir (ör. kapsam dokümanı);
        # her hedef öncesi diskten tazele.
        inputs_text = gather()
        done = target in state["completed_outputs"]
        exists = resolve_path(target).exists()
        if done and exists and not force:
            print(f"    [atlandı] {target} zaten üretilmiş.")
            continue

        siblings = [o for o in agent["outputs"] if o != target]
        system, user = build_prompts(agent, target, siblings, agent_brief,
                                     inputs_text, revision_note, tools)

        if dry_run:
            print(f"    [dry-run] {target}  ({backend}/{model or 'varsayılan'}, effort={effort}, "
                  f"prompt ~{len(system) + len(user)} karakter)")
            continue

        print(f"    -> üretiliyor: {target}")
        meta = {
            "seq": _trace_seq(),
            "role": agent["id"],
            "title": agent["title"],
            "target": target,
            "backend": backend,
            "model": model,
            "tools": tools,
        }
        output = query_claude(system, user, backend, model, effort, meta, tools, model_bekle=True)
        if target.endswith(".html") and not _html_gecerli(output):
            print("       [!] çıktı geçerli HTML değil; bir kez yeniden deneniyor.")
            output = query_claude(system, user, backend, model, effort, meta, tools, model_bekle=True)
            if not _html_gecerli(output):
                raise RuntimeError(f"{target}: model geçerli HTML üretmedi (ilk 120 karakter: {output.strip()[:120]!r})")

        if target.endswith("/"):
            files = write_multi_file(target, output)
        else:
            files = write_single_file(target, output)

        for f in files:
            extra = ""
            if f.suffix == ".md":
                w = len(f.read_text(encoding="utf-8", errors="replace").split())
                budget = word_budget(agent)
                if target == BRIEF_NAME:
                    extra = f"  ({w:,} kelime)"
                elif w > budget * 1.6:
                    extra = f"  [!] {w:,} kelime — bütçe {budget:,}"
                else:
                    extra = f"  ({w:,} kelime)"
            print(f"       [✓] {f.relative_to(ROOT)}{extra}")
        produced.extend(files)
        mark_output_done(state, target)
        git_auto_commit(f"studio: {agent['id']} → {target}")

    return produced


def run_revision_loop(agent: dict, org_by_id: dict, brief: str, state: dict,
                      max_rounds: int, dry_run: bool):
    """'revises' alanı olan bir eleştirmen rolü, hedef rolü onaylayana kadar döndürür."""
    target_id = agent["revises"]
    target_agent = org_by_id.get(target_id)
    if target_agent is None:
        print(f"  [!] '{agent['id']}' rolünün revizyon hedefi '{target_id}' bulunamadı, "
              f"tek geçişte çalıştırılıyor.", file=sys.stderr)
        run_agent(agent, brief, state, dry_run=dry_run)
        return

    for rnd in range(1, max_rounds + 1):
        print(f"  [tur {rnd}/{max_rounds}] '{target_id}' inceleniyor...")
        run_agent(agent, brief, state, force=(rnd > 1), dry_run=dry_run)
        if dry_run:
            return

        critique = "\n\n".join(read_input(o) for o in agent["outputs"])
        if "VERDICT: APPROVED" in critique:
            print(f"  [✓] Onaylandı (tur {rnd}).")
            return
        if rnd == max_rounds:
            print(f"  [!] {max_rounds} turda onay çıkmadı; mevcut hâliyle devam ediliyor.")
            return

        print(f"  [~] Onay yok — '{target_id}' geri bildirimle yeniden çalıştırılıyor.")
        note = (
            "\n===== DENETÇİ GERİ BİLDİRİMİ (bu turda giderilmesi gerekiyor) =====\n"
            + critique
        )
        run_agent(target_agent, brief, state, force=True, revision_note=note)


def execute_pipeline(org: dict, brief: str, args):
    print(f"\n{'=' * 60}")
    print(f"  🏢 {org['company_name']}")
    print(f"  📦 {org['project']}")
    if BACKEND == "devin":
        engine = f"Devin AI (devin) · {_db_varsayilan_model('devin') or DEVIN_MODEL or 'varsayılan model'}"
        if DEVIN_CLOUD:
            engine += " [cloud]"
    elif BACKEND == "claude":
        engine = f"Claude Code (claude) · {_db_varsayilan_model('claude') or CLAUDE_MODEL}"
    else:
        engine = f"Antigravity (agy) · {_dinamik_agy_model(EFFORT) or 'dinamik'}"
    print(f"  🤖 {engine} (effort: {EFFORT})")
    print(f"{'=' * 60}")

    state = load_state()
    org_by_id = {a["id"]: a for a in org["hierarchy"]}
    steps = org["hierarchy"]
    if args.stage != "all" and not args.only:
        steps = [a for a in steps if a.get("stage", "design") == args.stage]
        print(f"[i] Aşama filtresi: {args.stage} ({len(steps)} rol). "
              f"Tümü için --stage all.")
    if args.only:
        steps = [a for a in steps if a["id"] in args.only]
        missing = set(args.only) - {a["id"] for a in steps}
        if missing:
            sys.exit(f"[HATA] Bilinmeyen rol id: {', '.join(sorted(missing))}")

    for agent in steps:
        agent_id = agent["id"]
        if agent.get("stage") == "service":
            # Servis rolleri (ör. musteri_temsilcisi) boru hattına girmez;
            # web sohbeti gibi kendi kanallarında çalışır.
            continue
        if agent_id == PLANNER_ID:
            # Pano şema doğrulaması gerektirir; run_planner() üzerinden üretilir.
            continue
        if agent.get("discovery") and not _kesif_sozlesmesi_gecerli(agent_id):
            continue
        try:
            import envanter_asamasi as EA
            _, _c0 = _studio_config()
            if agent_id in EA.TASARIM_ATLANAN_ROLLER and EA.ertele(_c0):
                print(f"\n---> [ERTELENDİ] {agent['title']} ({agent_id}): envanter aşamasından sonra panoda çalışacak")
                continue
        except ImportError:
            pass
        outputs_exist = all(resolve_path(p).exists() for p in agent["outputs"])
        if agent_id in state["completed_steps"] and outputs_exist and not args.only:
            print(f"\n---> [ATLANDI] {agent['title']} ({agent_id})")
            continue

        eng_b, eng_m, eng_e, eng_t = resolve_engine(agent)
        tool_note = f", araçlar={'+'.join(eng_t)}" if eng_t else ""
        print(f"\n---> {agent['title']} ({agent_id})  "
              f"[{eng_b}/{eng_m or 'varsayılan'}, effort={eng_e}{tool_note}]")
        try:
            if "revises" in agent:
                run_revision_loop(agent, org_by_id, brief, state, args.max_revisions, args.dry_run)
            else:
                run_agent(agent, brief, state, dry_run=args.dry_run)
        except FileNotFoundError as e:
            print(f"\n[DURDU] {e}", file=sys.stderr)
            print("        Tamamlanan adımlar kaydedildi; sorunu çözüp tekrar çalıştırın.",
                  file=sys.stderr)
            sys.exit(1)
        except CallAborted as e:
            print(f"\n[KESİLDİ] {e}", file=sys.stderr)
            sys.exit(0)
        except RuntimeError as e:
            print(f"\n[DURDU] {agent_id}: {e}", file=sys.stderr)
            print("        İlerleme .state.json'a kaydedildi; tekrar çalıştırınca kaldığı "
                  "yerden devam eder.", file=sys.stderr)
            sys.exit(1)

        if not args.dry_run:
            mark_step_done(state, agent_id)
            git_auto_commit(f"studio: rol tamamlandı — {agent_id}")

    print(f"\n🎉 Bitti. Çıktılar: {WORKSPACE.relative_to(ROOT)}/")


# -------------------------------------------------------------
# 6b. SPRINT PANOSU: PLANLAMA VE GÖREV KOŞUCUSU
# -------------------------------------------------------------
PLANNER_ID = "sprint_planner"


def run_planner(org: dict, brief: str, force: bool = False) -> dict:
    """Planlayıcı rolünü çalıştırıp studio.db'ye sprint panosu üretir (JSON doğrulamalı)."""
    agent = next((a for a in org["hierarchy"] if a["id"] == PLANNER_ID), None)
    if agent is None:
        sys.exit(f"[HATA] '{PLANNER_ID}' rolü org şemasında yok.")
    if B.board_exists() and not force:
        print("  [i] Mevcut pano kullanılıyor. Yeniden planlamak için --replan.")
        return B.load()

    try:                                              # brief kararları donar: geri dönüş noktası (#275)
        import kontrol_noktasi as KN
        KN.yoksa_olustur("brief-karari", "plan öncesi", ROOT)
    except Exception:
        pass

    # Envanter aşaması (#273): kaynak tanımlıysa kod/plan öncesi kaynak sistemin tam envanteri çıkarılır
    SC0, scfg0 = _studio_config()
    try:
        import envanter_asamasi as EA
        if EA.gerekli(scfg0):
            board = B.normalize(EA.baslangic_panosu(scfg0))
            errs = B.validate(board)
            if errs:
                sys.exit("[HATA] envanter panosu geçersiz:\n  " + "\n  ".join(errs[:10]))
            B.board_reset()
            B.refresh(board)
            B.save(board)
            print("  [✓] Envanter aşaması başlatıldı: önce kaynak sistemin tam envanteri, sonra tasarım, sonra faz planı.")
            return B.load()
    except ImportError:
        pass

    # planlama.uretici = "birim": keşif envanterinden deterministik plan (LLM planlayıcı kaba pano üretir; bkz. scripts/plan_birim.py)
    SC, scfg = _studio_config()
    if scfg and (scfg.get("planlama") or {}).get("uretici") == "birim":
        try:
            import plan_birim as PB
            board = B.normalize(PB.uret(scfg))
            try:
                import uygulama_dizini as _UD
                _UD.uygula(board, scfg)
            except Exception:
                pass
            errs = B.validate(board)
            if errs:
                sys.exit("[HATA] birim planı geçersiz:\n  " + "\n  ".join(errs[:10]))
            B.board_reset()
            B.refresh(board)
            B.save(board)
            B.audit("engine", "plan_birim", detay={"ozet": PB.ozet(board)})
            print(f"  [✓] Birim envanterinden plan üretildi: {PB.ozet(board)}")
            return B.load()
        except FileNotFoundError as e:
            print(f"  [!] Birim planı üretilemedi ({e}); LLM planlayıcıya dönülüyor. Önce: node scripts/kesif_gezgin.mjs && python3 scripts/birim_envanteri.py")

    backend, model, effort, tools = resolve_engine(agent)
    inputs_text = collect_inputs(agent)
    print(f"\n---> {agent['title']} ({PLANNER_ID})  [{backend}/{model or 'varsayılan'}]")

    build_roles = [a for a in org["hierarchy"] if a.get("stage") == "build"]
    roles_block = "\n".join(
        f'- "{a["id"]}" → çıktıları: {", ".join(a["outputs"])}' for a in build_roles)
    # BOARD_TASK JSON şeması içerdiği için .format() kullanılamaz ({ } çakışır).
    task = BOARD_TASK.replace("{roles}", roles_block)
    try:
        import uygulama_dizini as UD
        task += UD.planlayici_notu(scfg)
    except Exception:
        UD = None

    last_err = ""
    for attempt in (1, 2, 3):
        note = ""
        if last_err:
            note = ("\n\nÖNCEKİ DENEME GEÇERSİZDİ, şu hataları düzelt:\n" + last_err)
        user = (f"===== PROJE ÖZETİ =====\n{brief}\n\n{inputs_text}\n"
                f"{task}{note}")
        meta = {"seq": _trace_seq(), "role": PLANNER_ID, "title": agent["title"],
                "target": "studio.db", "backend": backend,
                "model": model, "tools": tools}
        raw = query_claude(agent["system_prompt"] + SYSTEM_SUFFIX, user,
                           backend, model, effort, meta, tools, model_bekle=True)

        cleaned = strip_fence(raw).strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`")
        # Model başa/sona metin eklemiş olabilir: en dıştaki { } bloğunu ayıkla.
        i, j = cleaned.find("{"), cleaned.rfind("}")
        if i > 0 or (j != -1 and j < len(cleaned) - 1):
            if i != -1 and j > i:
                cleaned = cleaned[i:j + 1]
        try:
            board = json.loads(cleaned)
        except json.JSONDecodeError as e:
            last_err = f"- Geçerli JSON değil: {e}"
            print(f"  [!] Deneme {attempt}: JSON ayrıştırılamadı, yeniden isteniyor.",
                  file=sys.stderr)
            continue

        board = B.normalize(board)
        errs = B.validate(board)
        if errs:
            last_err = "\n".join(f"- {e}" for e in errs)
            print(f"  [!] Deneme {attempt}: pano tutarsız ({len(errs)} sorun).", file=sys.stderr)
            continue

        # Rol adları org şemasında var mı? Bilinmeyen roller dinamik sentezlenir
        for _, t in B.all_tasks(board):
            r = t.get("role")
            if r and not any(a["id"] == r for a in org["hierarchy"]):
                synthesize_role(org, r)

        if UD:
            UD.uygula(board, scfg)
        B.schedule(board)
        board["baseline_end"] = board["sprints"][-1]["planned_end"]
        B.refresh(board)
        B.save(board)
        p = B.progress(board)
        B.audit("engine", "pano_planlandi",
                detay={"sprint": p["sprints_total"], "gorev": p["total"],
                       "baseline_end": board.get("baseline_end")})
        print(f"  [✓] Pano üretildi: {p['sprints_total']} sprint, {p['total']} görev "
              f"→ studio.db")
        return board

    sys.exit(f"[HATA] Planlayıcı iki denemede de geçerli pano üretemedi:\n{last_err}")


BOARD_TASK = """
--- ÜRETECEĞİN ÇIKTI ---
Yalnızca GEÇERLİ JSON üret. Markdown kod çiti, açıklama, giriş cümlesi YOK.

Şema:
{
  "sprints": [
    {
      "id": "S1",
      "name": "kısa sprint adı",
      "goal": "bu sprint sonunda neyin çalışır durumda olacağı",
      "planned_days": 3,
      "tasks": [
        {
          "id": "S1-T1",
          "title": "kısa görev başlığı",
          "description": "bu görevde tam olarak ne üretilecek",
          "role": "org şemasındaki bir rol id'si",
          "phase": "develop | test | deploy",
          "outputs": ["workspace/... yol"],
          "depends_on": ["aynı veya önceki sprint'teki görev id'leri"]
        }
      ]
    }
  ]
}

Kurallar:
- Her sprint ÇALIŞAN, gösterilebilir bir dilim üretmeli — katman değil, özellik dilimi.
- Her sprint'te en az bir "develop" ve bir "test" görevi olmalı; "deploy" sprint'in
  çıktısı paketlenebilir olduğunda eklenir.
- Bağımlılıklar gerçek olmalı: test görevi geliştirme görevine bağlı olmalı.
- planned_days gerçekçi bir TAHMİN; sprint uzarsa takvim otomatik kayacak.

BOYUT SINIRI (kesin):
- EN FAZLA 5 sprint, sprint başına EN FAZLA 5 görev. Toplam 25 görevi geçme.
- "description" en fazla 25 kelime. Uzun anlatım yazma, görev başlığı yeterli.
- Çıktı tek bir JSON nesnesi; yorum satırı, açıklama, markdown YOK.

ROL ADLARI (yalnızca bu listeden seç, BİREBİR kopyala, yenisini UYDURMA):
{roles}

ÇIKTI YOLLARI: her görevin "outputs" değeri, seçtiğin rolün org şemasındaki
çıktı yollarından biri olmalı. Yeni yol icat etme."""


# -------------------------------------------------------------
# 5c. DETERMİNİSTİK KALİTE KAPILARI (scripts/kalite_kapilari.py)
# -------------------------------------------------------------
def _kalite_modulu():
    """scripts/kalite_kapilari.py varsa import eder; yoksa None (eski projeler)."""
    try:
        scripts_dir = str(ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import kalite_kapilari as KK
        return KK
    except Exception:
        return None


def _kalite_snapshot() -> set:
    KK = _kalite_modulu()
    return KK.porcelain_snapshot() if KK else set()


def _kalite_kapilari_kostur(task: dict, pre_snapshot: set) -> list:
    """Görev sonrası deterministik kapılar; pano notuna eklenecek metinler döner."""
    KK = _kalite_modulu()
    if not KK:
        return []
    try:
        return KK.gorev_kapilari(task, pre_snapshot)
    except Exception as e:
        print(f"   [UYARI] kalite kapıları çalıştırılamadı: {e}", file=sys.stderr)
        return []


# Sınırsız [UAT] telafi zinciri sprintleri kilitlemesin diye üst sınır
UAT_MAX_REMEDIATION = int(os.getenv("STUDIO_UAT_MAX_REMEDIATION", "2"))
RENDER_MAX_REMEDIATION = int(os.getenv("STUDIO_RENDER_MAX_REMEDIATION", "4"))   # render düzeltmeleri ucuz; çok bileşenli tek kök neden için ek tur hakkı (#223)


def _auto_talep_uat(task: dict, uat_cikti: str, kaynak: str = "UAT",
                    neden: str = "canlı kabul denetimi", sinir: int = 900) -> str | None:
    """Canlı UAT/smoke/derleme başarısızlığını müşteri talep havuzuna düşürür.

    Mükerrer koruması: aynı kök talep veya görev id'si ile açık
    (çözülmemiş/iptal edilmemiş) bir talep varsa yenisi açılmaz.

    Devre Kesici (Circuit Breaker): Bir talep zinciri STUDIO_UAT_MAX_REMEDIATION
    sınırına ulaştığında yeni talep açmak yerine pano otomatik DURAKLATILIR
    ve talep INSAN_GEREKLI durumuna çekilerek kısır döngü kesilir.

    Açılan talep id'sini döner; açılmadıysa/devre kesici devredeyse None.
    """
    if (task.get("role") or "").lower() in B.CANLI_GEREKTIRMEYEN_ROLLER:       # plan/analiz/tasarım görevi canlı denetimden talep doğurmaz (#281)
        return None
    try:
        scripts_dir = str(ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import musteri_talepleri as MT
        import importlib
        importlib.reload(MT)

        # 1. Kök talep tespiti (task['talep_id'] veya başlıktan regex)
        kok_tid = task.get("talep_id")
        if not kok_tid:
            m = re.search(r"TALEP-\d+", task.get("title", "") + " " + task.get("description", ""))
            if m:
                kok_tid = m.group(0)

        # Eğer bulunan talep başka bir kök talebin telafisiyse, asıl köke kadar takip et
        if kok_tid:
            k_talep = MT.getir(kok_tid) or {}
            while k_talep.get("kok_talep_id") and k_talep.get("kok_talep_id") != kok_tid:
                kok_tid = k_talep["kok_talep_id"]
                k_talep = MT.getir(kok_tid) or {}

        # Bu görev zaten bir müşteri talebine aitse, yeni bir yavru talep açarak kaskad oluşturma;
        # mevcut talebi güncelle ve zincir sınırına ulaşıldıysa devre kesiciyi devreye al.
        if kok_tid:
            k_talep = MT.getir(kok_tid) or {}
            zincir = int(k_talep.get("telafi_zincir") or 0) + 1
            if zincir >= (RENDER_MAX_REMEDIATION if kaynak in ("RENDER", "HİJYEN") else UAT_MAX_REMEDIATION):
                not_metni = (
                    f"Otomatik {kaynak} telafi sınırı aşıldı ({zincir}/{UAT_MAX_REMEDIATION}). "
                    f"'{task['id']}' görevi yine başarısız oldu; Devre Kesici panoyu duraklattı."
                )
                MT.guncelle(kok_tid, durum="INSAN_GEREKLI", studio_notu=not_metni, telafi_zincir=zincir)
                if task.get("talep_id") and task["talep_id"] != kok_tid:
                    MT.guncelle(task["talep_id"], durum="INSAN_GEREKLI", studio_notu=not_metni)
                B.request("pause", f"devre_kesici:{kok_tid}", kaynak="kalite")
                B.audit("kalite", "devre_kesici_tetiklendi", talep_id=kok_tid,
                        detay={"zincir": zincir, "gorev": task["id"], "kaynak": kaynak, "neden": neden})
                print(f"\n   ⛔ [DEVRE KESİCİ DEVREYE GİRDİ] {kok_tid} için telafi sınırı aşıldı ({zincir} deneme).")
                print(f"      Pano otomatik DURAKLATILDI. Sonsuz hata/talep döngüsü engellendi.\n")
                return None

            MT.guncelle(kok_tid, durum="BEKLEMEDE", telafi_zincir=zincir,
                        studio_notu=f"UAT/smoke başarısız ({neden}): {task['id']} (deneme {zincir}).")
            print(f"   [i] Mevcut talep {kok_tid} UAT başarısızlığı nedeniyle güncellendi ({zincir}. deneme); yavru talep açılmadı.")
            return kok_tid

        data = MT.load_data()
        acik_talepler = [t for t in data.get("talepler", []) if t.get("durum") not in ("COZULDU", "CANLIDA", "IPTAL")]

        # 2. Mükerrer kontrolü: Bu kök talep veya bu görev için açık telafi talebi var mı?
        anahtar_gorev = f"[{kaynak}] {task['id']}"
        for t in acik_talepler:
            t_baslik = t.get("baslik") or ""
            if kaynak == "RENDER" and t_baslik.startswith("[RENDER]"):
                print(f"   [i] Açık RENDER talebi zaten var: {t['id']} — zincir şişmesin diye yenisi açılmadı.")
                return t["id"]
            if kaynak == "HİJYEN" and t_baslik.startswith("[HİJYEN]"):
                print(f"   [i] Açık HİJYEN talebi zaten var: {t['id']} — mükerrer kayıt açılmadı.")
                return t["id"]
            if kok_tid and (t.get("kok_talep_id") == kok_tid or f"[{kok_tid}]" in t_baslik):
                print(f"   [i] Bu kök talep ({kok_tid}) için açık {kaynak} talebi zaten var: {t['id']} — mükerrer açılmadı.")
                return t["id"]
            if t_baslik.startswith(anahtar_gorev):
                print(f"   [i] Açık {kaynak} talebi zaten var: {t['id']} — mükerrer kayıt açılmadı.")
                return t["id"]

        # 3. Devre Kesici (Circuit Breaker) & Sınırlı Telafi Zinciri Kontrolü
        zincir = 1
        if kok_tid:
            k_talep = MT.getir(kok_tid) or {}
            zincir = int(k_talep.get("telafi_zincir") or 0) + 1
            if zincir >= (RENDER_MAX_REMEDIATION if kaynak in ("RENDER", "HİJYEN") else UAT_MAX_REMEDIATION):
                not_metni = (
                    f"Otomatik {kaynak} telafi sınırı aşıldı ({zincir}/{UAT_MAX_REMEDIATION}). "
                    f"'{task['id']}' görevi yine başarısız oldu; Devre Kesici panoyu duraklattı."
                )
                MT.guncelle(kok_tid, durum="INSAN_GEREKLI", studio_notu=not_metni)
                if task.get("talep_id") and task["talep_id"] != kok_tid:
                    MT.guncelle(task["talep_id"], durum="INSAN_GEREKLI", studio_notu=not_metni)

                # Devre kesici: panoyu duraklat ve audit kaydı düş
                B.request("pause", f"devre_kesici:{kok_tid}", kaynak="kalite")
                B.audit("kalite", "devre_kesici_tetiklendi", talep_id=kok_tid,
                        detay={"zincir": zincir, "gorev": task["id"], "kaynak": kaynak, "neden": neden})
                print(f"\n   ⛔ [DEVRE KESİCİ DEVREYE GİRDİ] {kok_tid} için telafi sınırı aşıldı ({zincir} deneme).")
                print(f"      Pano otomatik DURAKLATILDI. Sonsuz hata/talep döngüsü engellendi.")
                print(f"      İncelemeden sonra panoyu sürdürmek için web panelinden '▶ Sürdür' veya './basla.sh --surdur' yapabilirsiniz.\n")
                return None

        # 4. Yeni telafi talebi oluştur
        kok_etiket = f"[{kok_tid}] " if kok_tid else ""
        baslik = f"[{kaynak}] {kok_etiket}{task['id']} {neden} başarısız: {task.get('title', '')[:70]}"
        aciklama = (
            f"Deterministik kalite kapısı '{task['id']}' görevinde "
            f"{neden} başarısızlığı tespit etti.\n\nSon çıktı satırları:\n```\n{(uat_cikti or '').strip()[-sinir:]}\n```"
        )
        yeni = MT.yeni_talep("HATA", baslik, aciklama, oncelik="YUKSEK", sayfa_url="/")
        
        # Zincir derinliği ve kök talep bağlantısını kaydet
        data2 = MT.load_data()
        for t in data2.get("talepler", []):
            if t["id"] == yeni["id"]:
                t["telafi_zincir"] = zincir
                t["kok_talep_id"] = kok_tid or task.get("talep_id")
                t["kaynak_gorev"] = task["id"]
        MT.save_data(data2)

        if kok_tid:
            MT.guncelle(kok_tid, telafi_zincir=zincir)

        print(f"   📥 [OTOMATİK TALEP] {yeni['id']} havuza eklendi (zincir {zincir}/{UAT_MAX_REMEDIATION}): {baslik[:70]}")
        return yeni["id"]
    except Exception as e:
        print(f"   [UYARI] UAT talebi otomatik açılamadı: {e}", file=sys.stderr)
        return None


def _proje_import_taramasi(sprint_id: str) -> None:
    """Sprint bitince TÜM kaynakta çözülemeyen/olmayan adlı import taraması (#309): görev bazlı kapı yalnız değişen dosyalara baktığı için
    başka görevin yazdığı dosyadaki uyumsuzluk (ör. getDevelopers ≠ getDeveloperList) ortam açılana dek görünmüyordu. Bulgu varsa tek [BUILD] talebi açılır."""
    try:
        import kalite_kapilari as K
        import musteri_talepleri as MT
        kok = ROOT / "workspace" / "src"
        if not kok.is_dir():
            return
        dosyalar = [str(p.relative_to(ROOT)) for p in kok.rglob("*")
                    if p.is_file() and p.suffix in K.SRC_FILE_EXTS and not any(x in p.parts for x in ("node_modules", ".nuxt", ".output", "dist", ".git"))]
        hatalar = K.import_cozumleme_hatalari(dosyalar) + K.sozdizimi_hatalari(dosyalar)
        if not hatalar:
            return
        if any((t.get("baslik") or "").startswith("[BUILD] TARAMA") and t.get("durum") not in ("COZULDU", "CANLIDA", "IPTAL") for t in MT.load_data().get("talepler", [])):
            return
        print(f"\n   ⚠️  [PROJE İMPORT TARAMASI] {len(hatalar)} çözülemeyen/olmayan import:")
        for h in hatalar[:6]:
            print(f"         - {h}")
        _auto_talep_uat({"id": f"TARAMA-{sprint_id}", "title": "proje geneli import taraması", "role": "web_engineer", "description": ""},
                        "\n".join(hatalar[:40]), kaynak="BUILD", neden="proje geneli import taraması")
    except Exception as e:                                                  # noqa: BLE001
        print(f"   [uyarı] proje import taraması: {e}", file=sys.stderr)


def render_kapisi_kostur(task: dict) -> str:
    """Canlı sistem gerektiren görevlerde (UAT, ziyaretçi testi) sayfaların tarayıcıda GERÇEKTEN çizildiğini doğrular
    (scripts/render_kapisi.mjs). Başarısızlık mevcut talep/telafi akışına girer. Dönen metin görev notuna eklenir. Issue #217."""
    if not B.needs_live(task):
        return ""
    betik = resolve_script("render_kapisi.mjs")
    if not betik.exists():
        return ""
    print(f"\n   🖥️  [RENDER KAPISI] {task['id']} · sayfalar tarayıcıda çiziliyor mu?")
    try:
        res = subprocess.run(["node", str(betik)], cwd=ROOT, capture_output=True, text=True, timeout=240)
    except Exception as e:
        print(f"   ⚠️  Render kapısı çalıştırılamadı: {e}")
        return ""
    cikti = (res.stdout or "").strip()
    if res.returncode == 3:
        ortam = [ln.strip() for ln in cikti.splitlines() if "ORTAM HATALI" in ln]
        print("   ⏭️  " + (ortam[0] if ortam else (cikti.splitlines()[-1] if cikti else "render kapısı atlandı")))
        return "render kapısı atlandı" + (" (ortam hatalı: uygulama servis edilmiyor)" if ortam else "")
    if res.returncode == 0:
        print("   ✅ [RENDER BAŞARILI] " + (cikti.splitlines()[-1].strip() if cikti else ""))
        return "render kapısı geçti"
    print("   ⚠️  [RENDER BAŞARISIZ] Sayfalar doğru çizilmiyor:")
    print("      " + "\n      ".join(cikti.splitlines()[-16:]))
    not_ = "render kapısı başarısız (workspace/docs/render_raporu.md)"
    tid = _auto_talep_uat(task, cikti, kaynak="RENDER", neden="tarayıcıda çizim doğrulaması", sinir=4000)
    return not_ + (f"; telafi {tid} talebine devredildi" if tid else "")


def verify_task_execution(task: dict, sprint: dict, interactive: bool = False) -> str:
    """Önce render kapısı (UAT/ziyaretçi görevleri), sonra rol bazlı doğrulama."""
    render = render_kapisi_kostur(task)
    diger = _verify_task_execution_core(task, sprint, interactive)
    return "; ".join(x for x in (render, diger) if x)


def is_mobile_task(task: dict) -> bool:
    """Görevin veya bağlı talebin mobil (Flutter/Android/iOS) kapsamda olup olmadığını tespit eder."""
    title = task.get("title", "") or task.get("baslik", "")
    desc = task.get("description", "") or task.get("aciklama", "")
    role = task.get("role", "") or task.get("rol", "")
    full_text = f"{title} {desc} {role}".lower()

    if role in ("mobile_developer", "mobile_engineer"):
        return True

    # 1. Çıktılarda veya kaynaklarda mobil dizini var mı?
    outputs = task.get("outputs") or task.get("ciktilar") or []
    if isinstance(outputs, str):
        try:
            outputs = json.loads(outputs)
        except Exception:
            outputs = [outputs]
    if any("src/mobile" in str(o) or "mobile" in str(o) for o in outputs):
        return True

    # 2. Bağlı talep analizi
    tid = task.get("talep_id")
    if tid:
        try:
            try:
                import musteri_talepleri as MT
            except ImportError:
                from scripts import musteri_talepleri as MT
            talep = MT.getir(tid) or {}
            talep_metin = (talep.get("baslik", "") + " " + talep.get("aciklama", "")).lower()
            full_text += " " + talep_metin
            if talep.get("gorevli_rol") in ("mobile_developer", "mobile_engineer"):
                return True
            if any(w in talep_metin for w in ("mobil", "mobile", "flutter", "android", "ios", "apk")):
                return True
        except Exception:
            pass

    # 3. Bağımlı görevler analizi
    deps = task.get("depends_on") or task.get("bagimlilik") or []
    if isinstance(deps, str):
        try:
            deps = json.loads(deps)
        except Exception:
            deps = [deps]
    for dep_id in deps:
        try:
            dep_task = B.task_get(dep_id) if hasattr(B, "task_get") else None
            if not dep_task and hasattr(B, "task_summary"):
                dep_task = B.task_summary(dep_id)
            if dep_task:
                dep_role = dep_task.get("role", "") or dep_task.get("rol", "")
                if dep_role in ("mobile_developer", "mobile_engineer"):
                    return True
                dep_title = dep_task.get("title", "") or dep_task.get("baslik", "")
                dep_desc = dep_task.get("description", "") or dep_task.get("aciklama", "")
                full_text += f" {dep_title} {dep_desc}".lower()
        except Exception:
            pass

    # 4. Git diff analizi (son commit'lerde mobil dizin değişti mi?)
    try:
        diff_files = subprocess.run(["git", "diff", "--name-only", "HEAD~2"], capture_output=True, text=True, timeout=5).stdout
        if any("src/mobile" in ln for ln in diff_files.splitlines()):
            return True
    except Exception:
        pass

    return any(w in full_text for w in ("mobil", "mobile", "flutter", "android", "ios", "apk"))


def _verify_task_execution_core(task: dict, sprint: dict, interactive: bool = False) -> str:
    """QA veya DevOps görevlerinde gerçek yerel ortam doğrulaması yapar veya talimat verir."""
    phase = task.get("phase", "")
    role = task.get("role", "")
    title = task.get("title", "")
    note_parts = []

    # 1. UAT KABUL DENETİMİ (uat_auditor veya UAT görevleri)
    if role == "uat_auditor" or (B.needs_live(task) and "uat" in (title + " " + task.get("description", "")).lower()):
        print(f"\n   🎯 [UAT KABUL DENETİM KAPISI] {task['id']} · {title}")
        is_mobile = is_mobile_task(task)

        # Mobil görevlerde Android emülatörünü aç ve canlı UAT ekran görüntüsü yakala
        if is_mobile:
            print(f"   📱 [MOBİL UAT DENETİMİ] Mobil görev algılandı; Android emülatörü başlatılıyor ve ekran kanıtı alınıyor...")
            try:
                import mobil_yonetici as MY
                MY.emulatore_baslat(basliksiz=False)
                ok_ss, yol_ss, msg_ss = MY.ekran_goruntusu_al(talep_id=task.get("talep_id"), gorev_id=task.get("id"),
                                                             otomatik_baslat=True, otomatik_guncelle=True)
                if ok_ss and yol_ss:
                    print(f"   📸 [MOBİL KANIT ALINDI] {yol_ss}")
                    note_parts.append(f"mobil UAT ekran görüntüsü alındı ({Path(yol_ss).name})")
                    tid = task.get("talep_id")
                    if tid:
                        kanitlar = B.kanit_listele(talep_id=tid)
                        if kanitlar:
                            k = kanitlar[0]
                            gorseller = k.get("ekran_goruntuleri") or []
                            if yol_ss not in gorseller:
                                gorseller.append(yol_ss)
                                conn = B.db_conn()
                                conn.execute("UPDATE cozum_kanitlari SET ekran_goruntuleri = ? WHERE id = ?",
                                             (json.dumps(gorseller, ensure_ascii=False), k["id"]))
                                conn.commit()
                                conn.close()
                        else:
                            B.kanit_ekle(
                                talep_id=tid,
                                gorev_id=task["id"],
                                baslik=title,
                                sorun=task.get("description", "Mobil geliştirme görevi"),
                                cozum="Mobil geliştirme ve UAT kabul denetimi tamamlandı.",
                                sonuc="DOĞRULANDI",
                                teknik_detay=f"Canlı Android emülatöründe doğrulandı: {yol_ss} ({msg_ss})",
                                musteri_ozeti="Mobil uygulama geliştirildi ve canlı Android emülatöründe test edilerek doğrulandı.",
                                ekran_goruntuleri=[yol_ss],
                                kaynak="uat_auditor"
                            )
                else:
                    print(f"   ⚠️  Mobil ekran görüntüsü alınamadı: {msg_ss}")
            except Exception as e_mob:
                print(f"   ⚠️  Mobil UAT denetim hatası: {e_mob}")

        # Web UAT denetimini yalnızca mobil olmayan (web) görevlerde koştur
        if not is_mobile:
            uat_script = resolve_script("uat_live_audit.mjs")
            if uat_script.exists():
                print(f"   🚀 Canlı UAT denetimi yürütülüyor ({uat_script.relative_to(ROOT)})...")
                try:
                    res = subprocess.run(["node", str(uat_script)], cwd=ROOT, capture_output=True, text=True, timeout=30)
                    if res.returncode == 0:
                        print("   ✅ [UAT BAŞARILI] Canlı sistem ve kullanıcı yolculukları %100 doğrulandı!")
                        note_parts.append("canlı UAT kabul testleri geçti")
                    else:
                        print(f"   ⚠️  [UAT BAŞARISIZ] Canlı sistemde kullanıcı kabul hatası tespit edildi!")
                        if res.stdout:
                            print("      " + "\n      ".join(res.stdout.strip().splitlines()[-8:]))
                        note_parts.append("canlı UAT hata tespit edildi")
                        telafi_tid = _auto_talep_uat(task, res.stdout)
                        if telafi_tid:
                            note_parts.append(f"telafi {telafi_tid} talebine devredildi")
                except Exception as e:
                    print(f"   ⚠️  UAT çalıştırılamadı: {e}")
                    note_parts.append("uat çalıştırılamadı")
        else:
            print("   📱 [MOBİL UAT] Mobil görev tamamlandı; web UAT denetimi (uat_live_audit) atlandı.")
        return "; ".join(note_parts) if note_parts else ""

    # 2. TEST FAZI DOĞRULAMASI (3 Aşamalı Kalite Kapısı)
    elif phase == "test" or role == "qa_lead":
        print(f"\n   🔍 [DOĞRULAMA KAPISI - 3 AŞAMALI KALİTE] {task['id']} · {title}")
        desc_lower = (task.get("description", "") + " " + title).lower()
        outputs_str = " ".join(task.get("outputs", []))

        rel_dir = None
        test_cmd = None
        install_cmd = None

        if "backend" in desc_lower or "backend" in outputs_str or "api" in desc_lower:
            rel_dir = "workspace/src/backend"
            test_cmd = "npm test"
            install_cmd = "npm install"
        elif "web" in desc_lower or "frontend" in desc_lower or "ssr" in desc_lower:
            rel_dir = _uygulama_dizini()
            test_cmd = "npm test"
            install_cmd = "yarn install --ignore-engines || npm install"
        elif "mobile" in desc_lower or "flutter" in desc_lower:
            rel_dir = "workspace/src/mobile"
            test_cmd = "flutter test"
            install_cmd = "flutter pub get"

        if rel_dir:
            target_path = ROOT / rel_dir
            if target_path.exists():
                has_modules = (target_path / "node_modules").exists() or (rel_dir.endswith("mobile") and (target_path / ".dart_tool").exists())
                if not has_modules:
                    print(f"   ⚠️  DİKKAT: '{rel_dir}' dizininde bağımlılıklar henüz kurulu değil.")
                    print(f"       👉 Kurulum Komutu : cd {rel_dir} && {install_cmd}")
                    print(f"       👉 Test Komutu     : cd {rel_dir} && {test_cmd}")
                    if interactive:
                        ans = input(f"   [?] Bağımlılıkları kurup testleri koşturmak ister misiniz? (e/h): ").strip().lower()
                        if ans == "e":
                            print(f"   📦 Kuruluyor ({install_cmd})...")
                            subprocess.run(install_cmd, shell=True, cwd=target_path)
                            has_modules = (target_path / "node_modules").exists()
                    else:
                        note_parts.append(f"bağımlılık eksik: cd {rel_dir} && {install_cmd}")

                if has_modules:
                    # Aşama 1: Statik Tip Kontrolü (Type Check)
                    if (target_path / "tsconfig.json").exists():
                        print(f"   [1/3] Statik Tip Kontrolü (TypeScript)...")
                        type_res = subprocess.run("npx tsc --noEmit", shell=True, cwd=target_path, capture_output=True, text=True, timeout=45)
                        if type_res.returncode == 0:
                            print(f"         ✅ Tip denetimi hatasız.")
                        else:
                            print(f"         ⚠️  Tip uyarıları/hataları tespit edildi.")

                    # Aşama 2: Birim ve Entegrasyon Testleri
                    run_now = False
                    if interactive:
                        ans = input(f"   [2/3] Birim testleri ({test_cmd}) çalıştırmak istiyor musunuz? (e/h): ").strip().lower()
                        run_now = (ans == "e")
                    else:
                        run_now = True

                    if run_now:
                        print(f"   [2/3] Testler koşturuluyor: cd {rel_dir} && {test_cmd}...")
                        try:
                            res = subprocess.run(test_cmd, shell=True, cwd=target_path, capture_output=True, text=True, timeout=60)
                            if res.returncode == 0:
                                print(f"         ✅ [BAŞARILI] Tüm birim ve entegrasyon testleri geçti!")
                                note_parts.append("yerel testler geçti")
                            else:
                                print(f"         ⚠️  [TEST UYARISI] Bazı testler başarısız (exit {res.returncode}).")
                                if res.stdout:
                                    print("            " + "\n            ".join(res.stdout.strip().splitlines()[-6:]))
                                note_parts.append("yerel test inceleme bekliyor")
                        except Exception as e:
                            print(f"   ⚠️  Test koşturulamadı: {e}")
                            note_parts.append("test koşturulamadı")

                    # Aşama 3: UAT ve Kullanıcı Yolculuğu Hazırlığı
                    print(f"   [3/3] UAT & Canlı Senaryo Denetimi hazır.")
            else:
                print(f"   ℹ️  Hedef dizin henüz oluşmamış: {rel_dir}")

    # 3. DEPLOY FAZI DOĞRULAMASI
    elif phase == "deploy" or role == "devops_engineer":
        print(f"\n   🐳 [DEVOPS DAĞITIM DOĞRULAMA] {task['id']} · {title}")
        compose_file = ROOT / "workspace/infra/docker-compose.yml"
        if compose_file.exists():
            print("       👉 Docker Servisleri : cd workspace/infra && docker compose up -d")
            if interactive:
                ans = input("   [?] Docker compose yapılandırması doğrulansın mı? (e/h): ").strip().lower()
                if ans == "e":
                    res = subprocess.run("docker compose config", shell=True, cwd=ROOT / "workspace/infra", capture_output=True, text=True)
                    if res.returncode == 0:
                        print("   ✅ Docker compose dosyası geçerli!")
                        note_parts.append("docker compose doğrulandı")
                    else:
                        print(f"   ⚠️ Docker compose hatası: {res.stderr[:200]}")
                        note_parts.append("docker config kontrolü gerekli")
            else:
                note_parts.append("altyapı konfigürasyonu hazır")

    return "; ".join(note_parts) if note_parts else ""


def _uygulama_dizini() -> str:
    """Web uygulaması dizini: planlama.dizinler.uygulama (varsayılan workspace/src/web) — bkz. scripts/uygulama_dizini.py."""
    try:
        import uygulama_dizini as UD
        return UD.dizin(_studio_config()[1])
    except Exception:
        return "workspace/src/web"


def print_sprint_action_summary(sprint: dict):
    """Sprint tamamlandığında terminale canlı test için eylem rehberi basar (projeden bağımsız: live.ports + yerel_ortam.sh)."""
    sid = sprint.get("id", "S?")
    sname = sprint.get("name", "")
    print("\n" + "=" * 70)
    print(f"  🚀 SPRINT {sid} TAMAMLANDI — GELİŞTİRİCİ CANLI TEST REHBERİ")
    print(f"  📦 {sname}")
    print("=" * 70)
    betik = next((p for p in ("workspace/yerel_ortam.sh", "yerel_ortam.sh") if (ROOT / p).is_file()), None)
    try:
        portlar = list(B.live_ports())
    except Exception:
        portlar = []
    if betik:
        print("  Canlı sistemi yerel terminalinizde test etmek için:\n")
        print(f"  1. Yerel ortamı başlatın: ./{betik}   (ya da panel → 🖥 Yerel Ortam)")
        for p in portlar:
            print(f"     👉 http://localhost:{p}")
        print("  2. Otomatik testler: uygulama dizininde `npm test` / `pnpm test` (package.json scripts)")
    else:
        print("  workspace/yerel_ortam.sh henüz yok; pano görevi (devops) üretince yerel ortam panelden başlatılabilir.")
    print("=" * 70 + "\n")


def _kalite_cfg() -> dict:
    """studio.config.json -> kalite: {kritik_rotalar: [{ad, isaretler: [...]}], nuxt_host_kontrolu: bool}. Varsayılan: denetim yok."""
    try:
        return (_studio_config()[1] or {}).get("kalite") or {}
    except Exception:
        return {}


def self_healing_code_check(target: str) -> tuple[bool, str]:
    """Üretilen kodun derlenebilirliğini ve (config'te tanımlıysa) kritik rotaların sağlamlığını denetler. Projeye özel sabit kural içermez."""
    target_path = ROOT / target
    if not target_path.exists():
        return True, ""
    kcfg = _kalite_cfg()

    # 1. Backend Denetimleri
    if "backend" in target:
        # A) Kritik Rota Regresyon Denetimi — yalnız kalite.kritik_rotalar tanımlıysa
        app_ts = target_path / "src/app.ts"
        rotalar = kcfg.get("kritik_rotalar") or []
        if rotalar and app_ts.exists():
            content = app_ts.read_text(encoding="utf-8")
            eksik = [r.get("ad", "?") for r in rotalar if not any(i in content for i in (r.get("isaretler") or []))]
            if eksik:
                return False, (f"Regresyon Hatası: Önceki sprintlerin kritik rotaları silinmiş: {', '.join(eksik)}. "
                               f"app.ts dosyasında bu rotalar korunmalıdır (kalite.kritik_rotalar).")

        # B) TypeScript Derleme Denetimi
        if (target_path / "tsconfig.json").exists() and (target_path / "node_modules").exists():
            try:
                res = subprocess.run("npx tsc --noEmit", shell=True, cwd=target_path, capture_output=True, text=True, timeout=40)
                if res.returncode != 0:
                    err_lines = [l for l in res.stdout.splitlines() if "error TS" in l][:6]
                    if err_lines:
                        return False, "TypeScript Derleme Hatası:\n" + "\n".join(err_lines)
            except Exception:
                pass

    # 2. Frontend Denetimleri — nuxt.config.* içeren her dizin; host kontrolü yalnız kalite.nuxt_host_kontrolu açıksa
    elif kcfg.get("nuxt_host_kontrolu"):
        for nuxt_cfg in sorted(target_path.glob("nuxt.config.*")):
            content = nuxt_cfg.read_text(encoding="utf-8")
            if "127.0.0.1" not in content and "devServer" not in content:
                return False, f"Yapılandırma Uyarısı: {nuxt_cfg.name} içinde devServer host '127.0.0.1' olarak tanımlanmalıdır (IPv6 HMR çakışmasını önlemek için)."

    return True, ""


KOTA_BEKLEME_SN = int(os.getenv("STUDIO_KOTA_BEKLEME_SN", "0"))      # 0 = sınırsız: onay gelene dek koşucu çıkmaz (#289)


def kota_onayi_bekle(tahmin: float, azami_sn: int | None = None, aralik: float = 5.0) -> bool:
    """Bütçe/kota onayı beklenirken koşucu ÇIKMAZ: kota açılınca (onay ya da gece sıfırlanması) True döner ve iş sürer.
    stop/force bayrağı ya da azami süre dolarsa False (koşucu çıkar). Issue #215."""
    azami = KOTA_BEKLEME_SN if azami_sn is None else azami_sn
    bas = time.time()
    son_hatirlat = bas
    while azami <= 0 or time.time() - bas < azami:
        time.sleep(aralik)
        if B.is_set("stop") or B.is_set("force"):
            print("\n[DURDURULDU] kota onayı beklenirken durdurma isteği alındı.")
            return False
        izin, _ = B.ledger_check(tahmin)
        if izin:
            print("\n[✓] Kota onaylandı/açıldı; iş kaldığı yerden sürüyor.")
            return True
        if time.time() - son_hatirlat > 600:
            print("[⏸ KOTA ONAYI BEKLENİYOR] (panel → kota onayı ya da ./basla.sh --onayla)")
            son_hatirlat = time.time()
    print("\n[!] Kota onayı zaman aşımına uğradı; koşucu çıkıyor.")
    return False


def _pending_control(task_id: str) -> str:
    """İki çağrı ARASINDA bakılan kontrol bayrakları.

    stop/force/goto her zaman keser; skip yalnızca bu görevi hedefliyorsa
    keser (başka bir kuyruktaki görevi atlamak koşanı kesmeyi gerektirmez).
    """
    if B.is_set("stop"):
        return "stop"
    if B.is_set("force"):
        return "force"
    if B.is_set("goto"):
        return "goto"
    if B.value_of("skip") == task_id:
        return "skip"
    return ""


_GIRDI_RX = re.compile(r"Girdi:\s*([^\n]+)")
_OKUNAMADI_RX = re.compile(r"(okunamad[ıi]|okuma izni|okuyamad[ıi]m|erişim izni yok|erişemedim|could not read|cannot read)", re.I)
GIREDI_TOPLAM_LIMIT = 260_000
GIREDI_DOSYA_LIMIT = 70_000


def mevcut_cikti_dosyalari(ciktilar, root: Path | None = None, azami: int = 6) -> list[Path]:
    """Görevin çıktıları arasında ZATEN VAR olan dosyalar (dizin değil; yalnız workspace/ altı). Araçsız rol bunları göremeden
    sıfırdan yazıp mevcut ayarları ezmesin diye göreve girdi olarak verilir (issue #227)."""
    root = (root or ROOT).resolve()
    ws = root / "workspace"
    out: list[Path] = []
    for c in ciktilar or []:
        if not isinstance(c, str) or c.endswith("/"):
            continue
        try:
            p = (root / c).resolve()
            p.relative_to(ws)
        except (ValueError, OSError):
            continue
        if p.is_file() and p not in out and p.suffix.lower() not in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".lock", ".sqlite", ".db"):
            out.append(p)
    return out[:azami]


def gorev_girdileri(description: str, root: Path | None = None, ciktilar=None) -> str:
    """Görev açıklamasındaki `Girdi: yol1, yol2` satırlarını (dosya, dizin veya glob; yalnız workspace/ altı)
    göreve GÖREV GİRDİSİ olarak okur. Araçsız roller de bu içeriği doğrudan görür (boyut sınırlı)."""
    root = (root or ROOT).resolve()
    ws = root / "workspace"
    dosyalar: list[Path] = []
    for m in _GIRDI_RX.finditer(description or ""):
        for y in m.group(1).split(","):
            y = y.strip().strip("`").rstrip(".")
            if not y:
                continue
            adaylar = sorted(root.glob(y)) if "*" in y else [root / y]
            for p in adaylar:
                try:
                    p = p.resolve()
                    p.relative_to(ws)
                except (ValueError, OSError):
                    continue
                if p.is_dir():
                    dosyalar += [f for f in sorted(p.rglob("*")) if f.is_file() and f.suffix in (".md", ".json", ".txt", ".html")
                                 and not f.name.startswith("_")][:25]
                elif p.is_file():
                    dosyalar.append(p)
    mevcut = [f for f in mevcut_cikti_dosyalari(ciktilar, root) if f not in dosyalar]
    gorulen, bloklar, toplam = set(), [], 0
    for f in dosyalar + mevcut:
        if f in gorulen:
            continue
        gorulen.add(f)
        etiket = "MEVCUT ÇIKTI DOSYASI" if f in mevcut else "GÖREV GİRDİSİ"
        metin = f.read_text(encoding="utf-8", errors="replace")
        if f in mevcut and len(metin) > 40_000:                 # kesik içerikle yeniden yazım dosyayı bozar: büyük dosya girdiye alınmaz
            bloklar.append(f"===== {etiket} ATLANDI (büyük dosya, {len(metin)//1000} KB): {f.relative_to(root)} — dosyayı baştan yazma, yalnız gerekli değişikliği küçük parçalarla yap =====")
            continue
        metin = metin[:GIREDI_DOSYA_LIMIT]
        if toplam + len(metin) > GIREDI_TOPLAM_LIMIT:
            bloklar.append(f"===== {etiket} ATLANDI (boyut sınırı): {f.relative_to(root)} =====")
            continue
        toplam += len(metin)
        bloklar.append(f"===== {etiket}: {f.relative_to(root)} =====\n{metin}")
    if not bloklar:
        return ""
    metin_son = ("\n".join(bloklar) + "\n\nYukarıdaki GÖREV GİRDİLERİ sana verilmiştir ve okunabilirdir. Bunları 'okunamadı/okuma izni yok' diye "
                 "varsayımla geçiştirme; kullan. Gerçekten eksik bir girdi varsa çıktının ilk satırına `GİRDİ-EKSİK: <yol>` yaz.\n")
    if mevcut:
        metin_son += ("'MEVCUT ÇIKTI DOSYASI' blokları, üreteceğin dosyaların ŞU ANKİ hâlidir. Dosyayı SIFIRDAN YAZMA: yalnız görevin gerektirdiği değişikliği yap, "
                      "diğer tüm ayarları, import'ları, alanları ve yapılandırmayı olduğu gibi koru; dosyanın tamamını güncel hâliyle eksiksiz döndür.\n")
    return metin_son


def _girdi_beyani_hatasi(description: str, output: str) -> bool:
    """Görev girdileri (Girdi:) verilmişken çıktı 'okunamadı/okuma izni yok' ya da GİRDİ-EKSİK beyanı taşıyorsa True."""
    if "Girdi:" not in (description or ""):
        return False
    for ln in (output or "").splitlines():
        t = ln.strip()
        if t.startswith("GİRDİ-EKSİK"):
            return True
        if (t.startswith(">") or "Varsayım" in t) and _OKUNAMADI_RX.search(t):
            return True
    return False


class _OnarimHata(RuntimeError):
    pass


def _onarim_calistir(ON, task, sprint, agent, backend, model, effort, pre_task_git, board) -> str:
    """Onarım döngüsünü koşturur; görev notuna eklenecek kısa özeti döner (issue #247)."""
    etiket = ON.etiket(task)
    gercek_kapi = ON.kapi(etiket, ROOT)
    kapi_f = gercek_kapi or (lambda tur: (tur > 0, ""))                  # etiketsiz (müşteri) talep: kapı yok, tek tur
    azami = ON.TUR_VARSAYILAN if gercek_kapi else 1
    print(f"     [onarım] kapalı döngü: kapı={etiket or '—'}, azami tur={azami}, araçlı ajan ({backend})")

    def ajan_cagir(tur, kanit):
        act = _pending_control(task["id"])
        if act:
            raise CallAborted(f"{task['id']} '{act}' isteğiyle kesildi.")
        sistem, kullanici = ON.istem(task, etiket, kanit, tur, azami)
        once_snap = _kalite_snapshot()
        butunluk = ON.butunluk_anlik(ROOT)
        meta = {"seq": _trace_seq(), "role": task["role"], "title": agent["title"], "target": f"onarim-tur{tur}",
                "backend": backend, "model": model, "tools": ON.ARACLAR, "task": task["id"], "sprint": sprint["id"]}
        try:
            yanit = query_claude(sistem, kullanici, backend, model, effort, meta, ON.ARACLAR, model_bekle=True)
        except RuntimeError as e:
            raise _OnarimHata(f"onarım çağrısı başarısız: {e}")
        ozet = (yanit or "").strip().splitlines()
        print("     [onarım] ajan özeti: " + (" ".join(ozet[-4:])[:400] if ozet else "—"))
        geri = ON.kapsam_denetle(ROOT, once_snap)
        if geri:
            print(f"     [!] workspace dışı değişiklik geri alındı: {', '.join(geri[:6])}", file=sys.stderr)
        bozulan = ON.butunluk_denetle(ROOT, butunluk)
        if bozulan:
            print(f"     [!] ÇERÇEVE dosyası değişti ({', '.join(bozulan[:4])}); studio_updater ile geri yükleniyor.", file=sys.stderr)
            try:
                subprocess.run([sys.executable, str(ROOT / "scripts" / "studio_updater.py"), "--uygula", "--force"], cwd=ROOT, capture_output=True, timeout=120)
            except Exception:
                pass

    acik_bulgu = ""
    if task.get("talep_id") and uat_karari(ROOT / "workspace" / "docs" / f"uat_kabul_raporu_{task['talep_id']}.md") == "RED":
        acik_bulgu = ON.uat_bulgulari(task["talep_id"], ROOT)
    sonuc = ON.dongu(kapi_f, ajan_cagir,
                     kontrol_noktasi=lambda tur: git_auto_commit(f"studio: onarım kontrol noktası — {task['id']} tur {tur}"),
                     azami_tur=azami, acik_bulgu=acik_bulgu)
    d, t = sonuc["durum"], sonuc["tur"]
    if d == "zaten_gecti":
        task["onarim_muaf"] = True          # kapı geçiyordu ve açık bulgu yok: kaynak değişmedi diye [KAYNAK] hatası sayılmaz (#269)
    B.audit("engine", "onarim", gorev_id=task["id"], detay={"durum": d, "tur": t, "kapi": etiket})
    return {"zaten_gecti": "onarım: kapı zaten geçiyordu", "cozuldu": f"onarım: çözüldü (tur {t})",
            "cozulemedi": f"onarım: {t} turda çözülemedi"}[d]


def execute_task(org: dict, task: dict, sprint: dict, brief: str, board: dict,
                 interactive: bool = False) -> bool:
    """Panodaki tek bir görevi yürütür. Başarılıysa True."""
    role_id = task["role"]
    if role_id == "frontend_engineer" and not any(a["id"] == "frontend_engineer" for a in org["hierarchy"]):
        role_id = "web_engineer"
    agent = next((a for a in org["hierarchy"] if a["id"] == role_id), None)
    if agent is None:
        agent = synthesize_role(org, role_id)
    if agent is None:
        B.mark(board, task["id"], B.FAILED, f"rol bulunamadı: {task['role']}")
        git_auto_commit(f"studio: görev FAILED — {task['id']}")
        return False

    override = B.motor_override(task["id"])
    backend, model, effort, tools = resolve_engine(agent, override)
    print(f"\n---> [{sprint['id']}] {task['id']} · {task['title']}")
    print(f"     rol={task['role']} faz={task['phase']} {backend}/{model or 'varsayılan'}")
    if override:
        print(f"     [motor] {override['hedef']} override → "
              f"{backend}/{model or 'varsayılan'} effort={effort}")

    # Görev, rolün şemadaki girdilerini + görev tanımını alır.
    try:
        inputs_text = collect_inputs(agent, strict=False)
    except FileNotFoundError as e:
        B.mark(board, task["id"], B.BLOCKED, str(e))
        git_auto_commit(f"studio: görev BLOCKED — {task['id']}")
        print(f"     [!] {e}", file=sys.stderr)
        return False

    inputs_text += "\n\n" + gorev_girdileri(task.get("description", ""), ciktilar=task.get("outputs"))
    try:
        inputs_text += uat_kaniti_topla(task)
    except Exception as e:
        print(f"     [uyarı] UAT kanıtı toplanamadı: {e}")
    task_brief = (
        f"\n--- BU GÖREV ---\n"
        f"Sprint: {sprint['id']} — {sprint['name']}\n"
        f"Sprint hedefi: {sprint.get('goal', '—')}\n"
        f"Görev: {task['title']}\n"
        f"Açıklama: {task.get('description', '—')}\n"
        f"Faz: {task['phase']}\n"
        f"Yalnızca bu görevin kapsamındaki işi yap; sprint dışına taşma.\n"
    )
    # Geliştirme görevlerinde geçmiş düzeltmelerin korunması zorunludur.
    if task.get("phase") == "develop":
        task_brief += REGRESSION_GUARD_RULE + ENV_HYGIENE_RULE + SEO_INTEGRITY_RULE

    if task.get("role") == "uat_auditor":
        if is_mobile_task(task):
            task_brief += (
                "\n\n===== MOBİL UAT KABUL DENETİMİ (ZORUNLU TALİMAT) =====\n"
                "Bu görev bir MOBİL UYGULAMA (Flutter/Android/iOS) geliştirmesini doğrulamaktadır.\n"
                "- ASLA web portlarını (3000/3001) test edip web raporu üretme!\n"
                "- Doğrulama adımlarında `python3 scripts/mobil_yonetici.py screencap` veya `derle-yukle` araçlarını kullan.\n"
                "- Emülatördeki güncel ekran görüntüsünü alıp (`workspace/docs/uat_kanitlari/*.png`) raporuna iliştir.\n"
                "- Raporunu `workspace/docs/uat_kabul_raporu_*.md` dosyasına MOBİL kabul kriterleri ve ekran kanıtlarıyla yaz.\n"
            )
        else:
            task_brief += (
                "\n\n===== WEB UAT KABUL DENETİMİ (ZORUNLU TALİMAT) =====\n"
                "Bu görev bir WEB UYGULAMASI geliştirmesini doğrulamaktadır.\n"
                "- Canlı web sistemine (port 3000/3001) bağlanarak kabul kriterlerini test et.\n"
            )

    # Kalite kapıları için görev öncesi çalışma ağacı anlığı
    pre_task_git = _kalite_snapshot()

    # Kapalı döngü onarım (issue #247): talebe bağlı geliştirme görevlerinde araçlı ajan çözer, motor aynı kapıyla doğrular
    onarim_notu = ""
    onarim_yapildi = False
    if os.getenv("STUDIO_ONARIM", "1") != "0":
        try:
            import onarim as ON
            if ON.uygun_mu(task):
                onarim_yapildi = True
                onarim_notu = _onarim_calistir(ON, task, sprint, agent, backend, model, effort, pre_task_git, board)
        except _OnarimHata as e:
            B.mark(board, task["id"], B.FAILED, str(e)[:200])
            git_auto_commit(f"studio: görev FAILED — {task['id']}")
            print(f"     [!] {e}", file=sys.stderr)
            return False

    for target in ([] if onarim_yapildi else task["outputs"]):
        act = _pending_control(task["id"])
        if act:
            raise CallAborted(f"{task['id']} '{act}' isteğiyle kesildi.")
        if target in state_of(board).get("done_outputs", []):
            continue
        siblings = [o for o in task["outputs"] if o != target]

        # Artımlı Geliştirme: Hedef dizindeki mevcut kod tabanını ajana besle
        existing_code_block = ""
        target_path = ROOT / target
        if target_path.is_dir() and any(target_path.iterdir()):
            file_list = []
            for p in sorted(target_path.rglob("*")):
                if p.is_file() and not any(ign in str(p) for ign in ["node_modules", ".nuxt", ".git", "dist", ".stale", ".history"]):
                    file_list.append(str(p.relative_to(target_path)))

            core_snippets = []
            for candidate in ["src/app.ts", "package.json", "nuxt.config.ts", "app.vue"]:
                cp = target_path / candidate
                if cp.exists() and cp.is_file():
                    content_preview = cp.read_text(encoding="utf-8", errors="replace")[:2500]
                    core_snippets.append(f"--- {candidate} ---\n{content_preview}")

            if file_list:
                existing_code_block = (
                    f"\n===== MEVCUT KOD TABANI (KORUNACAK VE GENİŞLETİLECEK) =====\n"
                    f"Bu dizinde önceki sprintlerden kalan çalışan şu dosyalar mevcuttur:\n"
                    + "\n".join(f"- {f}" for f in file_list[:40]) + "\n\n"
                    f"Mevcut Çekirdek Yapılandırmalar:\n"
                    + "\n\n".join(core_snippets) + "\n\n"
                    f"KRİTİK TALİMAT: Önceki sprintlerde geliştirilen rotaları, servisleri, modelleri ve paketleri ASLA SİLME!\n"
                    f"Yeni görevi mevcut yapıya ENTEGRE ET ve GENİŞLET (extend). Mevcut rotaları koruyarak yeni rotaları ekle.\n"
                )

        system, user = build_prompts(agent, target, siblings, brief,
                                     inputs_text + task_brief + existing_code_block,
                                     tools=tools)
        meta = {"seq": _trace_seq(), "role": task["role"], "title": agent["title"],
                "target": target, "backend": backend, "model": model,
                "tools": tools, "task": task["id"], "sprint": sprint["id"]}
        try:
            output = query_claude(system, user, backend, model, effort, meta, tools, model_bekle=True)
        except RuntimeError as e:
            B.mark(board, task["id"], B.FAILED, str(e)[:200])
            git_auto_commit(f"studio: görev FAILED — {task['id']}")
            print(f"     [!] {e}", file=sys.stderr)
            return False

        # Girdi okunamadı beyanı: görev girdileri verildiyse çıktının 'okunamadı' diye varsayımla geçiştirmesi kabul edilmez.
        if _girdi_beyani_hatasi(task.get("description", ""), output):
            B.mark(board, task["id"], B.FAILED, "girdi okunamadı beyanı: çıktı yazılmadı (GİRDİ-EKSİK / okunamadı)")
            B.audit("engine", "girdi_beyani", gorev_id=task["id"], detay={"hedef": target})
            git_auto_commit(f"studio: görev FAILED — {task['id']}")
            print(f"     [!] {task['id']}: çıktı girdilerin okunamadığını beyan ediyor; yazılmadı, görev FAILED.", file=sys.stderr)
            return False

        # İyileştirme Motoru: Otomatik hata denetimi ve kendini onarma döngüsü (Self-Healing Loop)
        max_repairs = 2
        for repair_attempt in range(max_repairs + 1):
            files = write_multi_file(target, output) if target.endswith("/") \
                else write_single_file(target, output)

            is_valid, err_msg = self_healing_code_check(target)
            if is_valid:
                for f in files:
                    print(f"     [✓] {f.relative_to(ROOT)}")
                break

            if repair_attempt < max_repairs:
                print(f"     [⚠️  İYİLEŞTİRME MOTORU] Hata tespit edildi, otomatik onarılıyor (Deneme {repair_attempt + 1}/{max_repairs}):")
                print(f"         {err_msg.splitlines()[0]}")
                repair_user = (
                    f"{user}\n\n"
                    f"--- OTOMATİK İYİLEŞTİRME VE DÜZELTME TALEBİ ---\n"
                    f"Ürettiğin kodda şu kritik hata oluştu:\n{err_msg}\n\n"
                    f"Lütfen mevcut çalışan kodu ve paketleri koruyarak yalnızca bu hatayı düzelt ve dosyaları eksiksiz yeniden üret."
                )
                try:
                    output = query_claude(system, repair_user, backend, model, effort, meta, tools, model_bekle=True)
                except Exception as e:
                    print(f"     [!] Onarım çağrısı başarısız: {e}", file=sys.stderr)
                    break
            else:
                print(f"     [!] İyileştirme motoru azami denemeye ulaştı: {err_msg[:100]}", file=sys.stderr)
                for f in files:
                    print(f"     [✓] {f.relative_to(ROOT)}")

    # Gerçek ortam doğrulaması / çalıştırma rehberi
    note = verify_task_execution(task, sprint, interactive=interactive)
    if onarim_notu:
        note = "; ".join(x for x in (onarim_notu, note) if x)

    # Deterministik kalite kapıları (regresyon taraması, fix+test, smoke)
    gate_notes = _kalite_kapilari_kostur(task, pre_task_git)
    if gate_notes:
        note = "; ".join([n for n in [note] + gate_notes if n])
        # Başarısız kapılar bulguyu talep havuzuna düşürür (mükerrer korumalı)
        for prefix, kw, nd in (("smoke başarısız", "UAT", "smoke denetimi"),
                               ("derleme başarısız", "BUILD",
                                "derleme/import doğrulaması"),
                               ("kaynak uygulanmadı", "KAYNAK",
                                "kaynak-uygulama doğrulaması"),
                               ("hijyen ihlali", "HİJYEN",
                                "çalışma alanı hijyeni"),
                               ("seo başarısız", "SEO",
                                "teknik SEO bütünlük kapısı")):
            if any(n.startswith(prefix) for n in gate_notes):
                telafi_tid = _auto_talep_uat(task, "; ".join(gate_notes),
                                             kaynak=kw, neden=nd)
                if telafi_tid:
                    note = (note + "; " if note else "") \
                        + f"telafi {telafi_tid} talebine devredildi"

    # Doğrulama başarısızlığı telafi talebine devredildiyse görevi
    # SKIPPED ile kapat: sprint bloklanmaz, telafi sprinti koşabilir.
    uat_devri = ("canlı UAT hata tespit edildi" in note
                 or any(n.startswith(("smoke başarısız", "derleme başarısız",
                                      "kaynak uygulanmadı", "seo başarısız"))
                        for n in gate_notes))
    if uat_devri:
        B.mark(board, task["id"], B.SKIPPED, note=note)
        git_auto_commit(f"studio: görev SKIPPED — {task['id']}")
        print(f"   ⏭️  [TELAFİYE DEVİR] {task['id']} SKIPPED — düzeltme telafi talebi sprintinde yapılacak.")
    else:
        B.mark(board, task["id"], B.DONE, note=note)
        git_auto_commit(f"studio: görev DONE — {task['id']}")
        if not task.get("talep_id") and not uat_devri and GIT_AUTO and (ROOT / ".git").exists():
            try:
                sys.path.insert(0, str(ROOT / "scripts"))
                import canli_dagitim as CD
                dal_adi = CD.gorev_dali_adi(task, cwd=ROOT)
                CD.gorev_dali_birlestir(dal_adi, mesaj=f"feat({task['id'].lower()}): {task.get('title', '')}", cwd=ROOT)
            except Exception:
                pass

    # Müşteri talebi görevi ise durumu otomatik güncelle.
    # UAT telafiye devredildiyse (uat_devri) talep çözülmüş sayılmaz.
    # Başarılı test görevi de talebi doğrudan COZULDU yapmaz: kapanış
    # müşteri onayına bağlıdır (ONAY_BEKLIYOR → müşteri odasında onay).
    if task.get("talep_id"):
        try:
            sys.path.insert(0, str(ROOT / "scripts"))
            import musteri_talepleri as MT
            import importlib
            importlib.reload(MT)
            if not uat_devri:
                # Test görevi veya bu talep için açık başka görev kalmadıysa ONAY_BEKLIYOR yap
                baska_acik_gorev = any(
                    t.get("talep_id") == task["talep_id"]
                    and t.get("id") != task["id"]
                    and t.get("status") not in B.TERMINAL
                    for _, t in B.all_tasks(board)
                )
                oto_kapandi = False
                if not baska_acik_gorev:                      # deterministik kapı talebi: onarım gerçek kapıdan geçti → müşteri onayı/canlı UAT beklenmez (#285)
                    _tk = MT.getir(task["talep_id"]) or {}
                    if (_tk.get("baslik") or "").startswith(("[BUILD]", "[KAYNAK]", "[HİJYEN]")) and "uat" not in (task.get("role") or "").lower():
                        MT.guncelle(task["talep_id"], durum="COZULDU",
                                    studio_notu=f"Telafi görevi {task['id']} gerçek kalite kapısından geçti; talep otomatik kapatıldı.")
                        B.audit("engine", "kapi_talebi_cozuldu", gorev_id=task["id"], detay={"talep": task["talep_id"]})
                        print(f"   ✅ [KAPI TALEBİ] {task['talep_id']} onarım kapıdan geçti → COZULDU (kaynak görevin bağımlıları açılır).")
                        oto_kapandi = True
                if not baska_acik_gorev and not oto_kapandi:
                    karar = None
                    rapor = None
                    if "uat" in (task.get("role") or "").lower():
                        for o in task.get("outputs", []):
                            if o.endswith(".md"):
                                rapor = o
                                karar = uat_karari(ROOT / o)
                                if karar == "RED":
                                    try:
                                        _metin = (ROOT / o).read_text(encoding="utf-8", errors="replace")
                                    except OSError:
                                        _metin = ""
                                    if not uat_red_gecerli(_metin, _UAT_KANIT.get(task["id"])):
                                        print("   ℹ️  [UAT] Ret gerekçesi bu koşuda çalıştırılmış kanıta dayanmıyor (motor kanıtı yeşil) → "
                                              "ret sayılmadı, müşteri onayına sunuluyor.")
                                        karar = None
                                break
                    if karar == "RED":
                        # UAT reddetti: talebi müşteri onayına SUNMA; geliştirmeye
                        # geri dön (yeniden sprint). Döngü sınırı: INSAN_GEREKLI.
                        t_kayit = MT.getir(task["talep_id"]) or {}
                        red_sayisi = uat_red_sayisi(t_kayit.get("gecmis", []))
                        if red_sayisi >= UAT_RED_LIMIT:
                            MT.guncelle(task["talep_id"], durum="INSAN_GEREKLI",
                                        studio_notu=f"UAT {red_sayisi + 1}. kez reddetti "
                                                    f"(rapor: {rapor}) — insan müdahalesi gerekli.")
                        else:
                            MT.guncelle(task["talep_id"], durum="BEKLEMEDE",
                                        studio_notu=f"UAT reddetti (rapor: {rapor}); "
                                                    "bulgular giderilmek üzere yeniden sprinte alınacak.")
                        print(f"   ↩️  [UAT REDDİ] {task['talep_id']} onaya sunulmadı → geliştirmeye döndü ({rapor}).")
                    elif _sistem_talebi_kabul_kapat(MT, task, karar):
                        pass                                                    # sistemin kendi açtığı talep UAT KABUL ile kapandı (#319)
                    else:
                        pr_notu = ""
                        try:
                            sys.path.insert(0, str(ROOT / "scripts"))
                            import canli_dagitim as CD
                            pr_res = CD.talep_pr_olustur(task["talep_id"], cwd=ROOT)
                            if pr_res.get("ok") and pr_res.get("pr_url"):
                                pr_url = pr_res.get("pr_url")
                                pr_notu = f" — PR: {pr_url}"
                                print(f"   🐙 [GITHUB PR] {task['talep_id']} için PR hazır: {pr_url}")
                                B.audit("engine", "talep_pr_hazir", talep_id=task["talep_id"], detay={"pr_url": pr_url})
                        except Exception as e:
                            print(f"   [uyarı] PR hazırlığı atlandı: {e}")

                        MT.guncelle(task["talep_id"], durum="ONAY_BEKLIYOR",
                                    studio_notu=f"Görev {task['id']} tamamlandı{pr_notu} — "
                                                "canlı sistemde doğrulama ve kapanış için müşteri onayı bekleniyor.")
        except Exception:
            pass
    return True


def _talep_beklemeye_al(task: dict) -> None:
    """Kullanıcı tarafından atlanan görevin talebini kuyruğa geri alır."""
    if not task.get("talep_id"):
        return
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        import musteri_talepleri as MT
        if MT.talep_beklemeye_al(task["talep_id"], task["id"]):
            print(f"   ↩ {task['talep_id']} BEKLEMEDE'ye alındı (görev atlandı).")
    except Exception:
        pass


def state_of(board: dict) -> dict:
    return board.setdefault("_runtime", {"done_outputs": []})


def tahmini_gorev_maliyeti(task: dict, varsayilan: float = 0.80) -> float:
    """Sıradaki görev kabaca ne tutar? Son çağrıların ortalamasından kestirilir."""
    f = TRACE_DIR / "index.jsonl"
    costs = []
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines()[-12:]:
            try:
                c = json.loads(line).get("cost_usd")
            except json.JSONDecodeError:
                continue
            if c:
                costs.append(c)
    cagri_basi = sum(costs) / len(costs) if costs else varsayilan
    return round(cagri_basi * max(1, len(task.get("outputs", []))), 4)


def spent_so_far() -> float:
    """Bu projede şimdiye kadar harcanan toplam (studio.db / iz kayıtlarından)."""
    # 1. studio.db'den dene
    try:
        conn = B.db_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT SUM(cost_usd) FROM maliyet_kayitlari")
            row = cur.fetchone()
            if row and row[0] is not None and float(row[0]) > 0:
                return float(row[0])
        finally:
            conn.close()
    except Exception:
        pass

    # 2. JSONL fallback
    f = TRACE_DIR / "index.jsonl"
    if not f.exists():
        return 0.0
    total = 0.0
    for line in f.read_text(encoding="utf-8").splitlines():
        try:
            total += json.loads(line).get("cost_usd") or 0.0
        except json.JSONDecodeError:
            pass
    return total


CANLI_DENEME_ARALIK_SN = 15
CANLI_DENEME_SINIR = 2


def _canli_otomatik_baslat(task: dict) -> bool:
    """Canlı gerektiren görev sırada ve canlı kapalıysa yerel ortamı başlatır (yerel_ortam_yonet + sağlık bekleme).
    Test ortamı ayağa kaldırılırken bayrak ('baslatiliyor') konur, hazır olunca 'hazir', hata verirse 'hata' yazılır (#338).
    STUDIO_CANLI_OTOMATIK=0 kapatır."""
    if os.getenv("STUDIO_CANLI_OTOMATIK", "1") == "0" or not B.live_baslatilabilir():
        return False
    st = run_board.__dict__.setdefault("_canli_oto", {"deneme": 0, "son": 0.0})
    if st["deneme"] >= CANLI_DENEME_SINIR or (st["son"] > 0 and time.time() - st["son"] < CANLI_DENEME_ARALIK_SN):
        return False
    st["deneme"] += 1
    st["son"] = time.time()
    ports_str = ", ".join(str(p) for p in B.live_ports())
    print(f"\n[ORTAM] ⏳ {task['id']} canlı sistem gerektiriyor; yerel test ortamı ayağa kaldırılıyor "
          f"(portlar: {ports_str}, deneme {st['deneme']}/{CANLI_DENEME_SINIR})...")
    B.yerel_ortam_bayrak_yaz("baslatiliyor", {"gorev_id": task["id"], "portlar": list(B.live_ports()), "deneme": st["deneme"]})
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        import onarim as ON
        ok = ON.ortam_hazirla(ROOT)
    except Exception as e:
        ok = False
        print(f"  [!] ortam başlatılamadı: {e}")
    B.audit("engine", "canli_otomatik_baslatma", gorev_id=task["id"], detay={"basarili": bool(ok), "deneme": st["deneme"]})
    if ok and B.live_up():
        st["deneme"] = 0
        B.yerel_ortam_bayrak_yaz("hazir", {"portlar": list(B.live_ports())})
        print(f"  [ORTAM] ✓ Yerel test ortamı hazır (portlar: {ports_str}).")
        return True
    B.yerel_ortam_bayrak_yaz("hata", {"gorev_id": task["id"], "portlar": list(B.live_ports()), "deneme": st["deneme"]})
    print("  [ORTAM] ❌ Yerel test ortamı hazır olmadı / hata verdi (panel → Yerel Ortam log'una bakın).")
    return False


def _ortam_hatasi_devopsa_devret(task: dict, sprint: dict, board: dict) -> None:
    """Canlı test ortamı ayağa kalkmadığında UAT görevini BLOCKED yapar,
    DevOps ekibine (devops_engineer) acil onarım talebi ve görevi açar (issue #338)."""
    hata_metni = ""
    log_f = ROOT / "workspace" / "logs" / "yerel_ortam.log"
    if log_f.is_file():
        try:
            satirlar = log_f.read_text(encoding="utf-8", errors="replace").splitlines()
            hata_metni = "\n".join(satirlar[-25:])
        except OSError:
            pass
    if not hata_metni:
        hata_metni = f"Portlar kapalı: {list(B.live_ports())}. yerel_ortam.sh zaman aşımına uğradı."

    kapali = [str(p) for p, ok in B.live_status().items() if not ok]
    tid = None
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        import musteri_talepleri as MT
        # Halihazırda açık bir ortam hatası talebi var mı?
        mevcut = [t for t in MT.db_tum_talepler() if "[DEVOPS/ORTAM]" in (t.get("baslik") or "") and t.get("durum") not in ("COZULDU", "CANLIDA", "IPTAL")]
        if mevcut:
            tid = mevcut[0]["id"]
        else:
            y_t = MT.yeni_talep(
                tur="HATA",
                baslik=f"[DEVOPS/ORTAM] Canlı test ortamı başlatılamadı: Port {', '.join(kapali)} kapalı",
                aciklama=(
                    f"UAT ve canlı kabul testi sırasında yerel ortam başlatılamadı ({task['id']}).\n"
                    f"Kapalı portlar: {', '.join(kapali)}\n\n"
                    f"Son Log Çıktısı:\n```\n{hata_metni[-800:]}\n```\n\n"
                    "Lütfen yerel_ortam.sh betiğini, paket bağımlılıklarını ve servis yapılandırmasını kontrol edin."
                ),
                oncelik="KRITIK",
                sayfa_url="/"
            )
            tid = y_t.get("id") if isinstance(y_t, dict) else None
            if tid:
                MT.guncelle(tid, gorevli_rol="devops_engineer")
    except Exception as e:
        print(f"  [!] DevOps talebi açılamadı: {e}")

    # Sprint panosuna acil devops_engineer onarım görevi enjekte et
    devops_gid = f"{sprint['id']}-DEVOPS"
    mevcut_gidler = [t["id"] for s in board.get("sprints", []) for t in s.get("tasks", [])]
    if devops_gid not in mevcut_gidler:
        devops_gorev = {
            "id": devops_gid,
            "sprint_id": sprint["id"],
            "title": "[DEVOPS/ORTAM] Yerel test ortamını ve servisleri onar",
            "description": f"UAT için yerel ortam ayağa kaldırılamadı. workspace/yerel_ortam.sh betiğini ve servisleri incele, çalışır duruma getir. Hata: {hata_metni[:200]}",
            "role": "devops_engineer",
            "phase": "fix",
            "outputs": ["workspace/yerel_ortam.sh"],
            "depends_on": [],
            "status": "READY",
            "order": 0,
            "priority": 100,
            "talep_id": tid
        }
        # Başa ekle ki hemen devops ajanı çalışsın
        sprint.setdefault("tasks", []).insert(0, devops_gorev)
        try:
            conn = B.db_conn()
            conn.execute(
                "INSERT OR REPLACE INTO pano_gorevleri (id, sprint_id, baslik, aciklama, rol, phase, ciktilar, bagimlilik, durum, oncelik, sira, talep_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'READY', 100, 0, ?)",
                (devops_gorev["id"], sprint["id"], devops_gorev["title"], devops_gorev["description"],
                 devops_gorev["role"], devops_gorev["phase"], json.dumps(devops_gorev["outputs"]),
                 "[]", devops_gorev.get("talep_id"))
            )
            conn.commit()
            conn.close()
        except Exception:
            pass

    # UAT görevini BLOCKED yap ki UAT takılı kalmasın, panoyu kilitlemesin
    B.mark(board, task["id"], "BLOCKED", f"yerel ortam başlatılamadı — onarım {devops_gid} ile DevOps ekibine devredildi")
    B.save(board)
    B.audit("engine", "ortam_hatasi_devopsa_devredildi", gorev_id=task["id"], detay={"talep_id": tid, "devops_gorev": devops_gid})
    print(f"\n[DEVOPS DEVİR] 🛠️ {task['id']} için canlı ortam açılamadı. Görev BLOCKED yapıldı ve onarım DevOps ekibine devredildi ({devops_gid}).")
    git_auto_commit(f"studio: görev BLOCKED (ortam hatası DevOps'a devredildi) — {task['id']}")


def otomatik_kurtar_ve_temizle(board: dict) -> int:
    """Yarım kalan, çöken veya önceki oturumlarda hata veren (FAILED / BLOCKED)
    görevleri kontrol eder; yetimleri ve geçici API hatası (503 / kapasite / ağ)
    alan görevleri otomatik olarak kurtarıp tekrar sıraya (TODO) alır.
    Çözülmüş veya iptal edilmiş taleplerin görevleri sıraya ALINMAZ.
    Kurtarılan görev sayısını döner.
    """
    changed = False
    kurtarilan = 0
    # 1. Yetim kalan RUNNING görevler
    if B.recover_orphans(board):
        changed = True

    cozulmus_tids = set()
    iptal_tids = set()
    try:
        conn = B.db_conn()
        cur = conn.cursor()
        cur.execute("SELECT id, durum FROM talepler WHERE durum IN ('COZULDU', 'CANLIDA', 'KAPATILDI', 'IPTAL')")
        for r in cur.fetchall():
            d = (r["durum"] or "").upper()
            if d in ("COZULDU", "CANLIDA", "KAPATILDI"):
                cozulmus_tids.add(r["id"])
            elif d == "IPTAL":
                iptal_tids.add(r["id"])
        conn.close()
    except Exception:
        pass

    # 2. FAILED ve BLOCKED görevler (Örn: Model 503 kapasite hatası, geçici ağ hatası)
    for s in board.get("sprints", []):
        for t in s.get("tasks", []):
            tid = t.get("talep_id")
            if tid and tid in cozulmus_tids:
                if t.get("status") != B.DONE:
                    t["status"] = B.DONE
                    t["note"] = "talep çözüldü (mutabakat)"
                    changed = True
                continue
            if tid and tid in iptal_tids:
                if t.get("status") != B.SKIPPED:
                    t["status"] = B.SKIPPED
                    t["note"] = "talep iptal edildi"
                    changed = True
                continue

            if t.get("status") in (B.FAILED, B.BLOCKED):
                old_status = t.get("status")
                note = t.get("note", "")
                t["status"] = B.TODO
                t["attempts"] = 0
                t["note"] = f"[Oto-Kurtarma] Önceki {old_status} temizlendi: {note[:50]}..."
                changed = True
                kurtarilan += 1
                print(f"  [🔄 OTO-KURTARMA] {t['id']} ({t.get('role')}) tekrar sıraya alındı.")

    if changed:
        B.normalize(board)
        B.refresh(board)
        B.save(board)
    return kurtarilan


GOREV_HATA_AZAMI = int(os.getenv("STUDIO_GOREV_HATA_AZAMI", "3"))
_GOREV_HATA_SAYAC: dict = {}


def run_board(org: dict, brief: str, once: bool = False,
              max_tasks: int = 0, max_cost: float = 0.0,
              interactive: bool = False) -> int:
    """Panoyu ilerletir. once=True ise yalnızca bir görev yürütür (tick)."""
    # Acil durdurma sonrası bırakılan bayrak: tick koşucuyu diriltmesin diye
    # her şeyden önce kontrol edilir; ./basla.sh başlatması bayrağı temizler.
    if B.is_set("devre_disi"):
        print("[i] Koşucu 'acil durdur' ile devre dışı. "
              "Yeniden başlatmak için: ./basla.sh")
        return 0

    # 0. Disk alanı kontrolü: Sistem diski kritik seviyede mi (< 500 MB)?
    try:
        st = shutil.disk_usage(ROOT)
        free_mb = st.free / (1024 * 1024)
        if free_mb < 500:
            print(f"\n⛔ [DİSK KRİTİK] Kullanılabilir disk alanı {free_mb:.0f} MB (< 500 MB).")
            print(f"   Çökmeleri ve veri kaybını önlemek için pano otomatik DURAKLATILDI.")
            print(f"   Lütfen disk alanı açtıktan sonra './basla.sh --surdur' ile devam edin.\n")
            B.request("pause", f"disk_dolu:{free_mb:.0f}MB", kaynak="sistem")
            B.audit("sistem", "disk_alani_kritik", detay={"bos_mb": round(free_mb, 1)})
            return 0
    except Exception:
        pass

    # 0. Çözülmüş talepler ile pano görevleri arasında mutabakat sağla
    try:
        B.reconcile_talepler_and_board()
    except Exception:
        pass

    # 0.1 Süreç, Kurtarma ve Dağıtım Nöbetçisi Ajanı (Failover & Deploy Recovery)
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        import recovery_sentinel as RS
        RS.RecoverySentinelAgent(verbose=True).denetle_ve_kurtar(oto_push=True)
    except Exception as e:
        print(f"  [!] Kurtarma Ajanı uyarısı: {e}")

    board = B.load()
    # 1. Yarım kalan / hata veren süreçleri otomatik kurtar
    kurtarilan = otomatik_kurtar_ve_temizle(board)
    if kurtarilan > 0:
        print(f"[i] Önceki oturumdan yarım kalan / hata veren {kurtarilan} görev otomatik kurtarıldı.")

    # 2. Müşteri talepleri otomatik algılama ve senkronizasyon
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        import studio_yetkilisi as SY
        eklenen = SY.otomatik_musteri_talepleri_senkronize_et()
        if eklenen > 0:
            B.audit("engine", "talep_senkron", detay={"eklenen_talep": eklenen})
            board = B.load()
    except Exception:
        pass
    B.recover_orphans(board)
    B.refresh(board)

    # 'force' yalnızca uçuştaki bir çağrıyı kesmek içindir; koşucu kapalıyken
    # bırakılmış bayat bayrak ilk çağrıyı anında öldürmesin diye temizlenir.
    # (goto/skip bilinçli olarak korunur: kuyruğa alınmış isteklerdir.)
    B.clear("force")

    B.audit("engine", "kosucu_baslangic",
            detay={"once": once, "max_tasks": max_tasks, "max_cost": max_cost})

    # Framework güncelleme bildirimi — yeni DS sürümü varsa koşu başında uyar.
    try:
        gunc = B.framework_update_info()
        if gunc and gunc.get("update"):
            print(f"[i] Studio v{gunc['remote']} güncellemesi mevcut "
                  f"(kurulu v{gunc['local']}) — "
                  f"python3 scripts/studio_updater.py --kontrol")
    except Exception:
        pass

    start_cost = spent_so_far()
    if max_cost:
        print(f"[i] Bütçe sınırı: ${max_cost:.2f} (şimdiye kadar ${start_cost:.2f} harcandı)")

    executed = 0
    while True:
        # Bütçe/görev sınırı: yeni görev ALMADAN önce bakılır, çalışan çağrı kesilmez.
        if max_tasks and executed >= max_tasks:
            print(f"\n[DURDU] Görev sınırına ulaşıldı ({max_tasks}). "
                  f"Devam için tekrar çalıştırın.")
            break
        if max_cost:
            harcanan = spent_so_far() - start_cost
            if harcanan >= max_cost:
                print(f"\n[DURDU] Bütçe sınırına ulaşıldı: bu koşuda ${harcanan:.2f} "
                      f"harcandı (sınır ${max_cost:.2f}). Devam için tekrar çalıştırın.")
                break
        ctrl = B.control_state()
        if ctrl["stopping"]:
            print("\n[DURDURULDU] stop isteği alındı, yeni görev başlatılmıyor.")
            B.clear("stop")
            break
        if ctrl["paused"]:
            print("\n[DURAKLATILDI] pause bayrağı var; kaldırılana kadar iş alınmıyor.")
            break
        if ctrl["skip"]:
            tid = ctrl["skip"]
            _, t = B.find_task(board, tid)
            if t:
                B.mark(board, tid, B.SKIPPED, "kullanıcı atladı")
                git_auto_commit(f"studio: görev SKIPPED — {tid}")
                _talep_beklemeye_al(t)
                print(f"\n[ATLANDI] {tid}")
            B.clear("skip")
            B.refresh(board); B.save(board)
            continue

        # Kontrol ekranı/CLI öncelik veya sıra değiştirdiyse panoyu tazele.
        if ctrl["reload"]:
            B.clear("reload")
            board = B.load()
            B.refresh(board)

        # Görev geçişi (--gec): hedef görev kuyruk düzenini baypas ederek
        # doğrudan sıradaki iş olur. Kapalı (DONE/SKIPPED) hedef reddedilir.
        goto = None
        if ctrl["goto"]:
            tid = ctrl["goto"]
            B.clear("goto")
            B.clear("force")
            gs, gt = B.find_task(board, tid)
            if gt is None:
                print(f"\n[!] Geçiş hedefi bulunamadı: {tid}")
            elif gt["status"] in B.TERMINAL:
                print(f"\n[!] Geçiş hedefi zaten kapalı: {tid} ({gt['status']})")
            else:
                if gt["status"] != B.READY:
                    gt["status"] = B.READY
                    gt["note"] = "kullanıcı geçiş istedi"
                goto = (gs, gt)
                print(f"\n[GEÇİŞ] {tid} doğrudan sıradaki iş olarak alınıyor.")

        # Faz planı: plan doğrulama / insan onayı sonrası sprintleri panoya ekleme (#249)
        try:
            import faz_planla as FP
            _, _cfg = _studio_config()
            _zorla = B.value_of("faz_planla")
            if _zorla:                                           # panel/CLI isteği: "Fazı planla"
                B.clear("faz_planla")
                _sid = FP.tetikle(board, org, _cfg, zorla=_zorla)
                print(f"\n[FAZ PLANLAMA] {_zorla}: " + (f"{_sid} eklendi." if _sid else "zaten planlanıyor/planlandı."))
                B.refresh(board)
                B.save(board)
            if FP.kontrol(board, org, _cfg):
                B.save(board)
            _yeni_faz = FP.otomatik_ilerlet(board)
            if _yeni_faz:
                print(f"\n[FAZ] Aktif faz tamamlandı; sistem {_yeni_faz} fazını başlattı.")
            else:
                _af, _ = FP.aktif_faz()
                _engel = FP.kapanis_engeli(_af["id"]) if _af and FP.uygulandi_yolu(_af["id"]).exists() and all(t["status"] in B.TERMINAL for _, t in B.all_tasks(board)) else None
                if _engel:
                    B.request("faz_kapanis_engeli", json.dumps({**_engel, "faz": _af["id"]}, ensure_ascii=False), kaynak="engine")
                    if not _engel["talep"]:
                        _ozet = FP.kapanis_ozeti(ROOT / _engel["rapor"])
                        _tid = _auto_talep_uat({"id": _af["id"], "title": "faz kapanış denetimi", "role": "web_engineer", "description": ""},
                                               f"UAT kabul raporu ({_engel['rapor']}) {_af['id']} fazını reddetti. Özet: {_ozet}", kaynak="UAT", neden=f"{_af['id']} kapanış UAT denetimi reddetti", sinir=4000)
                        if _tid:
                            FP.kapanis_talep_yolu(_af["id"]).write_text(json.dumps({"talep": _tid}), encoding="utf-8")
                            print(f"\n[FAZ] {_af['id']} UAT tarafından reddedildi; ilerleme durdu, {_tid} talebi açıldı.")
                elif B.is_set("faz_kapanis_engeli"):
                    B.clear("faz_kapanis_engeli")
        except Exception as e:
            print(f"  [uyarı] faz plan kontrolü: {e}")

        # Envanter aşaması (#273): rota listesi → birim envanteri → tasarım → plan
        try:
            import envanter_asamasi as EA
            _, _cfg = _studio_config()
            if EA.kontrol(board, org, _cfg):
                B.save(board)
        except Exception as e:
            print(f"  [uyarı] envanter aşaması kontrolü: {e}")

        # Kapsam açığı denetimi (#271): biten denetim raporunu doğrula, eksik varsa fazları aç
        try:
            import kapsam_denetimi as KD
            _, _cfg = _studio_config()
            if KD.kontrol(board, _cfg):
                B.save(board)
        except Exception as e:
            print(f"  [uyarı] kapsam denetimi kontrolü: {e}")

        sprint, task = goto if goto else B.next_ready(board)

        # Günlük kota: görev BAŞLAMADAN önce bakılır, sınır aşılmaz.
        if task is not None:
            tahmin = tahmini_gorev_maliyeti(task)
            izin, sebep = B.ledger_check(tahmin)
            if not izin:
                d = B.ledger_read()
                mg, mb = B.ledger_limits()
                # Panelde görünsün: bayrak 'onayla' aksiyonuyla temizlenir.
                B.request("onay_bekliyor", json.dumps({
                    "sebep": sebep, "gorev": d["gorev"], "sinir_gorev": mg,
                    "maliyet": d["maliyet"], "sinir_butce": mb,
                    "sonraki": task["id"], "sonraki_baslik": task["title"],
                    "tahmin": tahmin,
                }), kaynak="engine")
                print(f"\n[ONAY BEKLENİYOR] {sebep}")
                print(f"  Bugün: {d['gorev']}/{mg} görev, ${d['maliyet']:.2f}/${mb:.2f}")
                print(f"  Sıradaki: {task['id']} · {task['title'][:50]} (~${tahmin:.2f})")
                print("  Devam etmek için:  ./basla.sh --onayla  (ya da panelden kota onayı)")
                if once:
                    break
                if kota_onayi_bekle(tahmin):
                    board = B.load()
                    continue
                break
            # Kota açıldıysa (onay/gece sıfırlanması) bayat bayrağı temizle
            if B.is_set("onay_bekliyor"):
                B.clear("onay_bekliyor")

        if task is not None and RESPECT_CALENDAR and sprint.get("planned_start"):
            from datetime import date
            if date.today() < date.fromisoformat(sprint["planned_start"]):
                print(f"\n[BEKLİYOR] {sprint['id']} planlanan başlangıcı "
                      f"{sprint['planned_start']}; takvime saygı modunda erken başlatılmıyor.")
                break
        if task is None:
            # Bekleyen yeni müşteri talebi var mı kontrol et ve panoya ekle
            try:
                sys.path.insert(0, str(ROOT / "scripts"))
                import studio_yetkilisi as SY
                eklenen = SY.otomatik_musteri_talepleri_senkronize_et()
                if eklenen > 0:
                    B.audit("engine", "talep_senkron", detay={"eklenen_talep": eklenen})
                    board = B.load()
                    B.refresh(board)
                    B.save(board)
                    continue
            except Exception:
                pass

            # 2. Panoda bloke veya başarısız kalmış görevleri oto-kurtar
            if otomatik_kurtar_ve_temizle(board) > 0:
                B.refresh(board)
                B.save(board)
                continue

            # 3. Faz planlama (#249): aktif faz sprintsizse planlayıcı + insan onay kapısı sprinti eklenir
            try:
                import faz_planla as FP
                _, _cfg = _studio_config()
                sid = FP.tetikle(board, org, _cfg)
                if sid:
                    print(f"\n[FAZ PLANLAMA] {sid} eklendi: planlayıcı planı üretecek, insan onayı sonrası sprintler açılacak.")
                    B.refresh(board)
                    B.save(board)
                    continue
            except Exception as e:
                print(f"  [uyarı] faz planlama tetiklenemedi: {e}")

            # 3b. Kapsam açığı denetimi (#271): pano tamamen kapalıysa eksik kapsamı sistem kendisi arar
            try:
                import kapsam_denetimi as KD
                _, _cfg = _studio_config()
                sid = KD.tetikle(board, org, _cfg)
                if sid:
                    print(f"\n[KAPSAM DENETİMİ] {sid} eklendi: kaynak kapsam ile üretilen kod karşılaştırılacak, eksik varsa yeni faz açılacak.")
                    B.refresh(board)
                    B.save(board)
                    continue
            except Exception as e:
                print(f"  [uyarı] kapsam denetimi tetiklenemedi: {e}")

            if once:
                print("\n[i] Tek seferlik koşu: hazır görev yok, çıkılıyor.")
                break

            # 3. SÜREKLİ NÖBET & DİNLEME DÖNGÜSÜ (Shell kapanana kadar ayakta kalır)
            idle_counter = getattr(run_board, "_idle_counter", 0) + 1
            run_board._idle_counter = idle_counter
            bekleyen_insan = B.pending_human(board)
            if bekleyen_insan and idle_counter % 6 == 1:
                print(f"\n[İNSAN ONAYI BEKLENİYOR] ({time.strftime('%H:%M:%S')}) "
                      + ", ".join(t["id"] for t in bekleyen_insan))
                print("   Listele/onayla:  python3 scripts/insan_onayi.py list | approve <ID> --not \"...\"")
            elif idle_counter % 6 == 1:
                cur_time = time.strftime("%H:%M:%S")
                print(f"\n[💤 AYAKTA VE DİNLİYOR] ({cur_time}) Aktif işler tamamlandı.")
                print("   Yeni bir müşteri talebi geldiğinde ('./musteri.sh') sistem otomatik olarak algılayıp çözecektir.")
                print("   (Durdurmak için kontrol ekranında 's' tuşuna basın veya './basla.sh --durdur' yapın)")

            time.sleep(5)
            board = B.load()
            continue

        # Analiz/plan/tasarım görevi REFERANS (eski) sistemi gözlemlemelidir; kaynak kodu/canlı adresi erişilemezse görev atlanmaz, bekletilir (#277).
        try:
            import referans_sistem as RS
            _, _cr = _studio_config()
            if B.needs_referans(task) and RS.tanimli(_cr):
                _ok, _neden = RS.hazir_mi(_cr)
                if not _ok and RS.bekleme_asildi(_cr):            # sınırlı bekleme doldu: görev 'referans doğrulanamadı' notuyla sürer (#289)
                    B.clear("referans_bekliyor")
                    task["description"] = (task.get("description") or "") + "\n\nREFERANS DOĞRULANAMADI: eski sistem erişilemedi; yalnız kaynak koda dayan ve çıktıya 'referansta doğrulanamadı' notu düş."
                    B.audit("engine", "referans_atlandi", gorev_id=task["id"], detay={"neden": _neden})
                    print(f"\n[⚠ REFERANS ATLANDI] {task['id']} · {_neden} — bekleme süresi doldu, görev kaynak koda dayanarak sürüyor (çıktı 'referansta doğrulanamadı' notu taşır).")
                    _ok = True
                if _ok:
                    if B.is_set("referans_bekliyor"):
                        B.clear("referans_bekliyor")
                if not _ok:
                    if once:
                        print(f"\n[⚠ UYARI] {task['id']} referans sistem gerektiriyor: {_neden}. Görev bekletildi.")
                        break
                    alt_s, alt_t = B.next_ready(board, uygun=lambda t: not B.needs_referans(t) and not (B.needs_live(t) and not B.live_up()))
                    if alt_t is not None:
                        print(f"\n[↪] {task['id']} referans sistemi bekliyor ({_neden}); bu arada {alt_t['id']} yürütülüyor.")
                        sprint, task = alt_s, alt_t
                    else:
                        if getattr(run_board, "_ref_uyari", 0) + 300 < time.time():
                            run_board._ref_uyari = time.time()
                            print(f"\n[⏸ REFERANS BEKLENİYOR] {task['id']} · {_neden}")
                            print("   Eski sistem (kaynak kodu / canlı adres) erişilebilir olunca devam eder. Tanım: workspace/studio.config.json → referans / source.")
                            B.audit("engine", "referans_bekleniyor", gorev_id=task["id"], detay={"neden": _neden})
                        B.request("referans_bekliyor", json.dumps({"gorev": task["id"], "neden": _neden, "baslangic": RS.bekleme_baslangici(_cr)}, ensure_ascii=False), kaynak="engine")
                        time.sleep(30)
                        board = B.load()
                        continue
        except ImportError:
            pass

        # UAT/canlı test görevi canlı ortam gerektirir. Kapalıysa görevi
        # koşturma (garanti-fail + talep spam'i): READY'de beklet.
        # UAT/canlı test görevi canlı ortam gerektirir (issue #338).
        if B.needs_live(task) and not B.live_up():
            kapali = [str(p) for p, ok in B.live_status().items() if not ok]
            if once:
                print(f"\n[⚠ UYARI] {task['id']} canlı sistem gerektiriyor ama "
                      f"port {', '.join(kapali)} kapalı. Görev bekletildi; "
                      f"başlatmak için: ./basla.sh --canli")
                break
            if not B.live_baslatilabilir():
                # Başlatacak betik yok: DevOps ekibine devret, UAT takılı kalmasın (#338)
                _ortam_hatasi_devopsa_devret(task, sprint, board)
                board = B.load()
                continue

            # UAT beklemez: Canlı sistemi kendisi ayağa kaldırır
            ok = _canli_otomatik_baslat(task)
            if ok and B.live_up():
                run_board._live_warn = 0
                board = B.load()
                continue

            # Ortam ayağa kalkmadıysa / hata verdiyse:
            # Canlı gerektirmeyen başka bir READY görev varsa onu al: bekleme tüm panoyu kilitlemesin (#219).
            alt_s, alt_t = B.next_ready(board, uygun=lambda t: not B.needs_live(t))
            if alt_t is not None:
                print(f"\n[↪] {task['id']} canlı sistem bekliyor; bu arada {alt_t['id']} yürütülüyor.")
                sprint, task = alt_s, alt_t
            else:
                # Alternatif görev yok ve ortam başlatılamadı: UAT takılı kalmasın, hatayı DevOps ekibine devret (#338)
                _ortam_hatasi_devopsa_devret(task, sprint, board)
                board = B.load()
                continue
        run_board._live_warn = 0
        if "_canli_oto" in run_board.__dict__:
            run_board._canli_oto["deneme"] = 0

        # Görev için master tabanlı izole dal (bug/<N> veya feature/<N>) hazırla
        if GIT_AUTO and (ROOT / ".git").exists():
            try:
                sys.path.insert(0, str(ROOT / "scripts"))
                import canli_dagitim as CD
                dal_res = CD.gorev_dali_hazirla(task, cwd=ROOT)
                if dal_res.get("ok"):
                    print(f"     [git] İzole dal aktif: {dal_res.get('dal')} (taban: {dal_res.get('ana_dal')})")
            except Exception as e:
                print(f"     [uyarı] İzole dal hazırlanamadı: {e}")

        B.mark(board, task["id"], B.RUNNING)
        B.save(board)
        onceki = spent_so_far()
        try:
            ok = execute_task(org, task, sprint, brief, board, interactive=interactive)
        except CallAborted as e:
            # Kontrol isteği (stop/skip/goto/force) görevi yarıda kesti.
            # Atlanan görev SKIPPED, diğerleri kuyruğa geri döner (READY).
            print(f"\n[KESİLDİ] {e}")
            if B.value_of("skip") == task["id"]:
                B.mark(board, task["id"], B.SKIPPED, "kullanıcı atladı")
                git_auto_commit(f"studio: görev SKIPPED — {task['id']}")
                _talep_beklemeye_al(task)
                B.clear("skip")
            else:
                B.mark(board, task["id"], B.READY, "kesildi — kuyruğa geri alındı")
            B.clear("force")
            B.refresh(board); B.save(board)
            continue
        except Exception as e:
            # Beklenmeyen görev hatası (ör. geçersiz çıktı yolu): koşucu çökmez, görev FAILED olur.
            print(f"\n[GÖREV HATASI] {task['id']}: {type(e).__name__}: {e}")
            B.mark(board, task["id"], B.FAILED, f"çalışma hatası: {type(e).__name__}: {str(e)[:200]}")
            B.audit("engine", "gorev_hatasi", gorev_id=task["id"], detay={"tip": type(e).__name__, "mesaj": str(e)[:300]})
            B.refresh(board); B.save(board)
            continue
        gercek = spent_so_far() - onceki
        d = B.ledger_add(gercek)
        mg, mb = B.ledger_limits()
        print(f"     [kota] bugün {d['gorev']}/{mg} görev, "
              f"${d['maliyet']:.2f}/${mb:.2f}  (bu görev ${gercek:.2f})")
        B.refresh(board)
        B.schedule(board)
        B.save(board)
        executed += 1

        # Sprint tamamlandı mı? Canlı test rehberi bas
        curr_s = next((s for s in board["sprints"] if s["id"] == sprint["id"]), None)
        if curr_s and curr_s.get("status") == B.DONE and not curr_s.get("_summary_printed"):
            curr_s["_summary_printed"] = True
            print_sprint_action_summary(curr_s)
            B.save(board)
            _proje_import_taramasi(curr_s["id"])

        if not ok:
            # Geçici hata (kesinti/ağ/kapasite) koşucuyu kapatmasın: görev TODO'ya alınıp sınırlı yeniden denenir (#311).
            _s, _t = B.find_task(board, task["id"])
            _not = (_t or {}).get("note", "")
            _sayac = _GOREV_HATA_SAYAC.get(task["id"], 0) + 1
            _GOREV_HATA_SAYAC[task["id"]] = _sayac
            if _t is not None and is_limit_error(_not) and "içinde yanıt vermedi" not in _not and _sayac < GOREV_HATA_AZAMI and not once:
                print(f"\n[↻] {task['id']} geçici hata ({_not[:80]}); 20 sn sonra yeniden denenecek ({_sayac}/{GOREV_HATA_AZAMI - 1}).")
                B.mark(board, task["id"], B.TODO, f"geçici hata, yeniden denenecek ({_sayac}): {_not[:60]}")
                B.refresh(board)
                B.save(board)
                time.sleep(20)
                board = B.load()
                continue
            print(f"\n[HATA] {task['id']} başarısız — sonraki sprint açılmayacak.")
            break
        if once:
            break

    B.audit("engine", "kosucu_bitis", detay={"yurutulen_gorev": executed})
    return executed


# -------------------------------------------------------------
# 7. ENTRYPOINT
# -------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Sanal Yazılım Stüdyosu boru hattı")
    ap.add_argument("--reset", action="store_true", help="state'i sıfırla, baştan başla")
    ap.add_argument("--yes", "-y", action="store_true", help="onay sorma")
    ap.add_argument("--only", nargs="+", metavar="ID", help="sadece bu rolleri çalıştır")
    ap.add_argument("--dry-run", action="store_true", help="API'ye gitmeden planı göster")
    ap.add_argument("--org", default="org_chart.json", help="org şeması dosyası")
    ap.add_argument("--brief", default="proje_kapsami.md",
                    help="proje özeti / canlı kapsam dosyası")
    ap.add_argument("--max-revisions", type=int, default=3, help="revizyon turu üst sınırı")
    ap.add_argument("--full", action="store_true",
                    help="uçtan uca: ortam taraması + tasarım aşaması + pano + yapım aşaması")
    ap.add_argument("--stage", choices=["design", "build", "all"], default="design",
                    help="doğrusal koşucunun çalıştıracağı aşama (varsayılan: design; "
                         "yapım rollerini sprint panosu yürütür)")
    ap.add_argument("--plan", action="store_true",
                    help="sprint panosunu üret (studio.db)")
    ap.add_argument("--replan", action="store_true",
                    help="mevcut panoyu yok sayıp yeniden planla")
    ap.add_argument("--tick", action="store_true",
                    help="panodan TEK bir hazır görevi yürüt (zamanlanmış görev için)")
    ap.add_argument("--run-board", action="store_true",
                    help="pano bitene veya durana kadar görevleri yürüt")
    ap.add_argument("--max-tasks", type=int, default=0, metavar="N",
                    help="bu koşuda en fazla N görev yürüt (0 = sınırsız)")
    ap.add_argument("--max-cost", type=float, default=0.0, metavar="USD",
                    help="bu koşuda en fazla bu kadar harca, sonra dur (0 = sınırsız)")
    ap.add_argument("--refresh-env", action="store_true",
                    help="ortam raporunu yeniden ölç")
    ap.add_argument("--review", action="store_true",
                    help="aktif faz için sprint planlamasını (planlayıcı + insan onay kapısı) tetikle")
    ap.add_argument("--mod", type=int, choices=[1, 2], default=1,
                    help="çalışma modu: 1 = sıfırdan proje, 2 = var olan projeyi devralma")
    ap.add_argument("--gemini", action="store_true",
                    help="tüm rolleri kesin olarak Google Gemini (agy) ile çalıştır; harici motorları engelle")
    ap.add_argument("--analiz", action="store_true",
                    help="Mod 2: mevcut proje için salt-okunur analiz üretir ve çıkar")
    ap.add_argument("--backend", choices=sorted(VALID_BACKENDS), default=None,
                    help="çalıştırma arka ucu (varsayılan: STUDIO_BACKEND veya agy)")
    ap.add_argument("--word-scale", type=float, default=None, metavar="N",
                    help="rol max_words bütçelerini N ile çarpar "
                         "(derin analiz için ör. 3; varsayılan: STUDIO_WORD_SCALE veya 1)")
    args = ap.parse_args()

    global BACKEND, WORD_SCALE, ONLY_GEMINI
    if args.gemini or os.getenv("STUDIO_ONLY_GEMINI") == "1":
        ONLY_GEMINI = True
        BACKEND = "agy"
    else:
        BACKEND = (args.backend or os.getenv("STUDIO_BACKEND") or _proje_backend()).lower()
    if args.word_scale:
        WORD_SCALE = args.word_scale

    org_path = resolve_doc(args.org)
    if not org_path.exists():
        sys.exit(f"[HATA] Org şeması bulunamadı: {args.org} "
                 f"(kökte ve workspace/docs/ altında yok)")
    org = json.loads(org_path.read_text(encoding="utf-8"))
    org = load_and_merge_dynamic_roles(org)

    brief_path = resolve_doc(args.brief)
    if args.analiz:
        sys.path.insert(0, str(ROOT / "scripts"))
        import mevcut_proje_analizi as MPA
        durum = MPA.analiz_calistir(ROOT)
        print(f"[✓] Mod 2 analiz tamamlandı: {len(durum['bulgular'])} bulgu -> workspace/docs/mevcut_proje_analizi.md")
        return

    if not args.dry_run and not acquire_lock():
        return

    if args.mod == 2:
        sys.path.insert(0, str(ROOT / "scripts"))
        import mevcut_proje_analizi as MPA
        import mod2_mutabakat as M2
        print("\n########## MOD 2 — VAR OLAN PROJE DEVRALMA ##########")
        durum = MPA.analiz_calistir(ROOT)
        print(f"[✓] 1/4 Tahribatsız analiz: {len(durum['bulgular'])} bulgu (workspace/docs/mevcut_proje_analizi.md)")
        M2.oneri_paketi_olustur(ROOT)
        mut = M2.yukle(ROOT)
        if mut.get("durum") != "PLANLANDI":
            if not M2.mutabakat_hazir_mi(mut):
                print("[⏸] 2-3/4 Müşteri istekleri ve madde bazlı ortak karar bekleniyor.")
                print("    Web Müşteri Odası (/musteri) veya scripts/mod2_mutabakat.py üzerinden maddeleri onaylayın.")
                return
            sonuc = M2.planlamaya_aktar(ROOT)
            if not sonuc.get("ok"):
                sys.exit(f"[HATA] Mod 2 planlama: {sonuc.get('mesaj')}")
            print(f"[✓] 4/4 Eklemeli planlama tamam: {sonuc.get('sprint_id')} ({sonuc.get('gorev_sayisi')} görev)")
        brief_text = brief_path.read_text(encoding="utf-8") if brief_path.exists() else ""
        is_interactive = not args.yes and sys.stdin.isatty()
        n = run_board(org, brief_text, once=args.tick,
                      max_tasks=args.max_tasks, max_cost=args.max_cost,
                      interactive=is_interactive)
        print(f"[i] Mod 2 yürütme: {n} görev tamamlandı.")
        return

    if not brief_path.exists():
        sys.exit(f"[HATA] Proje özeti bulunamadı: {args.brief} "
                 f"(kökte ve workspace/docs/ altında yok)")
    brief = brief_path.read_text(encoding="utf-8")

    if args.review:
        board = B.load()
        sys.path.insert(0, str(ROOT / "scripts"))
        import faz_planla as FP
        faz, _ = FP.aktif_faz()
        if faz is None:
            print("[i] Aktif faz yok.")
            return
        _, _cfg = _studio_config()
        sid = FP.tetikle(board, org, _cfg, zorla=faz["id"])
        if sid:
            B.refresh(board)
            B.save(board)
            print(f"[✓] {faz['id']} planlama sprinti ({sid}) eklendi; plan üretilince Onaylar sekmesinden onaylayın.")
        else:
            print(f"[i] {faz['id']} için planlama sprinti zaten var.")
        return

    preflight_env(force=args.refresh_env)

    if args.reset:
        STATE_FILE.unlink(missing_ok=True)
        print("[i] State sıfırlandı.")

    from collections import Counter
    try:
        resolved = [resolve_engine(a) for a in org["hierarchy"]]
        engines = Counter(f"{b}/{m or 'varsayılan'}" for b, m, _, _ in resolved)
    except ValueError as e:
        sys.exit(f"[HATA] {e}")
    if len(engines) > 1:
        print("[i] Motor dağılımı: " +
              ", ".join(f"{k} × {v}" for k, v in sorted(engines.items())))

    # Kullanılan her backend'in CLI'si kurulu olmalı
    for b in sorted({b for b, _, _, _ in resolved}):
        if not find_exe(b):
            if b == "devin":
                sys.exit("[HATA] 'devin' komutu bulunamadı. Devin CLI kurulu olmalı "
                         "(~/.local/bin/devin veya Devin Desktop).")
            sys.exit("[HATA] 'agy' komutu bulunamadı. Lütfen Antigravity CLI'nın "
                     "kurulu olduğundan emin olun (~/.local/bin/agy).")

    n_calls = sum(len(a["outputs"]) for a in org["hierarchy"])
    engine = next(iter(engines)) if len(engines) == 1 else f"{BACKEND} (karışık)"
    print(f"[i] {len(org['hierarchy'])} rol, {n_calls} dosya hedefi "
          f"(≈{n_calls} çağrı, {engine}).")

    interactive_ok = not (args.tick or args.run_board or args.plan or args.replan)
    if not args.yes and not args.dry_run and interactive_ok:
        if input("[?] Başlatılsın mı? (e/h): ").strip().lower() != "e":
            sys.exit("İptal edildi.")

    if args.full:
        # Uçtan uca: tasarım aşaması panoyu da üretir, ardından pano yürütülür.
        print("\n########## AŞAMA 1/2 — TASARIM ##########")
        args.stage = "design"
        execute_pipeline(org, brief, args)

        print("\n---> Sprint panosu üretiliyor (şema doğrulamalı)")
        run_planner(org, brief, force=args.replan)
        if not B.board_exists():
            sys.exit("[HATA] Pano üretilemedi; 'sprint_planner' rolünü kontrol edin.")

        print("\n########## AŞAMA 2/2 — YAPIM (sprint panosu) ##########")
        is_interactive = not args.yes and sys.stdin.isatty()
        n = run_board(org, brief, once=False,
                      max_tasks=args.max_tasks, max_cost=args.max_cost,
                      interactive=is_interactive)
        print(f"[i] Yapım aşamasında {n} görev yürütüldü.")
        return

    if args.plan or args.replan:
        run_planner(org, brief, force=args.replan)
        return

    if args.tick or args.run_board:
        # Zamanlanmış tetikleyici pano üretilmeden önce de çalışır. Pano yoksa
        # tasarım aşamasını ilerlet — checkpoint'li olduğu için her tetikleme
        # kaldığı yerden devam eder ve kota açılınca kendiliğinden tamamlanır.
        if not B.board_exists():
            print("[i] Pano yok — önce tasarım aşaması ilerletiliyor.")
            args.stage = "design"
            execute_pipeline(org, brief, args)
            if not B.board_exists():
                try:
                    run_planner(org, brief)
                except SystemExit:
                    print("[i] Pano henüz üretilemedi; sonraki tetiklemede denenecek.")
                    return
            if not B.board_exists():
                print("[i] Tasarım henüz tamamlanmadı; sonraki tetiklemede devam edilecek.")
                return
        try:
            is_interactive = not args.yes and sys.stdin.isatty()
            n = run_board(org, brief, once=args.tick,
                          max_tasks=args.max_tasks, max_cost=args.max_cost,
                          interactive=is_interactive)
        except FileNotFoundError as e:
            # Zamanlanmış görev pano üretilmeden önce de tetiklenebilir;
            # log'u traceback'le doldurmadan sessizce çık.
            print(f"[i] {e}")
            return
        print(f"[i] Bu koşuda {n} görev yürütüldü.")
        return

    execute_pipeline(org, brief, args)


if __name__ == "__main__":
    main()
