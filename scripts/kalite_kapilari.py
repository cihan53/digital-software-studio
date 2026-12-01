#!/usr/bin/env python3
"""
scripts/kalite_kapilari.py
Digital Software Studio — Deterministik Kalite Kapıları (LLM kullanılmaz)

Görev sonrası makine-doğrulanabilir denetimler. Model çağırmaz, token harcamaz.

Alt komutlar:
    smoke            workspace/smoke_checklist.json kontrollerini koşturur
    regresyon        git diff'te kaldırılan fix/koruma referanslarını raporlar
    test-eslestirme  fix görevinde regresyon testi dosyası var mı denetler
    hijyen           kırık symlink'leri temizler, sızan artefaktları raporlar
    snapshot         git status --porcelain çıktısı üretir (görev öncesi anlık)
    degisenler FILE  snapshot dosyasına göre yeni değişen dosyaları listeler

Engine entegrasyonu (studio_engine.py):
    import kalite_kapilari as KK
    pre = KK.porcelain_snapshot()
    ... görev yürütülür ...
    notlar = KK.gorev_kapilari(task, pre)   # -> list[str]
"""

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKSPACE = ROOT / "workspace"
CHECKLIST_FILE = WORKSPACE / "smoke_checklist.json"
UYARI_FILE = WORKSPACE / "docs" / "regresyon_uyarilari.md"

# ---------------------------------------------------------------------------
# Desenler
# ---------------------------------------------------------------------------

# Diff'te SİLİNEN satırlarda aranır: geçmiş hata düzeltmelerine / issue'lara
# yapılan referanslar ve "bunu koru" talimatları.
KORUMA_REF_RE = __import__("re").compile(
    r"(?i)("
    r"TALEP-\d+|ISSUE-\d+|BUG-\d+"
    r"|closes?\s+#\d+|fix(?:es|ed)?\s+#\d+|refs\s+#\d+"
    r"|regresyon|korunacak|asla\s+silme|silinmemeli"
    r"|do\s+not\s+(?:remove|delete)|do\s+not\s+touch|keep\s+this"
    r")"
)

# Bu dosyalar değiştiğinde dev/prod ortam eşliği riski doğar → smoke gate.
CONFIG_PATTERNS = (
    "nuxt.config", "vite.config", "next.config", ".htaccess",
    "robots.txt", "docker-compose", "Dockerfile", "package.json", ".env",
    "nginx", "proxy", "Caddyfile", "wrangler.toml", "vercel.json",
)

# Teknik SEO bütünlük kapısını tetikleyen dosyalar.
SEO_PATTERNS = (
    ".htaccess", "robots.txt", "nuxt.config", "next.config",
    "seo-html", "sitemap",
)

# Fix + test eşleştirme: değişen dosyalarda bunlardan biri olmalı.
TEST_PATTERNS = (
    "/tests/", "/test/", "__tests__/",
    ".spec.", ".test.", "_test.", "test_",
)

# Görev başlığı/açıklamasında geçerse "fix görevi" sayılır.
FIX_KEYWORDS = (
    "fix", "düzelt", "hata", "bug", "onar", "sorun", "regresyon",
    "kırık", "bozuk", "çalışmıyor", "görünmüyor", "açılmıyor",
)


# ---------------------------------------------------------------------------
# Git yardımcıları
# ---------------------------------------------------------------------------

def _git(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git"] + args, cwd=ROOT, capture_output=True, text=True, timeout=30
    )


def porcelain_snapshot() -> set[str]:
    """git status --porcelain satırlarının kümesi (görev öncesi anlık)."""
    res = _git(["status", "--porcelain", "-uall"])   # yeni dizin tek satıra çökmesin (#189)
    if res.returncode != 0:
        return set()
    return {l for l in res.stdout.splitlines() if l.strip()}


def changed_files_since(before: set[str]) -> list[str]:
    """Snapshot'tan sonra durum değişen/yeni dosyalar."""
    after = porcelain_snapshot()
    files = []
    for line in sorted(after - before):
        path = line[3:].strip() if len(line) > 3 else line.strip()
        if " -> " in path:  # rename
            path = path.split(" -> ")[-1]
        path = path.strip('"')
        if path:
            files.append(path)
    return files


def _removed_lines(path: str) -> list[str]:
    """Çalışma ağacı + index'te, HEAD'e göre silinmiş satırlar."""
    removed = []
    for diff_args in (["diff", "HEAD", "--", path],):
        res = _git(diff_args)
        if res.returncode != 0:
            continue
        for line in res.stdout.splitlines():
            if line.startswith("-") and not line.startswith("---"):
                removed.append(line[1:].rstrip())
    return removed


# ---------------------------------------------------------------------------
# Kapı 1: Regresyon koruması — silinen fix/koruma referansları
# ---------------------------------------------------------------------------

def scan_removed_protection_refs(files: list[str]) -> list[str]:
    """Değişen dosyalarda silinmiş TALEP-XXX / issue / koruma referanslarını bulur."""
    findings = []
    for f in files:
        if not (ROOT / f).exists():
            continue  # silinen dosya — diff üretemeyiz
        for line in _removed_lines(f):
            m = KORUMA_REF_RE.search(line)
            if m:
                snippet = line.strip()[:110]
                findings.append(f"{f}: silinen koruma referansı [{m.group(1)}] → {snippet}")
    return findings


def has_test_file(files: list[str]) -> bool:
    low = [f.replace("\\", "/").lower() for f in files]
    return any(any(p in f for p in TEST_PATTERNS) for f in low)


def is_fix_task(task: dict) -> bool:
    if task.get("talep_id"):
        return True
    text = (task.get("title", "") + " " + task.get("description", "")).lower()
    return any(k in text for k in FIX_KEYWORDS)


def touches_config(files: list[str]) -> list[str]:
    low = {f.replace("\\", "/").lower(): f for f in files}
    hits = [orig for lf, orig in low.items()
            if any(p.lower() in lf for p in CONFIG_PATTERNS)]
    return hits


