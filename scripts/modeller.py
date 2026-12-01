#!/usr/bin/env python3
"""Dinamik AI model kataloğu, doğrulama ve öneri modülü (issue #392).

Sağlayıcı CLI'larından mevcut model listesini dinamik olarak alır ve önbellekler:
  agy    : `agy models`   → <id>\\t<görünen ad>
  devin  : `devin models` → aile slug'ları, takma adlar ve model kimlikleri
  claude : standart takma adlar (sonnet, opus, haiku)

Ayarlanmış bir model sağlayıcı listesinden silinmişse (ör. gemini-3.8-flash-high
yerine Gemini 4 modellerine geçilmesi), bunu tespit eder, aile/effort uyumlu en
yakın modelleri önerir ve kullanıcının listeden seçmesini kolaylaştırır.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ONBELLEK_TTL = int(os.getenv("STUDIO_MODEL_TTL", "300"))

ANSI_RX = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
EFFORT_RX = re.compile(r"(?:^|[-_\s(])(xhigh|high|medium|low|max)(?:$|[-_\s)])", re.I)

CLAUDE_MODELLER: list[dict] = [
    {"id": "sonnet", "ad": "Claude Sonnet (sonnet)", "grup": "claude"},
    {"id": "opus", "ad": "Claude Opus (opus)", "grup": "claude"},
    {"id": "haiku", "ad": "Claude Haiku (haiku)", "grup": "claude"},
]

GECERSIZ_MODEL_KALIPLARI = (
    "not recognized as a known model",
    "invalid model selection",
    "unknown model",
    "model not found",
    "unsupported model",
    "no longer supported",
    "deprecated model",
    "invalid model",
)

_MEM_CACHE: dict[tuple[str, str, str], dict] = {}


def _temizle_ansi(metin: str) -> str:
    return ANSI_RX.sub("", metin or "")


def _grup_belirle(kimlik: str, ad: str = "") -> str:
    birlesik = f"{kimlik} {ad}".lower()
    if any(k in birlesik for k in ("claude", "opus", "sonnet", "haiku", "fable")):
        return "claude"
    if any(k in birlesik for k in ("gemini", "orchestrator")):
        return "gemini"
    if any(k in birlesik for k in ("gpt", "codex", "o1", "o3", "o4")):
        return "openai"
    if "swe" in birlesik or "adaptive" in birlesik:
        return "devin"
    return "diger"


def gecersiz_model_hatasi_mi(metin: str) -> bool:
    """CLI hata metninin 'geçersiz/silinmiş model' hatası olup olmadığını döner."""
    low = (metin or "").lower()
    return any(k in low for k in GECERSIZ_MODEL_KALIPLARI)


def _ad_to_slug(ad: str) -> str:
    """Görünen model adından (ör. 'Gemini 4 Neon (High)') tahmini kimlik üretir."""
    s = (ad or "").strip().lower()
    s = re.sub(r"[()]", " ", s)
    s = s.replace(".", "-")
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s


def hata_modellerini_ayristir(metin: str) -> list[dict]:
    """CLI hata çıktısındaki `Available models:` bloğunu ayrıştırır."""
    temiz = _temizle_ansi(metin)
    satirlar = temiz.splitlines()
    basladi = False
    sonuc: list[dict] = []
    gorulen: set[str] = set()
    for satir in satirlar:
        if re.search(r"available\s+models\s*:", satir, re.I):
            basladi = True
            continue
        if not basladi:
            continue
        s = satir.strip()
        if not s:
            if sonuc:
                break
            continue
        # Hata çıktısında iki sütun (id + ad) varsa onu ayır, yoksa görünen ad olarak al
        if "\t" in s:
            parcalar = [p.strip() for p in s.split("\t", 1)]
            mid, mad = parcalar[0], parcalar[1] or parcalar[0]
        else:
            m2 = re.match(r"^([a-zA-Z0-9][a-zA-Z0-9._:-]{1,})\s{2,}(.+)$", s)
            if m2:
                mid, mad = m2.group(1).strip(), m2.group(2).strip()
            else:
                mad = s.lstrip("-•* ").strip()
                mid = _ad_to_slug(mad)
        if not mid or mid.lower() in gorulen:
            continue
        gorulen.add(mid.lower())
        sonuc.append({"id": mid, "ad": mad, "grup": _grup_belirle(mid, mad)})
    return sonuc


def agy_modelleri_ayristir(metin: str) -> list[dict]:
    """`agy models` çıktısını (tab veya boşluk ayrımlı) ayrıştırır."""
    temiz = _temizle_ansi(metin)
    sonuc: list[dict] = []
    gorulen: set[str] = set()
    for ham in temiz.splitlines():
        # TTY modunda spinner satır başında \r ile üzerine yazılmış olabilir
        parca = ham.split("\r")[-1].strip()
        if not parca:
            continue
        low = parca.lower()
        if (parca.startswith(("{", "["))
                or low.startswith(("fetching ", "available models", "error:", "usage:"))):
            continue
        mid = ""
        mad = ""
        if "\t" in parca:
            sol, sag = parca.split("\t", 1)
            mid, mad = sol.strip(), sag.strip()
        else:
            m = re.match(r"^([a-zA-Z0-9][a-zA-Z0-9._:-]{1,})\s{2,}(.+)$", parca)
            if m:
                mid, mad = m.group(1).strip(), m.group(2).strip()
        if not mid or " " in mid or not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]+$", mid):
            continue
        if mid.lower() in gorulen:
            continue
        gorulen.add(mid.lower())
        sonuc.append({"id": mid, "ad": mad or mid, "grup": _grup_belirle(mid, mad)})
    return sonuc


def devin_modelleri_ayristir(metin: str) -> tuple[list[dict], list[str]]:
    """`devin models` çıktısını ayrıştırır → (seçilebilir liste, tüm geçerli kimlikler)."""
    temiz = _temizle_ansi(metin)
    modeller: list[dict] = []
    tum_kimlikler: list[str] = []
    gorulen_id: set[str] = set()
    gorulen_tum: set[str] = set()
    aktif_aile = ""

    def _tum_ekle(k: str):
        kl = k.strip().lower()
        if kl and kl not in gorulen_tum:
            gorulen_tum.add(kl)
            tum_kimlikler.append(k.strip())

    def _model_ekle(mid: str, mad: str):
        kl = mid.lower()
        _tum_ekle(mid)
        if kl not in gorulen_id:
            gorulen_id.add(kl)
            modeller.append({"id": mid, "ad": mad, "grup": _grup_belirle(mid, mad)})

    for satir in temiz.splitlines():
        if not satir.strip():
            continue
        low = satir.strip().lower()
        if low.startswith(("available models", "pass a family", "or switch models")):
            continue
        # Aile başlığı: "SWE-2 (swe-2)"
        if not satir.startswith(" "):
            fm = re.match(r"^(.+?)\s*\(([a-zA-Z0-9][a-zA-Z0-9._:-]*)\)\s*$", satir.strip())
            if fm:
                aktif_aile = fm.group(1).strip()
                slug = fm.group(2).strip()
                _model_ekle(slug, f"{aktif_aile} ({slug})")
            continue
        # Takma ad satırı: "  aliases: swe, opus"
        am = re.match(r"^\s+aliases:\s*(.+)$", satir, re.I)
        if am:
            for alias in am.group(1).split(","):
                a = alias.strip()
                if a:
                    _model_ekle(a, f"{aktif_aile or a} [alias: {a}]")
            continue
        # Model UID satırı: "  swe-2-high    SWE-2 High  [...]"
        mm = re.match(r"^\s{2,}([a-zA-Z0-9][a-zA-Z0-9._:-]+)\s{2,}(.+?)(?:\s+\[.*\])?\s*$", satir)
        if mm:
            uid = mm.group(1).strip()
            ad = mm.group(2).strip()
            _tum_ekle(uid)
            # Dropdown'ı şişirmemek için hızlandırılmış/öncelikli varyantları yalnızca
            # doğrulama kümesinde tut, ana varyantları seçilebilir listeye ekle.
            if not re.search(r"-(lightning|fast|priority)(?:$|-)", uid, re.I):
                _model_ekle(uid, ad)

    return modeller, tum_kimlikler


def _cli_yolu(backend: str, exe: str | None = None) -> str | None:
    if exe:
        return exe
    if backend == "agy":
        env = os.getenv("STUDIO_AGY_BIN")
        if env and Path(env).exists():
            return env
        w = shutil.which("agy")
        if w:
            return w
        p = Path.home() / ".local" / "bin" / "agy"
        return str(p) if p.exists() else None
    if backend == "devin":
        env = os.getenv("STUDIO_DEVIN_BIN")
        if env and Path(env).exists():
            return env
        w = shutil.which("devin")
        if w:
            return w
        for p in (
            Path.home() / ".local" / "bin" / "devin",
            Path("/Applications/Devin.app/Contents/Resources/app/extensions/windsurf/devin/bin/devin"),
        ):
            if p.exists():
                return str(p)
        return None
    if backend == "claude":
        return shutil.which("claude")
    return None


def _komut_calistir(cmd: list[str], timeout: int = 15) -> tuple[int, str, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout or "", r.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"zaman aşımı ({timeout}sn)"
    except OSError as e:
        return 127, "", str(e)


def _disk_oku(kok: Path) -> dict:
    p = kok / "workspace" / ".modeller.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _disk_yaz(kok: Path, backend: str, kayit: dict) -> None:
    p = kok / "workspace" / ".modeller.json"
    try:
        veri = _disk_oku(kok)
        veri[backend] = kayit
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(veri, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def onbellek_temizle(backend: str | None = None, kok: Path | None = None) -> None:
    """Bellek içi (ve istenirse disk) model önbelleğini temizler."""
    if backend is None:
        _MEM_CACHE.clear()
    else:
        b = backend.lower()
        for k in [k for k in _MEM_CACHE if k[0] == b]:
            _MEM_CACHE.pop(k, None)
    if kok is not None:
        p = Path(kok) / "workspace" / ".modeller.json"
        if backend is None:
            p.unlink(missing_ok=True)
        else:
            veri = _disk_oku(Path(kok))
            if backend.lower() in veri:
                veri.pop(backend.lower(), None)
                try:
                    p.write_text(json.dumps(veri, ensure_ascii=False, indent=2), encoding="utf-8")
                except OSError:
                    pass


def modelleri_getir(backend: str, kok: Path = ROOT, zorla: bool = False,
                    exe: str | None = None, timeout: int = 15) -> dict:
    """Seçilen backend için kullanılabilir modelleri dinamik olarak döndürür."""
    b = (backend or "agy").strip().lower()
    kok = Path(kok)
    simdi = time.time()

    if b == "claude":
        return {
            "backend": "claude",
            "modeller": list(CLAUDE_MODELLER),
            "tum_kimlikler": [m["id"] for m in CLAUDE_MODELLER] + ["default"],
            "kaynak": "claude-aliases",
            "zaman": simdi,
            "bayat": False,
            "hata": "",
        }

    cozulen_exe = _cli_yolu(b, exe=exe) or ""
    anahtar = (b, str(kok.resolve()), cozulen_exe)

    if not zorla:
        mem = _MEM_CACHE.get(anahtar)
        if mem and (simdi - mem.get("zaman", 0)) < ONBELLEK_TTL and mem.get("modeller"):
            return dict(mem)
        # Özel test binary'si değilse disk önbelleğini de kullan
        if exe is None:
            disk = _disk_oku(kok).get(b)
            if (isinstance(disk, dict) and disk.get("modeller")
                    and (simdi - disk.get("zaman", 0)) < ONBELLEK_TTL):
                _MEM_CACHE[anahtar] = disk
                return dict(disk)

    if not cozulen_exe:
        eski = _disk_oku(kok).get(b) if exe is None else None
        if isinstance(eski, dict) and eski.get("modeller"):
            out = dict(eski, bayat=True, hata=f"{b} CLI bulunamadı (önbellekten gösteriliyor)")
            return out
        return {
            "backend": b,
            "modeller": [],
            "tum_kimlikler": [],
            "kaynak": "hata",
            "zaman": simdi,
            "bayat": False,
            "hata": f"{b} CLI bulunamadı",
        }

    modeller: list[dict] = []
    tum_kimlikler: list[str] = []
    kaynak = f"{b} models"
    hata = ""

    if b == "agy":
        rc, out, err = _komut_calistir([cozulen_exe, "models"], timeout=timeout)
        modeller = agy_modelleri_ayristir(out or err)
        tum_kimlikler = [m["id"] for m in modeller]
        if not modeller:
            hata = (err or out or f"çıkış kodu {rc}").strip()[:240]
    elif b == "devin":
        rc, out, err = _komut_calistir([cozulen_exe, "models"], timeout=timeout)
        modeller, tum_kimlikler = devin_modelleri_ayristir(out or err)
        if not modeller:
            hata = (err or out or f"çıkış kodu {rc}").strip()[:240]
    else:
        hata = f"desteklenmeyen backend: {b}"

    if modeller:
        kayit = {
            "backend": b,
            "modeller": modeller,
            "tum_kimlikler": tum_kimlikler,
            "kaynak": kaynak,
            "zaman": simdi,
            "bayat": False,
            "hata": "",
        }
        _MEM_CACHE[anahtar] = kayit
        if exe is None:
            _disk_yaz(kok, b, kayit)
        return dict(kayit)

    # Canlı sorgu başarısızsa bayat disk önbelleğine düş (özel test binary'si hariç)
    if exe is None:
        eski = _disk_oku(kok).get(b)
        if isinstance(eski, dict) and eski.get("modeller"):
            out = dict(eski, bayat=True, hata=hata or "canlı liste alınamadı; önbellekten gösteriliyor")
            return out

    return {
        "backend": b,
        "modeller": [],
        "tum_kimlikler": [],
        "kaynak": "hata",
        "zaman": simdi,
        "bayat": False,
        "hata": hata or "model listesi alınamadı",
    }


def _effort_cikar(model: str, effort: str | None = None) -> str:
    m = EFFORT_RX.search(model or "")
    if m:
        return m.group(1).lower()
    return (effort or "").strip().lower()


def model_oner(backend: str, eski_model: str, modeller: list[dict],
               effort: str | None = None, only_gemini: bool = False,
               limit: int = 5) -> list[dict]:
    """Silinmiş/geçersiz bir model için mevcut listeden en uygun önerileri sıralar."""
    if not modeller:
        return []
    eski = (eski_model or "").strip().lower()
    istenen_effort = _effort_cikar(eski, effort)
    istenen_grup = _grup_belirle(eski) if eski else ("gemini" if backend == "agy" else "")
    if only_gemini and backend == "agy":
        istenen_grup = "gemini"
    orch_istendi = "orchestrator" in eski

    adaylar = list(modeller)
    if only_gemini and backend == "agy":
        gemini_adaylar = [m for m in adaylar if m.get("grup") == "gemini"
                          and not any(k in m["id"].lower() for k in ("claude", "opus", "sonnet", "haiku", "gpt"))]
        if gemini_adaylar:
            adaylar = gemini_adaylar

    alt_anahtarlar = [k for k in ("opus", "sonnet", "haiku", "flash", "pro", "neon", "carbon", "hydrogen", "swe", "codex", "gpt")
                      if k in eski]

    skorlu: list[tuple[float, int, dict]] = []
    n = max(1, len(adaylar))
    for idx, m in enumerate(adaylar):
        mid = m["id"].lower()
        mad = (m.get("ad") or "").lower()
        grup = m.get("grup") or _grup_belirle(mid, mad)
        skor = 0.0

        # 1. Aile uyumu
        if istenen_grup and grup == istenen_grup:
            skor += 50.0
        elif istenen_grup == "gemini" and grup != "gemini":
            skor -= 20.0

        # 2. Genel amaçlı kodlama görevlerinde orchestrator'ı varsayılan olarak öne çıkarma
        if "orchestrator" in mid and not orch_istendi:
            skor -= 35.0
        elif "orchestrator" in mid and orch_istendi:
            skor += 30.0

        # 3. Effort uyumu (high / medium / low / xhigh / max)
        m_effort = _effort_cikar(mid) or _effort_cikar(mad)
        if istenen_effort:
            if m_effort == istenen_effort:
                skor += 25.0
            elif istenen_effort == "high" and m_effort == "xhigh":
                skor += 12.0
            elif istenen_effort == "xhigh" and m_effort == "high":
                skor += 12.0
            elif istenen_effort == "max" and m_effort in ("xhigh", "high"):
                skor += 10.0

        # 4. Alt aile / anahtar kelime uyumu
        for k in alt_anahtarlar:
            if k in mid or k in mad:
                skor += 12.0

        # 5. Metin benzerliği
        if eski:
            skor += 15.0 * difflib.SequenceMatcher(None, eski, mid).ratio()

        # 6. CLI sıralama önceliği (yeni/önerilen modeller listenin üstünde gelir)
        skor += 5.0 * (1.0 - idx / n)

        skorlu.append((skor, idx, m))

    skorlu.sort(key=lambda x: (-x[0], x[1]))
    return [m for _, _, m in skorlu[:limit]]


def varsayilan_model(backend: str, modeller: list[dict] | None = None,
                     effort: str = "high", only_gemini: bool = False,
                     kok: Path = ROOT, exe: str | None = None) -> str:
    """Backend için dinamik varsayılan model kimliğini seçer."""
    b = (backend or "agy").strip().lower()
    if b == "claude":
        return "sonnet"
    if b == "devin":
        return ""  # Devin hesap varsayılanı
    if modeller is None:
        modeller = modelleri_getir(b, kok=kok, exe=exe).get("modeller") or []
    if not modeller:
        return ""
    oneriler = model_oner(b, f"gemini-{effort or 'high'}", modeller,
                          effort=effort or "high", only_gemini=True if b == "agy" else only_gemini,
                          limit=1)
    return oneriler[0]["id"] if oneriler else modeller[0]["id"]


def _eslestir(model: str, modeller: list[dict], tum_kimlikler: list[str]) -> str | None:
    """Verilen model adını (kimlik veya görünen ad) katalogda eşleştirir; bulursa kanonik ID döner."""
    hedef = (model or "").strip().lower()
    if not hedef:
        return None
    for m in modeller:
        if m["id"].lower() == hedef:
            return m["id"]
    for k in tum_kimlikler:
        if k.lower() == hedef:
            return k
    # Görünen adla eşleşme (ör. "Gemini 4 Neon (High)" → "gemini-4-neon-high")
    for m in modeller:
        if (m.get("ad") or "").strip().lower() == hedef:
            return m["id"]
    # Parantez/nokta varyasyonlarını slug üzerinden eşle
    hedef_slug = _ad_to_slug(hedef)
    if hedef_slug:
        for m in modeller:
            if m["id"].lower() == hedef_slug or _ad_to_slug(m.get("ad", "")) == hedef_slug:
                return m["id"]
    return None


def model_dogrula(backend: str, model: str | None, kok: Path = ROOT,
                  zorla: bool = False, exe: str | None = None,
                  effort: str | None = None, only_gemini: bool = False,
                  hata_metni: str = "") -> dict:
    """Modelin sağlayıcı listesinde geçerli olup olmadığını kontrol eder; silinmişse öneri üretir."""
    b = (backend or "agy").strip().lower()
    ham = (model or "").strip()

    # Dinamik / boş seçim
    if not ham or ham.lower() in ("auto", "varsayilan", "default"):
        veri = modelleri_getir(b, kok=kok, zorla=zorla, exe=exe)
        modeller = veri.get("modeller") or []
        secilen = varsayilan_model(b, modeller=modeller, effort=effort or "high",
                                   only_gemini=only_gemini, kok=kok, exe=exe)
        oneriler = model_oner(b, f"{'gemini' if b == 'agy' else b}-{effort or 'high'}",
                              modeller, effort=effort or "high", only_gemini=only_gemini, limit=5)
        return {
            "gecerli": True,
            "dinamik": True,
            "bilinmiyor": False,
            "backend": b,
            "mevcut_model": ham,
            "cozumlenen": secilen,
            "oneriler": oneriler,
            "mevcut_modeller": modeller,
            "neden": "",
            "kaynak": veri.get("kaynak", ""),
            "hata": veri.get("hata", ""),
        }

    # Claude CLI: bilinen takma adlar veya claude-* tam kimlikler geçerlidir
    if b == "claude":
        if ham.lower() in ("sonnet", "opus", "haiku", "default") or ham.lower().startswith("claude-"):
            return {
                "gecerli": True,
                "dinamik": False,
                "bilinmiyor": False,
                "backend": b,
                "mevcut_model": ham,
                "cozumlenen": ham,
                "oneriler": list(CLAUDE_MODELLER),
                "mevcut_modeller": list(CLAUDE_MODELLER),
                "neden": "",
                "kaynak": "claude-aliases",
                "hata": "",
            }
        oneriler = model_oner(b, ham, CLAUDE_MODELLER, effort=effort, limit=3)
        return {
            "gecerli": False,
            "dinamik": False,
            "bilinmiyor": False,
            "backend": b,
            "mevcut_model": ham,
            "cozumlenen": oneriler[0]["id"] if oneriler else "sonnet",
            "oneriler": oneriler,
            "mevcut_modeller": list(CLAUDE_MODELLER),
            "neden": f"'{ham}' modeli claude için tanınmıyor.",
            "kaynak": "claude-aliases",
            "hata": "",
        }

    veri = modelleri_getir(b, kok=kok, zorla=zorla, exe=exe)
    modeller = veri.get("modeller") or []
    tum = veri.get("tum_kimlikler") or [m["id"] for m in modeller]

    eslesen = _eslestir(ham, modeller, tum)
    # Önbellekte bulunamadıysa bir kez taze sorgu dene (yeni eklenen model yanlışa düşmesin)
    if eslesen is None and not zorla and modeller:
        taze = modelleri_getir(b, kok=kok, zorla=True, exe=exe)
        if taze.get("modeller"):
            veri = taze
            modeller = veri["modeller"]
            tum = veri.get("tum_kimlikler") or [m["id"] for m in modeller]
            eslesen = _eslestir(ham, modeller, tum)

    if eslesen is not None:
        return {
            "gecerli": True,
            "dinamik": False,
            "bilinmiyor": False,
            "backend": b,
            "mevcut_model": ham,
            "cozumlenen": eslesen,
            "oneriler": [],
            "mevcut_modeller": modeller,
            "neden": "",
            "kaynak": veri.get("kaynak", ""),
            "hata": veri.get("hata", ""),
        }

    # Canlı liste alınamadıysa: hata metninden ayrıştır, o da yoksa çevrimdışı geçişe izin ver
    if not modeller:
        hata_mod = hata_modellerini_ayristir(hata_metni)
        if hata_mod:
            oneriler = model_oner(b, ham, hata_mod, effort=effort, only_gemini=only_gemini, limit=5)
            return {
                "gecerli": False,
                "dinamik": False,
                "bilinmiyor": False,
                "backend": b,
                "mevcut_model": ham,
                "cozumlenen": oneriler[0]["id"] if oneriler else "",
                "oneriler": oneriler,
                "mevcut_modeller": hata_mod,
                "neden": f"'{ham}' modeli {b} listesinde artık bulunmuyor (kaldırılmış veya adı değişmiş).",
                "kaynak": "hata-ciktisi",
                "hata": veri.get("hata", ""),
            }
        if hata_metni and gecersiz_model_hatasi_mi(hata_metni):
            return {
                "gecerli": False,
                "dinamik": False,
                "bilinmiyor": False,
                "backend": b,
                "mevcut_model": ham,
                "cozumlenen": "",
                "oneriler": [],
                "mevcut_modeller": [],
                "neden": f"'{ham}' modeli {b} tarafından reddedildi.",
                "kaynak": "hata-ciktisi",
                "hata": veri.get("hata", ""),
            }
        return {
            "gecerli": True,
            "dinamik": False,
            "bilinmiyor": True,
            "backend": b,
            "mevcut_model": ham,
            "cozumlenen": ham,
            "oneriler": [],
            "mevcut_modeller": [],
            "neden": "",
            "kaynak": veri.get("kaynak", "hata"),
            "hata": veri.get("hata", ""),
        }

    oneriler = model_oner(b, ham, modeller, effort=effort, only_gemini=only_gemini, limit=5)
    return {
        "gecerli": False,
        "dinamik": False,
        "bilinmiyor": False,
        "backend": b,
        "mevcut_model": ham,
        "cozumlenen": oneriler[0]["id"] if oneriler else "",
        "oneriler": oneriler,
        "mevcut_modeller": modeller,
        "neden": f"'{ham}' modeli {b} listesinde artık bulunmuyor (kaldırılmış veya adı değişmiş).",
        "kaynak": veri.get("kaynak", ""),
        "hata": veri.get("hata", ""),
    }


def aktif_konfigurasyon_denetle(backend: str | None = None, kok: Path = ROOT,
                                zorla: bool = False) -> dict:
    """Projenin şu an yapılandırılmış modelini (DB varsayılanı / env / studio.config / org_chart)
    canlı model kataloğuna göre denetler."""
    kok = Path(kok)
    sys.path.insert(0, str(kok))
    sys.path.insert(0, str(ROOT))

    deney = {}
    cfg_p = kok / "workspace" / "studio.config.json"
    if cfg_p.exists():
        try:
            deney = (json.loads(cfg_p.read_text(encoding="utf-8")).get("deney") or {})
        except (OSError, ValueError):
            deney = {}

    b = (backend or os.getenv("STUDIO_BACKEND") or deney.get("backend") or "agy").strip().lower()
    only_gemini = os.getenv("STUDIO_ONLY_GEMINI") == "1"
    if only_gemini:
        b = "agy"

    kaynak = "dinamik"
    ayarli_model = ""
    try:
        import studio_board as B
        kayitli = B.varsayilan_model_al(b)
        if kayitli:
            ayarli_model = kayitli
            kaynak = "panel/db"
    except Exception:
        pass

    if not ayarli_model:
        env_ad = {"agy": "STUDIO_AGY_MODEL", "claude": "STUDIO_CLAUDE_MODEL", "devin": "STUDIO_DEVIN_MODEL"}.get(b, "")
        if env_ad and os.getenv(env_ad):
            ayarli_model = os.getenv(env_ad, "").strip()
            kaynak = f"env:{env_ad}"

    if not ayarli_model and deney.get("backend", "").lower() == b and deney.get("model"):
        ayarli_model = str(deney["model"]).strip()
        kaynak = "workspace/studio.config.json"

    if not ayarli_model and b == "agy":
        # Eski projelerde workspace/docs/org_chart.json içinde sabit model kalmış olabilir
        for org_p in (kok / "workspace" / "docs" / "org_chart.json", kok / "org_chart.json"):
            if org_p.exists():
                try:
                    org = json.loads(org_p.read_text(encoding="utf-8"))
                    for a in org.get("hierarchy") or []:
                        m = (a.get("model") or "").strip()
                        if m:
                            ayarli_model = m
                            kaynak = str(org_p.relative_to(kok))
                            break
                except (OSError, ValueError):
                    pass
                if ayarli_model:
                    break

    sonuc = model_dogrula(b, ayarli_model, kok=kok, zorla=zorla,
                          effort=os.getenv("STUDIO_EFFORT", "high"),
                          only_gemini=only_gemini)
    sonuc["ayar_kaynagi"] = kaynak
    return sonuc


def tum_katalog(kok: Path = ROOT, zorla: bool = False) -> dict:
    """Web paneli ve CLI için tüm backend'lerin güncel model kataloğunu ve doğrulamasını döner."""
    kok = Path(kok)
    sonuc: dict = {"zaman": time.time(), "backendler": {}}
    aktif_backend = (os.getenv("STUDIO_BACKEND") or "agy").strip().lower()
    try:
        cfg_p = kok / "workspace" / "studio.config.json"
        if cfg_p.exists() and not os.getenv("STUDIO_BACKEND"):
            d = json.loads(cfg_p.read_text(encoding="utf-8")).get("deney") or {}
            if d.get("backend"):
                aktif_backend = d["backend"].strip().lower()
    except (OSError, ValueError):
        pass
    sonuc["aktif_backend"] = aktif_backend

    for b in ("agy", "claude", "devin"):
        veri = modelleri_getir(b, kok=kok, zorla=zorla)
        denetim = aktif_konfigurasyon_denetle(b, kok=kok, zorla=False)
        sonuc["backendler"][b] = {
            "modeller": veri.get("modeller") or [],
            "kaynak": veri.get("kaynak", ""),
            "bayat": bool(veri.get("bayat")),
            "hata": veri.get("hata", ""),
            "ayarli_model": denetim.get("mevcut_model", ""),
            "ayar_kaynagi": denetim.get("ayar_kaynagi", ""),
            "cozumlenen": denetim.get("cozumlenen", ""),
            "gecerli": bool(denetim.get("gecerli", True)),
            "neden": denetim.get("neden", ""),
            "oneriler": denetim.get("oneriler") or [],
        }
    return sonuc


