#!/usr/bin/env python3
"""
scripts/musteri_temsilcisi.py
Digital Software Studio — Müşteri Sohbet Odası Temsilcisi

Müşteriyle doğal bir sohbet yürüterek talebi netleştirir. Netleşen talep
'taslak' olarak müşteriye sunulur; müşteri ONAYLAYINCA musteri_talepleri
yeni_talep() üzerinden havuza girer ve mevcut triage/planlama zinciri
değişmeden işler.

Veriler studio.db'de tutulur: sohbet_oturumlari + sohbet_mesajlari.

Çevre değişkenleri:
  STUDIO_SOHBET_AGENT=0    → LLM devre dışı; mesaj doğrudan taslak talebe çevrilir.
  STUDIO_SOHBET_BACKEND    → temsilci motoru (agy|devin|claude); panel override'ı üstün gelir.
  STUDIO_SOHBET_MODEL      → temsilci modeli (boş = sağlayıcıdan dinamik seçim; ör. gemini-4-neon-high, swe-2, opus).
  STUDIO_SOHBET_EFFORT     → effort düzeyi.

Motor seçimi öncelik zinciri: panel override (motor_override 'SOHBET')
> STUDIO_SOHBET_* env > org_chart rolü > global varsayılan.
"""

import json
import os
import re
import sys
import uuid
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import studio_board as B
import musteri_talepleri as MT

ROL_ID = "musteri_temsilcisi"
SOHBET_AGENT = os.getenv("STUDIO_SOHBET_AGENT", "1") != "0"
SOHBET_HEDEF = "SOHBET"  # motor_override tablosundaki rezerve hedef kimliği

VARSAYILAN_AGENT = {
    "id": ROL_ID,
    "title": "Müşteri Temsilcisi",
    "system_prompt": (
        "Sen Digital Software Studio'nun müşteri temsilcisisin. Müşteriyle "
        "sohbet ederek talebini netleştirirsin. Yanıtın her zaman geçerli JSON: "
        '{"yanit": "...", "taslak": null | {"tur": "HATA", "oncelik": "NORMAL", '
        '"sayfa_url": "/", "baslik": "...", "aciklama": "..."}}'
    ),
    "outputs": [],
    "stage": "service",
}


def _simdi() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _agent() -> dict:
    """org_chart.json'daki musteri_temsilcisi rolü; yoksa varsayılan."""
    try:
        org_yol = ROOT / "workspace" / "docs" / "org_chart.json"      # yalıtım: projeye özel dosya workspace/docs/ öncelikli
        if not org_yol.exists():
            org_yol = ROOT / "org_chart.json"
        org = json.loads(org_yol.read_text(encoding="utf-8"))
        for a in org.get("hierarchy", []):
            if a.get("id") == ROL_ID:
                return a
    except Exception:
        pass
    return VARSAYILAN_AGENT


# ---------------------------------------------------------------- oturum

def oturum_ac(musteri_adi: str = "") -> str:
    oid = uuid.uuid4().hex[:12]
    conn = B.db_conn()
    try:
        conn.execute(
            "INSERT INTO sohbet_oturumlari (id, olusturma, son_aktivite, durum) "
            "VALUES (?, ?, ?, 'ACIK')",
            (oid, _simdi(), _simdi()))
        conn.commit()
    finally:
        conn.close()
    B.audit("sohbet", "oturum_acildi", detay={"oturum": oid, "musteri": musteri_adi})
    return oid


def _oturum_var(oid: str) -> bool:
    conn = B.db_conn()
    try:
        row = conn.execute(
            "SELECT id FROM sohbet_oturumlari WHERE id = ?", (oid,)).fetchone()
        return row is not None
    finally:
        conn.close()


def mesajlar(oid: str) -> list[dict]:
    conn = B.db_conn()
    try:
        rows = conn.execute(
            "SELECT id, zaman, gonderen, icerik, taslak, talep_id, gorsel_yolu "
            "FROM sohbet_mesajlari WHERE oturum_id = ? ORDER BY id",
            (oid,)).fetchall()
        out = []
        for r in rows:
            m = dict(r)
            if m.get("taslak"):
                try:
                    m["taslak"] = json.loads(m["taslak"])
                except Exception:
                    m["taslak"] = None
            out.append(m)
        return out
    finally:
        conn.close()


def _mesaj_ekle(oid: str, gonderen: str, icerik: str,
                taslak: dict | None = None, talep_id: str = None,
                gorsel_yolu: str | None = None) -> int:
    conn = B.db_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO sohbet_mesajlari "
            "(oturum_id, zaman, gonderen, icerik, taslak, talep_id, gorsel_yolu) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (oid, _simdi(), gonderen, icerik,
             json.dumps(taslak, ensure_ascii=False) if taslak else None,
             talep_id, gorsel_yolu))
        conn.execute(
            "UPDATE sohbet_oturumlari SET son_aktivite = ? WHERE id = ?",
            (_simdi(), oid))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