def uyarilari_dosyaya_yaz(task_id: str, basliklar: list[str]):
    """Regresyon/kalite bulgularını kalıcı denetim dosyasına ekler."""
    try:
        UYARI_FILE.parent.mkdir(parents=True, exist_ok=True)
        from datetime import datetime
        blok = [f"\n## [{task_id}] — {datetime.now().strftime('%Y-%m-%d %H:%M')}\n"]
        blok += [f"- {b}" for b in basliklar]
        with UYARI_FILE.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(blok) + "\n")
    except Exception as e:
        print(f"  [UYARI] regresyon_uyarilari.md yazılamadı: {e}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Kapı 2: Smoke checklist (workspace/smoke_checklist.json)
# ---------------------------------------------------------------------------
# Şema:
# {
#   "checks": [
#     {"name": "...", "type": "http", "url": "http://...",
#      "status": 200, "contains": "...", "json_type": "list"},
#     {"name": "...", "type": "cmd", "command": "...", "expect_code": 0}
#   ]
# }

def _http_check(chk: dict) -> str | None:
    """None = geçti, str = hata mesajı."""
    url = chk["url"]
    req = urllib.request.Request(url, headers={"User-Agent": "studio-smoke/1.0"})
    headers: dict[str, str] = {}
    try:
        with urllib.request.urlopen(req, timeout=chk.get("timeout", 8)) as res:
            status = res.status
            headers = {k.lower(): v for k, v in res.headers.items()}
            body = res.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        status = e.code
        headers = {k.lower(): v for k, v in (e.headers.items() if e.headers else [])}
        body = e.read().decode("utf-8", errors="replace") if e.fp else ""
    except Exception as e:
        return f"istek başarısız: {e}"

    expect = chk.get("status", 200)
    if status != expect:
        return f"HTTP {status} (beklenen {expect})"
    if "contains" in chk:
        needles = [chk["contains"]] if isinstance(chk["contains"], str) else list(chk["contains"])
        for needle in needles:
            if needle not in body:
                return f"gövde '{needle}' içermiyor"
    if "not_contains" in chk:
        forbids = [chk["not_contains"]] if isinstance(chk["not_contains"], str) else list(chk["not_contains"])
        for forbid in forbids:
            if forbid in body:
                return f"gövde yasak '{forbid}' içeriyor"
    if "min_length" in chk and len(body) < int(chk["min_length"]):
        return f"gövde çok kısa ({len(body)} < {chk['min_length']})"
    if "header_contains" in chk and isinstance(chk["header_contains"], dict):
        for h_key, h_val in chk["header_contains"].items():
            actual = headers.get(str(h_key).lower(), "")
            if str(h_val).lower() not in actual.lower():
                return f"başlık '{h_key}' beklenen '{h_val}' değerini içermiyor (gerçek: '{actual}')"
    if "json_type" in chk:
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            return "gövde geçerli JSON değil"
        want = {"list": list, "dict": dict}.get(chk["json_type"])
        if want and not isinstance(data, want):
            return f"JSON tipi {type(data).__name__} (beklenen {chk['json_type']})"
    return None


def _cmd_check(chk: dict) -> str | None:
    try:
        res = subprocess.run(
            chk["command"], shell=True, cwd=ROOT,
            capture_output=True, text=True,
            timeout=chk.get("timeout", 60), stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return f"komut {chk.get('timeout', 60)}s içinde bitmedi"
    expect = chk.get("expect_code", 0)
    if res.returncode != expect:
        tail = (res.stderr or res.stdout or "").strip().splitlines()
        detail = tail[-1][:120] if tail else ""
        return f"çıkış kodu {res.returncode} (beklenen {expect}) {detail}"
    if "contains" in chk and chk["contains"] not in (res.stdout or "") + (res.stderr or ""):
        return f"çıktı '{chk['contains']}' içermiyor"
    return None


def smoke_checklist() -> tuple[int, int, list[str]]:
    """(geçen, kalan, hata_mesajları). Checklist yoksa (0,0,[])."""
    if not CHECKLIST_FILE.exists():
        return (0, 0, [])
    try:
        checks = json.loads(CHECKLIST_FILE.read_text(encoding="utf-8")).get("checks", [])
    except Exception as e:
        return (0, 1, [f"smoke_checklist.json okunamadı: {e}"])

    passed, failed, failures = 0, 0, []
    for chk in checks:
        name = chk.get("name", chk.get("url") or chk.get("command") or "?")
        err = _http_check(chk) if chk.get("type") == "http" else _cmd_check(chk)
        if err:
            failed += 1
            failures.append(f"{name}: {err}")
        else:
            passed += 1
    return (passed, failed, failures)


# ---------------------------------------------------------------------------
# Kapı 4: Derleme/import doğrulaması — develop çıktısı gerçekten çalışıyor mu?
# ---------------------------------------------------------------------------
# 'Cannot find module ./geoSearch' sınıfı hatalar UAT'a kadar görünmez kalıyordu.
# Bu kapı görev kapanmadan önce deterministik olarak iki şeyi denetler:
#   a) Değişen kaynak dosyalardaki relative import/require yolları diskte
#      gerçekten bir dosyaya çözülüyor mu?
#   b) workspace/build_checklist.json tanımlıysa oradaki komutlar
#      (vue-tsc, tsc --noEmit, npm run build, flutter analyze ...) geçiyor mu?

BUILD_CHECKLIST_FILE = WORKSPACE / "build_checklist.json"

IMPORT_SPEC_RE = re.compile(
    r"""(?:from|import|require)\s*\(?\s*['"](\.[^'"]+)['"]""")

# Nuxt alias'ları (issue #241): '#shared/x', '~/x', '@/x', '~~/x', '@@/x' — yalnız uygulama dizininde nuxt.config.* varsa denetlenir
ALIAS_SPEC_RE = re.compile(
    r"""(?:from|import|require)\s*\(?\s*['"]((?:#shared|~~|~|@@|@)/[^'"]+)['"]""")

RESOLVE_EXTS = ("", ".ts", ".tsx", ".js", ".jsx", ".vue", ".mjs",
                ".json", ".css", ".scss", ".sass", ".less")
INDEX_FILES = tuple(f"index{e}" for e in
                    (".ts", ".tsx", ".js", ".jsx", ".vue"))

SRC_FILE_EXTS = (".ts", ".tsx", ".js", ".jsx", ".vue", ".mjs")


def _import_cozulur_mu(dosya_dir: Path, spec: str) -> bool:
    """'./geoSearch' gibi relative import'u dosya sisteminde çözmeyi dener."""
    base = dosya_dir / spec
    for ext in RESOLVE_EXTS:
        if Path(str(base) + ext).is_file():
            return True
    if base.is_dir() and any((base / idx).is_file() for idx in INDEX_FILES):
        return True
    # TS ESM (NodeNext/Node16): './foo.js' diskte foo.ts / foo.tsx / foo.d.ts olabilir (#309, TALEP-074)
    if spec.endswith(".js"):
        base_ts = dosya_dir / spec[:-3]
        for ext in (".ts", ".tsx", ".d.ts"):
            if Path(str(base_ts) + ext).is_file():
                return True
        if base_ts.is_dir() and any((base_ts / f"index{e}").is_file() for e in (".ts", ".tsx")):
            return True
    elif spec.endswith(".mjs"):
        base_ts = dosya_dir / spec[:-4]
        for ext in (".mts", ".ts"):
            if Path(str(base_ts) + ext).is_file():
                return True
    return False


def _rel_veya_tam(p: Path) -> str:
    try:
        return str(Path(os.path.normpath(p)).relative_to(ROOT)).replace("\\", "/")
    except ValueError:
        return str(p)


def _uygulama_koku() -> Path | None:
    """Nuxt uygulama dizini (planlama.dizinler.uygulama, veya nuxt.config barındıran src alt dizini)."""
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        import studio_config as SC
        import uygulama_dizini as UD
        d = UD.dizin(SC.load_config(ROOT / "workspace" / "studio.config.json"))
        kok = ROOT / d
        if kok.is_dir() and any(kok.glob("nuxt.config.*")):
            return kok
    except Exception:
        pass

    # Otomatik keşif: workspace/src altında nuxt.config.* barındıran ilk dizin
    src_dir = ROOT / "workspace" / "src"
    if src_dir.is_dir():
        for aday in ("frontend", "web", "app", "ui", "client"):
            d = src_dir / aday
            if d.is_dir() and any(d.glob("nuxt.config.*")):
                return d
        for conf in src_dir.glob("*/nuxt.config.*"):
            return conf.parent

    kok_web = ROOT / "workspace" / "src" / "web"
    return kok_web if kok_web.is_dir() and any(kok_web.glob("nuxt.config.*")) else None


def _alias_adaylari(kok: Path, spec: str) -> list[Path]:
    onek, _, geri = spec.partition("/")
    if onek == "#shared":
        return [kok / "shared" / geri]
    if onek in ("~~", "@@"):
        return [kok / geri]
    return [kok / "app" / geri, kok / geri]           # '~' ve '@': Nuxt 4 srcDir (app/), Nuxt 3 köküne geri düşer


def _alias_cozulur_mu(kok: Path, spec: str) -> bool:
    for base in _alias_adaylari(kok, spec):
        for ext in RESOLVE_EXTS:
            if Path(str(base) + ext).is_file():
                return True
        if base.is_dir() and any((base / idx).is_file() for idx in INDEX_FILES):
            return True
        # TS ESM (NodeNext/Node16)
        if spec.endswith(".js"):
            base_ts = Path(str(base)[:-3])
            for ext in (".ts", ".tsx", ".d.ts"):
                if Path(str(base_ts) + ext).is_file():
                    return True
            if base_ts.is_dir() and any((base_ts / f"index{e}").is_file() for e in (".ts", ".tsx")):
                return True
        elif spec.endswith(".mjs"):
            base_ts = Path(str(base)[:-4])
            for ext in (".mts", ".ts"):
                if Path(str(base_ts) + ext).is_file():
                    return True
    return False


def betik_sozdizimi_hatalari(files: list[str]) -> list[str]:
    """Değişen .sh dosyaları `bash -n`, .mjs/.cjs dosyaları `node --check` ile denetlenir (#255)."""
    import shutil
    hatalar = []
    for f in files:
        p = ROOT / f
        if not p.is_file():
            continue
        if p.suffix in (".sh", ".bash") and shutil.which("bash"):
            cmd = ["bash", "-n", str(p)]
        elif p.suffix in (".mjs", ".cjs") and shutil.which("node"):
            cmd = ["node", "--check", str(p)]
        else:
            continue
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        except (subprocess.TimeoutExpired, OSError):
            continue
        if r.returncode != 0:
            hatalar.append(f"{f}: sözdizimi hatası — {(r.stderr or r.stdout).strip().splitlines()[0][:200] if (r.stderr or r.stdout).strip() else ''}")
    return hatalar


_ADLI_IMPORT_RE = re.compile(r"""import\s+(?!type\b)(?:([A-Za-z_$][\w$]*)\s*,\s*)?\{([^}]*)\}\s*from\s*['"]([^'"]+)['"]""", re.S)
_VARSAYILAN_IMPORT_RE = re.compile(r"""import\s+(?!type\b)([A-Za-z_$][\w$]*)\s*(?:,\s*\{[^}]*\}\s*)?from\s*['"]([^'"]+)['"]""")
_EXPORT_DECL_RE = re.compile(r"\bexport\s+(?:declare\s+)?(?:abstract\s+)?(?:async\s+)?(?:const|let|var|function\s*\*?|class|enum|interface|type|namespace)\s+([A-Za-z_$][\w$]*)")
_EXPORT_LISTE_RE = re.compile(r"\bexport\s*(?:type\s*)?\{([^}]*)\}", re.S)
JS_HEDEF_UZANTILARI = (".ts", ".tsx", ".js", ".jsx", ".mjs")


def _hedef_dosya(taban: Path, spec: str) -> Path | None:
    for ext in RESOLVE_EXTS:
        p = Path(str(taban) + ext)
        if p.is_file():
            return p
    if taban.is_dir():
        for idx in INDEX_FILES:
            if (taban / idx).is_file():
                return taban / idx
    # TS ESM (NodeNext/Node16): './foo.js' diskte foo.ts / foo.tsx / foo.d.ts olabilir (#309, TALEP-074)
    if spec.endswith(".js"):
        base_str = str(taban)[:-3]
        for ext in (".ts", ".tsx", ".d.ts"):
            p = Path(base_str + ext)
            if p.is_file():
                return p
        base_p = Path(base_str)
        if base_p.is_dir():
            for idx in ("index.ts", "index.tsx"):
                if (base_p / idx).is_file():
                    return base_p / idx
    elif spec.endswith(".mjs"):
        base_str = str(taban)[:-4]
        for ext in (".mts", ".ts"):
            p = Path(base_str + ext)
            if p.is_file():
                return p
    return None


def _dis_aktarimlar(hedef: Path) -> tuple[set[str], bool, bool] | None:
    """(adlı dışa aktarımlar, varsayılan var mı, bilinmeyen/dinamik mi). Yalnız JS/TS hedefler; belirsizse None (denetlenmez)."""
    if hedef.suffix not in JS_HEDEF_UZANTILARI:
        return None
    try:
        m = hedef.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if re.search(r"\bexport\s*\*\s*(?:as\s+\w+\s*)?from\b", m) or "module.exports" in m or re.search(r"\bexports\.\w+\s*=", m):
        return None                                                       # wildcard/CommonJS: dışa aktarım listesi kesin bilinemez
    adlar = set(_EXPORT_DECL_RE.findall(m))
    for blok in _EXPORT_LISTE_RE.findall(m):
        for parca in blok.split(","):
            p = re.sub(r"^\s*type\s+", "", parca.strip())
            if not p:
                continue
            adlar.add(re.split(r"\s+as\s+", p)[-1].strip())            # 'a as b' → dışarıdan b görünür
    varsayilan = bool(re.search(r"\bexport\s+default\b", m)) or "default" in adlar
    return adlar, varsayilan, False


def adli_import_hatalari(p: Path, metin: str, kok: Path | None) -> list[str]:
    """Hedef modülde olmayan adlandırılmış/varsayılan import'lar (#309). Yalnız çözülebilen JS/TS hedefler; yanlış pozitiften kaçınmak için belirsizse sessiz."""
    import difflib
    hatalar = []
    rel = _rel_veya_tam(p)

    def hedef_bul(spec: str) -> Path | None:
        if spec.startswith("."):
            return _hedef_dosya(p.parent / spec, spec)
        if kok is not None and re.match(r"(?:#shared|~~|~|@@|@)/", spec):
            for b in _alias_adaylari(kok, spec):
                h = _hedef_dosya(b, spec)
                if h:
                    return h
        return None

    for varsayilan_ad, liste, spec in _ADLI_IMPORT_RE.findall(metin):
        hedef = hedef_bul(spec)
        bilgi = _dis_aktarimlar(hedef) if hedef else None
        if not bilgi:
            continue
        adlar, var_default, _ = bilgi
        for parca in liste.split(","):
            p_ = parca.strip()
            if not p_ or p_.startswith("type "):
                continue
            ad = re.split(r"\s+as\s+", p_)[0].strip()
            if ad and ad not in adlar:
                oner = difflib.get_close_matches(ad, sorted(adlar), n=2, cutoff=0.5)
                hatalar.append(f"{rel}: '{ad}' ('{spec}' → {_rel_veya_tam(hedef)}) içinde dışa aktarılmıyor"
                               + (f"; en yakın: {', '.join(oner)}" if oner else "") + (f" (dışa aktarılanlar: {', '.join(sorted(adlar)[:8])})" if adlar else ""))
        if varsayilan_ad and not var_default:
            hatalar.append(f"{rel}: varsayılan import '{varsayilan_ad}' ('{spec}') için hedefte 'export default' yok")
    for ad, spec in _VARSAYILAN_IMPORT_RE.findall(metin):
        hedef = hedef_bul(spec)
        bilgi = _dis_aktarimlar(hedef) if hedef else None
        if bilgi and not bilgi[1] and not any(f"varsayılan import '{ad}'" in h for h in hatalar):
            hatalar.append(f"{rel}: varsayılan import '{ad}' ('{spec}') için hedefte 'export default' yok")
    return hatalar


def import_cozumleme_hatalari(files: list[str]) -> list[str]:
    """Değişen src dosyalarındaki çözülemeyen relative ve (Nuxt uygulamasında) alias import'larını döner."""
    hatalar = []
    kok = _uygulama_koku()
    for f in files:
        rel = f.replace("\\", "/")
        if not rel.endswith(SRC_FILE_EXTS):
            continue
        p = ROOT / rel
        if not p.is_file():
            continue
        try:
            metin = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        for spec in set(IMPORT_SPEC_RE.findall(metin)):
            if not _import_cozulur_mu(p.parent, spec):
                hatalar.append(f"{rel}: '{spec}' çözülemedi (aranan: {_rel_veya_tam(p.parent / spec)}[.ts|.js|.vue|/index...])")
        if kok is not None:
            for spec in set(ALIAS_SPEC_RE.findall(metin)):
                if not _alias_cozulur_mu(kok, spec):
                    aranan = ", ".join(_rel_veya_tam(b) for b in _alias_adaylari(kok, spec))
                    hatalar.append(f"{rel}: '{spec}' çözülemedi (alias; aranan: {aranan}[.ts|.js|.vue|/index...])")
        if rel.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs")):                      # .vue dosyalarında script bloğu ayrıştırılmaz (yanlış pozitif riski)
            hatalar += adli_import_hatalari(p, metin, kok)
    return hatalar


_OZEL_TOKEN_RE = re.compile(r"<\|[a-z_]{2,20}\|>")
_SOZDIZIMI_UZANTILARI = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".vue")
_VUE_SCRIPT_RE = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.S)