def _etkilesimli_sec(denetim: dict) -> str | None:
    """Terminalde kullanıcıya önerilen + tüm mevcut modelleri gösterip seçim yaptırır."""
    b = denetim["backend"]
    eski = denetim.get("mevcut_model", "")
    oneriler = denetim.get("oneriler") or []
    modeller = denetim.get("mevcut_modeller") or []
    if not modeller:
        return None

    # Önerilenleri üstte göster, ardından kalan tüm modeller
    oneri_ids = {m["id"] for m in oneriler}
    sirali = list(oneriler) + [m for m in modeller if m["id"] not in oneri_ids]

    print(f"\n  ⚠  Ayarlı model '{eski}' artık {b} listesinde bulunmuyor!", file=sys.stderr)
    print(f"     Kaynak: {denetim.get('ayar_kaynagi') or '-'}", file=sys.stderr)
    print(f"\n  Mevcut {b} modelleri (* = önerilen):", file=sys.stderr)
    for i, m in enumerate(sirali, 1):
        isaret = " ★ önerilen" if m["id"] in oneri_ids and i == 1 else (" *" if m["id"] in oneri_ids else "")
        ad_ek = f"  ({m['ad']})" if m.get("ad") and m["ad"] != m["id"] else ""
        print(f"    [{i:2d}] {m['id']}{ad_ek}{isaret}", file=sys.stderr)

    varsayilan = sirali[0]["id"]
    try:
        cevap = input(f"\n  Kullanılacak model [Enter = 1 ({varsayilan}), 0 = iptal]: ").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if cevap == "0":
        return None
    if not cevap:
        return varsayilan
    if cevap.isdigit():
        idx = int(cevap)
        if 1 <= idx <= len(sirali):
            return sirali[idx - 1]["id"]
        print("  Geçersiz numara.", file=sys.stderr)
        return None
    # Doğrudan model adı/kimliği yazıldıysa eşleştir
    eslesen = _eslestir(cevap, sirali, [m["id"] for m in sirali])
    return eslesen or cevap