# ---------------------------------------------------------------- ajan

def _gorsel_listesi_coz(raw: str | None) -> list[str]:
    """sohbet_mesajlari.gorsel_yolu içeriğini tekil veya çoklu liste olarak çözümler."""
    if not raw:
        return []
    s = str(raw).strip()
    if s.startswith("[") and s.endswith("]"):
        try:
            arr = json.loads(s)
            if isinstance(arr, list):
                return [str(x) for x in arr if x]
        except Exception:
            pass
    if "," in s:
        return [x.strip() for x in s.split(",") if x.strip()]
    return [s]


def _gecmis_promptu(oid: str, sinir: int = 24) -> str:
    satirlar = []
    for m in mesajlar(oid)[-sinir:]:
        kim = "Müşteri" if m["gonderen"] == "musteri" else "Temsilci"
        gorseller = _gorsel_listesi_coz(m.get("gorsel_yolu"))
        ek = ""
        if len(gorseller) == 1:
            ek = f" [Ekli Görsel: {gorseller[0]}]"
        elif len(gorseller) > 1:
            ek = f" [Ekli Görseller ({len(gorseller)} adet): {', '.join(gorseller)}]"
        satirlar.append(f"{kim}: {m['icerik']}{ek}")
        if m.get("taslak"):
            satirlar.append(f"[Taslak gösterildi: {json.dumps(m['taslak'], ensure_ascii=False)}]")
    return "\n".join(satirlar)


def _motor_override() -> dict:
    """Panelden SOHBET hedefine kaydedilmiş motor override'ı + env vars.

    Öncelik: panel seçimi (motor_override tablosu) > STUDIO_SOHBET_* env.
    """
    ov = {k: v for k, v in {
        "backend": os.getenv("STUDIO_SOHBET_BACKEND"),
        "model": os.getenv("STUDIO_SOHBET_MODEL"),
        "effort": os.getenv("STUDIO_SOHBET_EFFORT"),
    }.items() if v}
    ov.update({k: v for k, v in B.motor_override_hedef(SOHBET_HEDEF).items()
               if k != "hedef" and v})
    return ov


def aktif_motor() -> dict:
    """Temsilcinin çözümlenen backend/model/effort değerleri ve canlı geçerlilik durumu (UI rozeti için)."""
    try:
        import studio_engine as E
        ov = _motor_override()
        backend, model, effort, _ = E.resolve_engine(_agent(), ov)
        bilgi = {"backend": backend, "model": model, "effort": effort,
                 "override": bool(ov), "gecerli": True, "onerilen": "", "oneriler": []}
        try:
            import modeller as MOD
            d = MOD.model_dogrula(backend, model, kok=ROOT, zorla=False, effort=effort)
            bilgi["gecerli"] = bool(d.get("gecerli", True))
            bilgi["onerilen"] = d.get("cozumlenen") or ""
            bilgi["oneriler"] = (d.get("oneriler") or [])[:5]
            bilgi["neden"] = d.get("neden") or ""
        except Exception:
            pass
        return bilgi
    except Exception:
        return {"backend": "", "model": "", "effort": "", "override": False, "gecerli": True}


def _ajan_cagri(oid: str) -> dict:
    """LLM temsilcisini çağırır; {yanit, taslak} döner."""
    agent = _agent()
    try:
        import studio_engine as E
        backend, model, effort, tools = E.resolve_engine(agent, _motor_override())
        user = (
            "===== SOHBET GEÇMİŞİ =====\n"
            f"{_gecmis_promptu(oid)}\n\n"
            "===== GÖREV =====\n"
            "Yukarıdaki sohbete göre müşteriye vereceğin yanıtı JSON olarak üret. "
            "Talep yeterince netleştiyse 'taslak'ı doldur; değilse null bırakıp "
            "netleştirici soru sor."
        )
        meta = {"seq": E._trace_seq(), "role": ROL_ID,
                "title": agent.get("title", "Müşteri Temsilcisi"),
                "target": f"sohbet:{oid}", "backend": backend,
                "model": model, "tools": []}
        ham = E.query_claude(agent["system_prompt"], user,
                             backend, model, effort, meta, tools=None)
    except Exception as e:
        raise RuntimeError(f"Temsilci yanıtı alınamadı: {e}")

    temiz = ham.strip()
    if temiz.startswith("```"):
        temiz = temiz.strip("`")
        if temiz.lower().startswith("json"):
            temiz = temiz[4:]

    decoder = json.JSONDecoder()
    pos = 0
    veri = {}
    while pos < len(temiz):
        idx = temiz.find("{", pos)
        if idx == -1:
            break
        try:
            obj, end = decoder.raw_decode(temiz, idx)
            if isinstance(obj, dict) and ("yanit" in obj or "taslak" in obj):
                veri = obj
                break
            pos = end
        except json.JSONDecodeError:
            pos = idx + 1

    if not veri:
        return {"yanit": ham.strip()[:2000], "taslak": None}

    taslak = veri.get("taslak")
    if not isinstance(taslak, dict) or not (taslak.get("baslik") and taslak.get("aciklama")):
        taslak = None
    else:
        if str(taslak.get("tur", "")).upper() not in MT.TURLER:
            taslak["tur"] = "HATA"
        if str(taslak.get("oncelik", "")).upper() not in MT.ONCELIKLER:
            taslak["oncelik"] = "NORMAL"
    return {"yanit": str(veri.get("yanit") or "").strip() or "(boş yanıt)",
            "taslak": taslak}