def _esbuild_yolu(kok: Path | None) -> str | None:
    import shutil
    env = os.getenv("STUDIO_ESBUILD")
    if env and Path(env).is_file():
        return env
    adaylar = []
    if kok is not None:
        adaylar.append(kok / "node_modules" / ".bin" / "esbuild")
    adaylar += [p / "node_modules" / ".bin" / "esbuild" for p in (ROOT / "workspace" / "src").glob("*") if p.is_dir()]
    for a in adaylar:
        if a.is_file():
            return str(a)
    return shutil.which("esbuild")


def sozdizimi_hatalari(files: list[str]) -> list[str]:
    """Değişen kaynakta (1) modelin sızdırdığı özel-token artefaktları (<|close|>…) ve (2) esbuild ile .ts/.js/.vue(script) sözdizimi hataları (#315).
    esbuild yoksa yalnız artefakt taraması yapılır (yanlış alarm yok). Örn. yorum içindeki '**/' erken kapanışı da yakalanır."""
    import shutil
    hatalar = []
    kok = _uygulama_koku()
    esb = _esbuild_yolu(kok)
    for f in files:
        rel = f.replace("\\", "/")
        if not rel.endswith(_SOZDIZIMI_UZANTILARI + (".css", ".json")):
            continue
        p = ROOT / rel
        if not p.is_file():
            continue
        try:
            metin = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _OZEL_TOKEN_RE.search(metin):
            satir = next((i for i, ln in enumerate(metin.splitlines(), 1) if _OZEL_TOKEN_RE.search(ln)), 0)
            hatalar.append(f"{rel}:{satir}: modelin sızdırdığı özel token artefaktı (<|…|>) — dosya derlenemez; bu satırları sil")
            continue
        if not esb or not rel.endswith(_SOZDIZIMI_UZANTILARI):
            continue
        if rel.endswith(".vue"):
            bloklar = [(a, g) for a, g in _VUE_SCRIPT_RE.findall(metin) if g.strip()]
            parcalar = [("ts" if "lang=\"ts\"" in a or "lang='ts'" in a else "js", g) for a, g in bloklar]
        else:
            parcalar = [("ts" if rel.endswith((".ts", ".tsx")) else "js", metin)]
        for loader, kod in parcalar:
            try:
                r = subprocess.run([esb, f"--loader={'tsx' if rel.endswith(('.tsx', '.jsx')) else loader}", "--log-level=error"], input=kod.encode("utf-8"),
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
            except (subprocess.TimeoutExpired, OSError):
                continue
            if r.returncode != 0:
                hata_metni = (r.stderr or b"").decode("utf-8", "replace")          # esbuild alıntısı çok baytlı karakteri kesebilir
                ilk = next((ln.strip() for ln in hata_metni.splitlines() if "ERROR" in ln), hata_metni.strip()[:120])
                konum = next((ln.strip() for ln in hata_metni.splitlines() if "<stdin>:" in ln), "")
                hatalar.append(f"{rel}: sözdizimi hatası — {ilk[:110]} {konum[:60]}".strip())
                break
    return hatalar


def build_checklist() -> tuple[int, int, list[str]]:
    """workspace/build_checklist.json'daki derleme/doğrulama komutlarını koşturur.

    Şema:
    {"checks": [{"name": "frontend typecheck",
                 "command": "npx vue-tsc --noEmit",
                 "cwd": "workspace/src/frontend", "timeout_s": 180}]}
    """
    if not BUILD_CHECKLIST_FILE.exists():
        return (0, 0, [])
    try:
        checks = json.loads(BUILD_CHECKLIST_FILE.read_text(
            encoding="utf-8")).get("checks", [])
    except Exception as e:
        return (0, 1, [f"build_checklist.json okunamadı: {e}"])

    passed, failed, failures = 0, 0, []
    for chk in checks:
        name = chk.get("name", chk.get("command") or "?")
        cwd = ROOT / chk.get("cwd", ".")
        try:
            res = subprocess.run(chk.get("command", "true"), shell=True,
                                 cwd=cwd, capture_output=True, text=True,
                                 timeout=int(chk.get("timeout_s", 180)))
        except Exception as e:
            failed += 1
            failures.append(f"{name}: çalıştırılamadı ({e})")
            continue
        if res.returncode == 0:
            passed += 1
        else:
            failed += 1
            tail = (res.stdout + "\n" + res.stderr).strip().splitlines()
            failures.append(f"{name}: exit {res.returncode} — "
                            + " | ".join(tail[-4:])[:200])
    return (passed, failed, failures)


# ---------------------------------------------------------------------------
# Kapı 5: Çalışma alanı hijyeni + "çözüm kaynağa uygulandı mı" doğrulaması
# ---------------------------------------------------------------------------
# Saha gözlemleri:
#  a) Araçlı ajanlar workspace/ kökünde kırık symlink (göreli yol hatasıyla
#     'workspace/workspace/...' çift-yolu) ve sızıntı artefaktlar bırakıyor;
#     'git add -A' ile repoya sızıp ortamı bozuyorlar.
#  b) Geliştirici ajan düzeltmeyi raporunda anlatıp kaynak dosyaya hiç
#     yazmayabiliyor (TALEP-041 vakası): _CIKTI.md üretilir, kod değişmez.

# workspace/ kökünde bulunması şüpheli isimler — gerçek proje dosyaları
# workspace/src/ altında yaşar; kök yalnızca çalışma alanıdır.
SIZINTI_ISIM_RE = re.compile(
    r"(?i)^(package\.json|package-lock\.json|yarn\.lock|pnpm-lock\.yaml|"
    r"node_modules|composer\.(json|lock)|requirements\.txt|pyproject\.toml|"
    r"Gemfile(\.lock)?|go\.(mod|sum)|Cargo\.(toml|lock)|_CIKTI.*\.md|"
    r"test-results|playwright-report)$")

# workspace/src/ altında kaynak dosya sayılmayan üretim artefaktları ve çift uzantılı hatalı dosyalar
TEST_CIKTI_DIZINLERI = {"playwright-report", "test-results"}
SRC_ARTEFAKT_RE = re.compile(
    r"(?i)(^|/)_CIKTI[^/]*\.md$|(^|/)(test-results|playwright-report)(/|$)|.*\.(?:js|ts|vue|mjs|cjs)\.(?:ts|js|vue|mjs|cjs)$")

# Hijyen taramasında içine girilmeyen ağır/üretim dizinleri
_HIJYEN_SKIP = {"node_modules", ".git", ".nuxt", ".output", "dist", "build",
                ".history", ".stale", ".trace", "__pycache__", ".dart_tool"}


def _rel(p: Path) -> str:
    return str(p.relative_to(ROOT)).replace("\\", "/")


def _calisma_alani_tara() -> tuple[list[str], list[str]]:
    """workspace/ altında sığ tarama → (kırık symlink'ler, sızan artefaktlar).

    Git'ten bağımsız dosya sistemi taraması: gitignore'a takılan artefaktlar
    da yakalanır. Kök + 3 seviye iner (workspace/src/<alt>/<dosya> kapsanır),
    ağır üretim dizinlerine girilmez.
    """
    symlinks, artefakt = [], []
    if not WORKSPACE.is_dir():
        return symlinks, artefakt
    duzey = [WORKSPACE]
    for _ in range(4):
        yeni = []
        for d in duzey:
            try:
                cocuklar = list(d.iterdir())
            except OSError:
                continue
            for p in cocuklar:
                rel = _rel(p)
                if p.is_symlink():
                    if not p.exists():
                        symlinks.append(rel)
                    continue
                kalan = rel[len("workspace/"):]
                if "/" not in kalan and SIZINTI_ISIM_RE.match(p.name):
                    artefakt.append(rel)
                    continue
                if rel.startswith("workspace/src/") and SRC_ARTEFAKT_RE.search(rel):
                    artefakt.append(rel)
                    continue
                if p.is_dir() and p.name not in _HIJYEN_SKIP:
                    yeni.append(p)
        duzey = yeni
    return symlinks, artefakt


def calisma_alani_hijyeni(files: list[str] | None = None) -> tuple[list[str], list[str]]:
    """Çalışma alanı hijyen denetimi → (otomatik temizlenenler, bulgular).

    - Hedefsiz (kırık) symlink'ler hiçbir yere işaret etmediği için güvenle
      silinir ve 'temizlenen' olarak raporlanır.
    - workspace/ köküne veya workspace/src/ içine sızan artefaktlar
      (_CIKTI.md, test-results/, yabancı package.json/node_modules vb.)
      silinmez; yalnızca bulgu olarak raporlanır — kanıt veya kasıtlı
      dosya olabilirler.
    """
    temizlenen, bulgular = [], []

    kirli, artefakt = _calisma_alani_tara()
    for rel in kirli:
        try:
            (ROOT / rel).unlink()
            temizlenen.append(rel)
        except OSError as e:
            bulgular.append(f"{rel}: kırık symlink silinemedi ({e})")

    # Sızıntı adayları: dosya sistemi taraması + görev diff'inden gelenler.
    adaylar = set(artefakt)
    for f in files or []:
        rel = f.replace("\\", "/").rstrip("/")
        if not rel.startswith("workspace/"):
            continue
        kalan = rel[len("workspace/"):]
        if "/" not in kalan and SIZINTI_ISIM_RE.match(kalan):
            adaylar.add(rel)
        if SRC_ARTEFAKT_RE.search(rel):
            adaylar.add(rel)

    for rel in sorted(adaylar):
        p = ROOT / rel
        if rel in temizlenen or not (p.exists() or p.is_symlink()):
            continue
        # Yeniden üretilebilir test çıktı dizinleri (playwright-report, test-results) kaynak ağacında alarm değil temizlik konusudur (#239)
        if rel.startswith("workspace/src/") and p.is_dir() and not p.is_symlink() and p.name in TEST_CIKTI_DIZINLERI:
            try:
                shutil.rmtree(p)
                temizlenen.append(rel)
                continue
            except OSError as e:
                bulgular.append(f"{rel}: test çıktı dizini silinemedi ({e})")
                continue
        bulgular.append(f"{rel}: çalışma alanına sızan artefakt")
    return temizlenen, bulgular


def kaynak_degisti_mi(task: dict, files: list[str]) -> bool | None:
    """Develop görevi workspace/src hedefliyorsa gerçek kaynak değişikliği şart.

    True/False = kapı kararı; None = kapı bu göreve uygulanamaz.
    '_CIKTI.md' gibi çıktı artefaktları ve test raporu dizinleri kaynak
    değişikliği sayılmaz.
    """
    if task.get("phase") != "develop":
        return None
    outputs = [o.replace("\\", "/") for o in task.get("outputs", [])]
    if not any(o.startswith("workspace/src") for o in outputs):
        return None
    for f in files:
        rel = f.replace("\\", "/").rstrip("/")
        if rel.startswith("workspace/src/") and not SRC_ARTEFAKT_RE.search(rel):
            return True
    return False


# ---------------------------------------------------------------------------
# Kapı 5: Teknik SEO Bütünlüğü (statik/deterministik denetim, LLM'siz)
# ---------------------------------------------------------------------------

def touches_seo(files: list[str]) -> list[str]:
    low = {f.replace("\\", "/").lower(): f for f in files}
    return [orig for lf, orig in low.items()
            if any(p.lower() in lf for p in SEO_PATTERNS)]


def _seo_dosyalari_bul() -> list[str]:
    """Projedeki bilinen SEO yapılandırma dosyalarını tarar."""
    bulunan: list[str] = []
    skip = {".git", "node_modules", ".nuxt", ".output", "dist", ".venv", "__pycache__"}
    for taban in (WORKSPACE, ROOT):
        if not taban.exists():
            continue
        duzey = [taban]
        for _ in range(5):
            yeni = []
            for d in duzey:
                try:
                    entries = list(d.iterdir())
                except OSError:
                    continue
                for p in entries:
                    if p.name in skip or p.is_symlink():
                        continue
                    if p.is_file():
                        nl = p.name.lower()
                        if nl in (".htaccess", "robots.txt", "nuxt.config.ts", "nuxt.config.js"):
                            try:
                                rel = str(p.relative_to(ROOT)).replace("\\", "/")
                                if rel not in bulunan:
                                    bulunan.append(rel)
                            except ValueError:
                                pass
                    elif p.is_dir():
                        yeni.append(p)
            duzey = yeni
    return sorted(bulunan)


def seo_butunluk_hatalari(files: list[str] | None = None) -> list[str]:
    """Teknik SEO kritik ihlallerini (LLM'siz) yakalar.

    Denetlenen kırılmaz kurallar:
    1. .htaccess: Kök URL (/) isteği /200.html boş SPA kabuğuna düşmemelidir.
    2. .htaccess: Dinamik 2-segment istasyon/detay kuralı varsa il rehberi
       (sarj-istasyonlari) ondan önce yakalanmalıdır.
    3. robots.txt: `Disallow: /api/` yasaktır (Googlebot JS render sırasında
       API verisini çekemez; indeksleme engeli için X-Robots-Tag: noindex kullanılır).
    4. nuxt.config.*: `app.head.htmlAttrs.lang` tanımlı olmalıdır (<html lang>).
    """
    hedefler = _seo_dosyalari_bul() if files is None else files
    hatalar: list[str] = []

    for f in hedefler:
        rel = f.replace("\\", "/")
        p = ROOT / rel
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        name = p.name.lower()

        if name == ".htaccess":
            active_lines = [
                ln.strip() for ln in text.splitlines()
                if ln.strip() and not ln.strip().startswith("#")
            ]
            active_joined = "\n".join(active_lines)

            # Kural 1: /200.html fallback kök (/) isteğini yutmasın
            has_200_catchall = bool(
                re.search(r"RewriteRule\s+\^\(\.\*\)\$\s+/200\.html", active_joined)
                or re.search(r"RewriteRule\s+\.\*\s+/200\.html", active_joined)
            )
            if has_200_catchall:
                idx_root = active_joined.find("RewriteRule ^$ /index.html")
                idx_200 = active_joined.find("/200.html")
                root_excluded = bool(
                    re.search(r"RewriteCond\s+%\{REQUEST_URI\}\s+!\^/\$", active_joined)
                    or (idx_root != -1 and idx_root < idx_200)
                )
                if not root_excluded:
                    hatalar.append(
                        f"{rel}: .htaccess kök URL (/) isteğini /index.html yerine /200.html "
                        "boş SPA kabuğuna düşürüyor — /200.html öncesinde `RewriteRule ^$ /index.html [L]` zorunludur"
                    )

            # Kural 2: 2-segment genel istasyon kuralı /<il>/sarj-istasyonlari rotasını yutmasın
            has_station_catchall = "seo-html/station/" in active_joined
            has_region_routes = "sarj-istasyonlari" in active_joined
            if has_station_catchall and has_region_routes:
                idx_station = active_joined.find("seo-html/station/")
                idx_city = active_joined.find("seo-html/city/")
                city_excluded = bool(
                    re.search(r"sarj-istasyonlari", active_joined[:idx_station])
                    and (idx_city != -1 and idx_city < idx_station
                         or re.search(r"RewriteCond[^\n]*sarj-istasyonlari", active_joined[:idx_station]))
                )
                if not city_excluded:
                    hatalar.append(
                        f"{rel}: genel 2-segment seo-html/station kuralı `/<il>/sarj-istasyonlari` "
                        "sayfalarını yakalayıp 404 üretebilir — il kuralı (seo-html/city) önce gelmelidir"
                    )

        elif name == "robots.txt":
            for ln in text.splitlines():
                stripped = ln.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if re.match(r"(?i)^Disallow\s*:\s*/api/?(\s|$)", stripped):
                    hatalar.append(
                        f"{rel}: robots.txt içinde `Disallow: /api/` var — Googlebot JS render "
                        "sırasında API verisini çekemez; indeksleme engeli için API yanıtlarında "
                        "`X-Robots-Tag: noindex` kullanılmalıdır"
                    )
                    break

        elif name in ("nuxt.config.ts", "nuxt.config.js"):
            if re.search(r"\bhead\s*:\s*\{", text):
                has_lang = bool(
                    re.search(r"htmlAttrs\s*:\s*\{[^}]*\blang\s*:", text, re.S)
                )
                if not has_lang:
                    hatalar.append(
                        f"{rel}: app.head.htmlAttrs.lang eksik (<html lang=\"...\"> tanımlanmalıdır)"
                    )

    return hatalar


# ---------------------------------------------------------------------------
# Birleşik görev kapısı — engine bunu çağırır
# ---------------------------------------------------------------------------

def gorev_kapilari(task: dict, pre_snapshot: set[str]) -> list[str]:
    """Görev sonrası deterministik kapılar. Dönen liste pano notuna eklenir."""
    notes = []
    files = changed_files_since(pre_snapshot)

    # 0a) Kaynak uygulandı mı — develop çıktısı yalnızca rapor/artefakt ise
    #     dosya listesi boş olsa bile yakala.
    if not task.get("onarim_muaf") and kaynak_degisti_mi(task, files) is False:
        msg = ("develop görevi workspace/src hedefliyor ama gerçek kaynak "
               "dosya değişmedi — çözüm yalnızca rapora/çıktı dokümanına "
               "yazılmış olabilir")
        print(f"   ⚠️  [KAYNAK KAPISI] {msg}")
        uyarilari_dosyaya_yaz(
            task.get("id", "?"),
            [msg + f" — dosyalar: {', '.join(files[:8]) or 'yok'}"])
        notes.append("kaynak uygulanmadı")

    # 0b) Çalışma alanı hijyeni — kırık symlink'ler temizlenir, sızan
    #     artefaktlar raporlanır (diff listesinden bağımsız çalışır).
    temizlenen, bulgular = calisma_alani_hijyeni(files)
    if temizlenen:
        print(f"   🧹 [HİJYEN] {len(temizlenen)} kırık symlink otomatik temizlendi:")
        for s in temizlenen[:6]:
            print(f"         - {s}")
        notes.append(f"hijyen: {len(temizlenen)} kırık symlink temizlendi")
    if bulgular:
        print(f"   ⚠️  [HİJYEN KAPISI] {len(bulgular)} sızan artefakt tespit edildi:")
        for b in bulgular[:6]:
            print(f"         - {b}")
        uyarilari_dosyaya_yaz(task.get("id", "?"), bulgular)
        notes.append(f"hijyen ihlali ({len(bulgular)})")

    if not files:
        return notes

    # 1) Silinen koruma referansları
    findings = scan_removed_protection_refs(files)
    if findings:
        print(f"   ⚠️  [REGRESYON TARAMASI] {len(findings)} koruma referansı kaldırılmış:")
        for f_ in findings[:6]:
            print(f"         - {f_}")
        uyarilari_dosyaya_yaz(task.get("id", "?"), findings)
        notes.append(f"{len(findings)} koruma referansı kaldırıldı (regresyon_uyarilari.md)")

    # 2) Fix + regresyon testi eşleştirmesi
    if is_fix_task(task) and not has_test_file(files):
        msg = "fix görevi tamamlandı ama değişen dosyalarda test yok (regresyon testi eksik)"
        print(f"   ⚠️  [FIX+TEST KAPISI] {msg}")
        uyarilari_dosyaya_yaz(task.get("id", "?"), [msg + f" — dosyalar: {', '.join(files[:8])}"])
        notes.append("regresyon testi eksik")

    # 3) Config değişikliği veya test fazı → ortam eşliği smoke gate
    cfg = touches_config(files)
    is_test_phase = task.get("phase") == "test"
    if cfg:
        print(f"   🔧 [ORTAM EŞLİĞİ] Config dosyası değişti: {', '.join(cfg)}")
    if cfg or is_test_phase:
        passed, failed, failures = smoke_checklist()
        if passed + failed == 0:
            notes.append("smoke checklist tanımlı değil" if not cfg
                         else "config değişikliği — smoke checklist tanımlı değil")
        elif failed == 0:
            print(f"         ✅ Smoke checklist geçti ({passed}/{passed})")
            notes.append(f"smoke {passed}/{passed}")
        else:
            print(f"         ⚠️  Smoke checklist başarısız ({failed} hata):")
            for f_ in failures[:6]:
                print(f"             - {f_}")
            notes.append(f"smoke başarısız ({failed})")

    # 3b) Betik sözdizimi (workspace/ altındaki .sh/.mjs/.cjs): bozuk betik görevi tamamlandı sayılmaz (#255)
    betikler = [f for f in files if f.replace("\\", "/").startswith("workspace/") and f.endswith((".sh", ".bash", ".mjs", ".cjs"))]
    if betikler:
        bsz = betik_sozdizimi_hatalari(betikler)
        if bsz:
            print(f"   ⚠️  [BETİK KAPISI] {len(bsz)} betikte sözdizimi hatası:")
            for f_ in bsz[:6]:
                print(f"         - {f_}")
            uyarilari_dosyaya_yaz(task.get("id", "?"), bsz)
            notes.append(f"derleme başarısız (betik {len(bsz)})")

    # 3c) Teknik SEO bütünlük kapısı (.htaccess, robots.txt, nuxt.config vb.)
    seo_files = touches_seo(files)
    if seo_files:
        seo_err = seo_butunluk_hatalari(seo_files)
        if seo_err:
            print(f"   ⚠️  [SEO KAPISI] {len(seo_err)} teknik SEO ihlali tespit edildi:")
            for f_ in seo_err[:6]:
                print(f"         - {f_}")
            uyarilari_dosyaya_yaz(task.get("id", "?"), seo_err)
            notes.append(f"seo başarısız ({len(seo_err)})")
        else:
            print(f"         ✅ Teknik SEO bütünlük kapısı geçti ({len(seo_files)} dosya)")

    # 4) Develop çıktısı doğrulaması — kaynak dosya değiştiyse kod çalışmalı
    src_files = [f for f in files
                 if f.replace("\\", "/").startswith("workspace/src/")]
    if src_files:
        imp = import_cozumleme_hatalari(src_files) + sozdizimi_hatalari(src_files)
        if imp:
            print(f"   ⚠️  [İMPORT KAPISI] {len(imp)} çözülemeyen import:")
            for f_ in imp[:6]:
                print(f"         - {f_}")
            uyarilari_dosyaya_yaz(task.get("id", "?"), imp)
            notes.append(f"derleme başarısız (import {len(imp)})")

        bp, bf, bfail = build_checklist()
        if bp + bf > 0:
            if bf == 0:
                print(f"         ✅ Build checklist geçti ({bp}/{bp})")
                notes.append(f"derleme {bp}/{bp}")
            else:
                print(f"         ⚠️  Build checklist başarısız ({bf} hata):")
                for f_ in bfail[:6]:
                    print(f"             - {f_}")
                uyarilari_dosyaya_yaz(task.get("id", "?"), bfail)
                notes.append(f"derleme başarısız ({bf})")
    return notes


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _cli_smoke() -> int:
    passed, failed, failures = smoke_checklist()
    if passed + failed == 0:
        print("[i] workspace/smoke_checklist.json tanımlı değil — kapı atlandı.")
        return 0
    for f_ in failures:
        print(f"  ✗ {f_}")
    print(f"smoke: {passed} geçti, {failed} başarısız")
    return 1 if failed else 0


def _cli_regresyon(files: list[str]) -> int:
    if not files:
        files = changed_files_since(set())
    findings = scan_removed_protection_refs(files)
    for f_ in findings:
        print(f"  ⚠️  {f_}")
    print(f"regresyon taraması: {len(findings)} bulgu ({len(files)} dosya)")
    return 1 if findings else 0


def _cli_test_eslestirme(files: list[str]) -> int:
    if not files:
        files = changed_files_since(set())
    ok = has_test_file(files)
    print("test dosyası: " + ("VAR" if ok else "YOK") + f" ({len(files)} değişen dosya)")
    return 0 if ok else 1


def _cli_hijyen() -> int:
    temiz, bulgu = calisma_alani_hijyeni(changed_files_since(set()))
    for s in temiz:
        print(f"  🧹 temizlendi: {s}")
    for b in bulgu:
        print(f"  ⚠️  {b}")
    print(f"hijyen: {len(temiz)} kırık symlink temizlendi, {len(bulgu)} bulgu")
    return 1 if bulgu else 0


def _cli_seo(files: list[str]) -> int:
    findings = seo_butunluk_hatalari(files if files else None)
    for f_ in findings:
        print(f"  ⚠️  {f_}")
    print(f"seo bütünlük denetimi: {len(findings)} bulgu")
    return 1 if findings else 0


def main():
    import argparse
    p = argparse.ArgumentParser(description="Deterministik kalite kapıları")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("smoke")
    r = sub.add_parser("regresyon"); r.add_argument("files", nargs="*")
    t = sub.add_parser("test-eslestirme"); t.add_argument("files", nargs="*")
    s = sub.add_parser("seo"); s.add_argument("files", nargs="*")
    sub.add_parser("snapshot")
    sub.add_parser("hijyen")
    d = sub.add_parser("degisenler"); d.add_argument("snapshot_file")

    args = p.parse_args()
    if args.cmd == "smoke":
        sys.exit(_cli_smoke())
    if args.cmd == "regresyon":
        sys.exit(_cli_regresyon(args.files))
    if args.cmd == "test-eslestirme":
        sys.exit(_cli_test_eslestirme(args.files))
    if args.cmd == "seo":
        sys.exit(_cli_seo(args.files))
    if args.cmd == "snapshot":
        print("\n".join(sorted(porcelain_snapshot())))
        return
    if args.cmd == "hijyen":
        sys.exit(_cli_hijyen())
    if args.cmd == "degisenler":
        before = set(Path(args.snapshot_file).read_text().splitlines())
        print("\n".join(changed_files_since(before)))
        return


if __name__ == "__main__":
    main()