def main() -> int:
    ap = argparse.ArgumentParser(description="Dinamik AI model listesi ve doğrulama aracı")
    ap.add_argument("--backend", default="", help="agy | claude | devin (boş = aktif backend)")
    ap.add_argument("--yenile", action="store_true", help="önbelleği yoksay, CLI'dan taze çek")
    ap.add_argument("--kontrol", nargs="?", const="__AKTIF__", default=None,
                    help="modeli doğrula (argümansız = proje ayarlı modeli)")
    ap.add_argument("--etkilesimli", action="store_true",
                    help="silinmiş model varsa terminalden yeni model seçtir ve kaydet")
    ap.add_argument("--sec", default="", help="belirtilen modeli backend varsayılanı olarak kaydet")
    ap.add_argument("--json", action="store_true", help="JSON çıktı ver")
    args = ap.parse_args()

    sys.path.insert(0, str(ROOT))
    backend = (args.backend or "").strip().lower()

    if args.sec:
        b = backend or aktif_konfigurasyon_denetle(kok=ROOT).get("backend", "agy")
        d = model_dogrula(b, args.sec, kok=ROOT, zorla=args.yenile)
        if not d["gecerli"] and not d.get("bilinmiyor"):
            print(f"✗ {d['neden']}", file=sys.stderr)
            if d["oneriler"]:
                print("  Önerilen modeller:", ", ".join(m["id"] for m in d["oneriler"][:5]), file=sys.stderr)
            return 2
        hedef_model = d.get("cozumlenen") or args.sec
        import studio_board as B
        ok, msg = B.varsayilan_model_ayarla(b, hedef_model)
        if ok:
            B.motor_oneri_temizle()
            B.clear("model_secimi_bekliyor")
            B.request("reload", kaynak="cli")
        print(("✓ " if ok else "✗ ") + msg)
        return 0 if ok else 1

    if args.kontrol is not None:
        if args.kontrol == "__AKTIF__":
            d = aktif_konfigurasyon_denetle(backend or None, kok=ROOT, zorla=args.yenile)
        else:
            b = backend or aktif_konfigurasyon_denetle(kok=ROOT).get("backend", "agy")
            d = model_dogrula(b, args.kontrol, kok=ROOT, zorla=args.yenile)

        if not d["gecerli"] and args.etkilesimli and sys.stdin.isatty():
            secilen = _etkilesimli_sec(d)
            if secilen:
                import studio_board as B
                ok, msg = B.varsayilan_model_ayarla(d["backend"], secilen)
                if ok:
                    B.motor_oneri_temizle()
                    B.clear("model_secimi_bekliyor")
                    print(f"✓ Yeni varsayılan model kaydedildi: {d['backend']}/{secilen}", file=sys.stderr)
                    if args.json:
                        d["gecerli"] = True
                        d["cozumlenen"] = secilen
                        d["secildi"] = True
                        print(json.dumps(d, ensure_ascii=False, indent=2))
                    return 0
            return 2

        if args.json:
            print(json.dumps(d, ensure_ascii=False, indent=2))
            return 0 if d["gecerli"] else 2

        if d["gecerli"]:
            bilgi = f"{d['backend']}/{d['cozumlenen'] or 'varsayılan'}"
            if d.get("dinamik"):
                print(f"✓ Model (dinamik): {bilgi}")
            elif d.get("bilinmiyor"):
                print(f"! Model listesi doğrulanamadı ({d.get('hata') or 'çevrimdışı'}): {bilgi}")
            else:
                print(f"✓ Model doğrulandı: {bilgi}")
            return 0

        print(f"✗ {d['neden']}", file=sys.stderr)
        if d.get("oneriler"):
            print("  Önerilen modeller:", file=sys.stderr)
            for m in d["oneriler"][:5]:
                ad_ek = f" ({m['ad']})" if m.get("ad") and m["ad"] != m["id"] else ""
                print(f"    • {m['id']}{ad_ek}", file=sys.stderr)
            ilk = d["oneriler"][0]["id"]
            print(f"  Seçmek için: ./basla.sh --model {ilk} {d['backend']}", file=sys.stderr)
        return 2

    if args.json:
        if backend:
            print(json.dumps(modelleri_getir(backend, kok=ROOT, zorla=args.yenile), ensure_ascii=False, indent=2))
        else:
            print(json.dumps(tum_katalog(kok=ROOT, zorla=args.yenile), ensure_ascii=False, indent=2))
        return 0

    hedefler = [backend] if backend else ["agy", "claude", "devin"]
    for b in hedefler:
        d = aktif_konfigurasyon_denetle(b, kok=ROOT, zorla=args.yenile)
        modeller = d.get("mevcut_modeller") or []
        print(f"\n── {b.upper()} ({len(modeller)} model · kaynak: {d.get('kaynak') or '-'}) ──")
        if d.get("gecerli"):
            durum = f"aktif: {d.get('cozumlenen') or 'varsayılan'} ({d.get('ayar_kaynagi')})"
            print(f"  ✓ {durum}")
        else:
            print(f"  ⚠ {d['neden']} (kaynak: {d.get('ayar_kaynagi')})")
            if d.get("oneriler"):
                print(f"    Önerilen: {', '.join(m['id'] for m in d['oneriler'][:3])}")
                print(f"    Değiştir: ./basla.sh --model {d['oneriler'][0]['id']} {b}")
        if d.get("hata"):
            print(f"  ! Uyarı: {d['hata']}")
        for m in modeller[:30]:
            if d.get("gecerli") and m["id"] == d.get("cozumlenen"):
                isaret = " ◀ aktif"
            elif not d.get("gecerli") and m["id"] == d.get("cozumlenen"):
                isaret = " ★ önerilen"
            else:
                isaret = ""
            ad_ek = f"  — {m['ad']}" if m.get("ad") and m["ad"] != m["id"] else ""
            print(f"    • {m['id']}{ad_ek}{isaret}")
        if len(modeller) > 30:
            print(f"    ... +{len(modeller) - 30} model daha (--json ile tümünü gör)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