def mesaj_gonder(oid: str, icerik: str, gorsel_yolu: str | None = None,
                 gorsel_yollari: list[str] | None = None) -> dict:
    """Müşteri mesajını işler, temsilci yanıtını üretir ve saklar (en fazla 5 görsel desteklenir)."""
    if not oid or not _oturum_var(oid):
        oid = oturum_ac()
    icerik = (icerik or "").strip()

    yollar = []
    if gorsel_yollari and isinstance(gorsel_yollari, list):
        yollar.extend([str(y).strip() for y in gorsel_yollari if str(y).strip()])
    elif gorsel_yolu:
        yollar.extend(_gorsel_listesi_coz(gorsel_yolu))
    yollar = yollar[:5]

    gorsel_yolu_kayit = None
    if len(yollar) == 1:
        gorsel_yolu_kayit = yollar[0]
    elif len(yollar) > 1:
        gorsel_yolu_kayit = json.dumps(yollar, ensure_ascii=False)

    if not icerik and not yollar:
        raise ValueError("Boş mesaj.")
    if not icerik and yollar:
        icerik = f"({len(yollar)} görsel eklendi)" if len(yollar) > 1 else "(Ekran görüntüsü eklendi)"

    _mesaj_ekle(oid, "musteri", icerik, gorsel_yolu=gorsel_yolu_kayit)

    if SOHBET_AGENT:
        try:
            sonuc = _ajan_cagri(oid)
        except Exception as e:
            sonuc = {
                "yanit": (f"Temsilciye şu an ulaşılamıyor ({e}). "
                          "Mesajınız kaydedildi; dilerseniz yine de "
                          "'Talep Olarak Kaydet' ile havuza düşürebilirsiniz."),
                "taslak": None,
            }
    else:
        sonuc = {
            "yanit": ("Mesajınız alındı. (Sohbet asistanı kapalı — "
                      "STUDIO_SOHBET_AGENT=0) Aşağıdaki taslağı onaylayarak "
                      "talebinizi havuza gönderebilirsiniz."),
            "taslak": {"tur": "HATA", "oncelik": "NORMAL",
                       "sayfa_url": "/", "baslik": icerik[:80],
                       "aciklama": icerik},
        }

    # Eğer kullanıcı görsel eklediyse ve taslak oluştuysa, açıklamaya referans iliştir
    if yollar and sonuc.get("taslak"):
        t = sonuc["taslak"]
        aciklama = t.get("aciklama", "")
        yeni_ekler = []
        for i, y in enumerate(yollar, 1):
            if y not in aciklama:
                etiket = f"Ekran Görüntüsü {i}" if len(yollar) > 1 else "Ekran Görüntüsü"
                yeni_ekler.append(f"![{etiket}](/api/gorsel?yol={y})")
        if yeni_ekler:
            t["aciklama"] = f"{aciklama}\n\n" + "\n\n".join(yeni_ekler)

    yanit_metni = sonuc["yanit"]
    if sonuc.get("taslak"):
        t = sonuc["taslak"]
        yanit_metni += (
            "\n\n📋 Taslak talep hazır:"
            f"\n• Tür: {t.get('tur')} · Öncelik: {t.get('oncelik')} · Sayfa: {t.get('sayfa_url')}"
            f"\n• Başlık: {t.get('baslik')}"
            "\nOnaylıyor musunuz? (Onayla / düzeltme isteği yazın)"
        )
    mid = _mesaj_ekle(oid, "asistan", yanit_metni, taslak=sonuc.get("taslak"))
    B.audit("sohbet", "mesaj", detay={"oturum": oid, "taslak": bool(sonuc.get("taslak")), "gorsel_sayisi": len(yollar)})
    return {"oturum_id": oid, "mesaj_id": mid, **sonuc}


# ---------------------------------------------------------------- taslak onay

def _mesaj_getir(mesaj_id: int) -> dict | None:
    conn = B.db_conn()
    try:
        row = conn.execute(
            "SELECT * FROM sohbet_mesajlari WHERE id = ?", (mesaj_id,)).fetchone()
        if not row:
            return None
        m = dict(row)
        if m.get("taslak"):
            try:
                m["taslak"] = json.loads(m["taslak"])
            except Exception:
                m["taslak"] = None
        return m
    finally:
        conn.close()


def taslak_onayla(oid: str, mesaj_id: int) -> dict:
    """Taslak talebi müşteri onayıyla talep havuzuna aktarır.

    Idempotent: taslak önce atomik olarak NULL'lanır — çift tık / yarış
    koşulunda ikinci istek rowcount=0 ile elenir ve mevcut talebi döner.
    """
    m = _mesaj_getir(mesaj_id)
    if not m or m.get("oturum_id") != oid:
        raise ValueError("Onaylanacak taslak bulunamadı.")
    if m.get("talep_id"):
        return {"ok": True, "talep_id": m["talep_id"], "talep": None}
    if not m.get("taslak"):
        raise ValueError("Onaylanacak taslak bulunamadı.")

    t = m["taslak"]

    # Atomik kilit: taslak'ı NULL'layan ilk istek kazanır.
    conn = B.db_conn()
    try:
        cur = conn.execute(
            "UPDATE sohbet_mesajlari SET taslak = NULL "
            "WHERE id = ? AND taslak IS NOT NULL", (mesaj_id,))
        conn.commit()
        if cur.rowcount == 0:
            row = conn.execute(
                "SELECT talep_id FROM sohbet_mesajlari WHERE id = ?",
                (mesaj_id,)).fetchone()
            tid = row["talep_id"] if row else None
            return {"ok": True, "talep_id": tid,
                    "mesaj": "Taslak zaten işleniyor." if not tid else None,
                    "talep": None}
    finally:
        conn.close()

    # Aynı başlıklı açık talep varsa yenisini açma — mevcuda bağla.
    mevcut = MT.acik_talep_bul(t.get("baslik", ""))
    if mevcut:
        yeni = mevcut
        _mesaj_ekle(oid, "sistem",
                    f"ℹ️ Bu konuda zaten açık bir talep var: {mevcut['id']} "
                    f"— \"{mevcut['baslik']}\". Yeni talep açılmadı; "
                    "isterseniz mesaj yazarak detay ekleyebilirsiniz.",
                    talep_id=mevcut["id"])
    else:
        yeni = MT.yeni_talep(
            t.get("tur", "HATA"), t.get("baslik", "Sohbet talebi"),
            t.get("aciklama", ""), oncelik=t.get("oncelik", "NORMAL"),
            sayfa_url=t.get("sayfa_url", "/"))
        _mesaj_ekle(oid, "sistem",
                    f"✅ Talebiniz havuza alındı: {yeni['id']} — \"{yeni['baslik']}\". "
                    "Stüdyo ekibi triage ve planlamayı otomatik yürütecek; "
                    "durumunu Taleplerim listesinden izleyebilirsiniz.",
                    talep_id=yeni["id"])

    conn = B.db_conn()
    try:
        conn.execute(
            "UPDATE sohbet_mesajlari SET talep_id = ? WHERE id = ?",
            (yeni["id"], mesaj_id))
        conn.commit()
    finally:
        conn.close()

    B.audit("sohbet", "taslak_onaylandi", talep_id=yeni["id"],
            detay={"oturum": oid, "mukerrer": bool(mevcut)})
    return {"ok": True, "talep_id": yeni["id"], "talep": yeni}


def taslak_reddet(oid: str, mesaj_id: int) -> dict:
    """Taslak talebi iptal eder."""
    m = _mesaj_getir(mesaj_id)
    if not m or m.get("oturum_id") != oid or not m.get("taslak"):
        raise ValueError("İptal edilecek taslak bulunamadı.")

    conn = B.db_conn()
    try:
        conn.execute(
            "UPDATE sohbet_mesajlari SET taslak = NULL WHERE id = ?",
            (mesaj_id,))
        conn.commit()
    finally:
        conn.close()

    _mesaj_ekle(oid, "sistem",
                "Taslak iptal edildi. Talebinizi yeniden anlatabilir veya "
                "düzeltme yapabilirsiniz.")
    B.audit("sohbet", "taslak_reddedildi", detay={"oturum": oid})
    return {"ok": True}


def musteri_talepleri() -> list[dict]:
    """Sohbet odasından açılmış talepler (oturum üzerinden ilişkili)."""
    conn = B.db_conn()
    try:
        rows = conn.execute(
            "SELECT DISTINCT m.talep_id FROM sohbet_mesajlari m "
            "WHERE m.talep_id IS NOT NULL").fetchall()
        ids = [r["talep_id"] for r in rows]
    finally:
        conn.close()
    return [t for t in (MT.getir(i) for i in ids) if t]
