#!/usr/bin/env python3
"""
Kontrol ekranı — çalışan boru hattını izler ve yönetir.

    python studio_ctl.py

Tuşlar:  p duraklat/sürdür · s durdur · k mevcut görevi atla
         K çağrıyı kesip atla · r başarısız görevi tekrar sıraya al
         o çıktıyı aç · q çık

Not: çalışmakta olan bir model çağrısı normalde yarıda kesilmez (parası zaten
harcanmış olur). Komutlar iki çağrı ARASINDA uygulanır — koşucu her çağrı
öncesi workspace/.control/ altını okur. 'K' ve CLI'daki --force bayrağı
çağrıyı anında öldürür. Görev geçişi ve öncelik için:
  ./basla.sh --gec <görev> [--force] · --oncelik <görev> <n> · --sira <görev> <poz>
"""

import json
import os
import select
import shutil
import subprocess
import sys
import termios
import time
import tty
from pathlib import Path

import studio_board as B

ROOT = Path(__file__).resolve().parent
TRACE = ROOT / "workspace" / ".trace"

DIM, BOLD, RED, GREEN, YELLOW, CYAN, RESET = (
    "\033[2m", "\033[1m", "\033[31m", "\033[32m", "\033[33m", "\033[36m", "\033[0m"
)
MARK = {
    B.DONE: f"{GREEN}✓{RESET}", B.RUNNING: f"{YELLOW}▸{RESET}",
    B.READY: f"{CYAN}○{RESET}", B.BLOCKED: f"{RED}■{RESET}",
    B.FAILED: f"{RED}✗{RESET}", B.SKIPPED: f"{DIM}–{RESET}", B.TODO: f"{DIM}·{RESET}",
}


def human(sec: float) -> str:
    m, s = divmod(int(sec), 60)
    return f"{m}d{s:02d}s" if m else f"{s}s"


def read_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def runner_alive() -> bool:
    """Bu dizine ait koşucu yaşıyor mu?

    pgrep kullanılamaz: aynı makinede başka bir stüdyonun koşusunu bizimki
    sanardı. Kilit dosyası workspace altında, yani dizine özgü.
    """
    lock = ROOT / "workspace" / ".lock"
    try:
        os.kill(int(lock.read_text(encoding="utf-8").strip()), 0)
        return True
    except (OSError, ValueError):
        return False


def update_banner() -> list[str]:
    """DS framework'te yeni sürüm varsa uyarı satırı döndürür."""
    try:
        g = B.framework_update_info()
    except Exception:
        g = None
    if not g or not g.get("update"):
        return []
    return [f"{YELLOW}⚠ Studio v{g['remote']} güncellemesi mevcut{RESET} "
            f"{DIM}(kurulu v{g['local']}) — python3 scripts/studio_updater.py --kontrol{RESET}"]


def motor_banner() -> list[str]:
    """Kota beklemesi veya geçersiz/silinmiş model öneri satırını döndürür."""
    try:
        o = B.motor_oneri_oku()
    except Exception:
        o = None
    if not o:
        return []
    hedef = o.get("hedef") or "<görev>"
    if o.get("tur") == "gecersiz_model":
        on_ids = [m["id"] if isinstance(m, dict) else str(m)
                  for m in (o.get("oneriler") or [])[:4]]
        ilk = on_ids[0] if on_ids else "<model>"
        satirlar = [
            f"{YELLOW}⚠ {o.get('backend', 'AI')} modeli artık mevcut değil: {o.get('model', '?')}{RESET} "
            f"{DIM}({hedef}){RESET}",
        ]
        if on_ids:
            satirlar.append(f"  {CYAN}Önerilen: {', '.join(on_ids)} → ./basla.sh --model {ilk} {o.get('backend', 'agy')}{RESET}")
        else:
            satirlar.append(f"  {CYAN}Modelleri görmek için: ./basla.sh --modeller {o.get('backend', 'agy')}{RESET}")
        return satirlar
    alt = ", ".join(o.get("alternatifler") or [])
    onerilen = (o.get("alternatifler") or ["claude"])[0]
    return [f"{YELLOW}⚠ {o['backend']} kotası bekleniyor{RESET} "
            f"{DIM}({hedef}) — alternatif: {alt or '—'}{RESET}",
            f"  {CYAN}Devam etmek için: ./basla.sh --motor {hedef} {onerilen}{RESET}"]


def cur_block(cur: dict, cols: int) -> list[str]:
    """'Şu anki çağrı' bloğu.

    Çağrı kesildiyse (ended_at/error yazıldı ya da koşucu öldü) bayat
    started_at'ten sayan donuk bir sayaç yerine sabitlenmiş süre ve
    kesilme sebebi gösterilir.
    """
    if not cur.get("role"):
        return []
    live = TRACE / "current.out"
    label = f"{cur.get('task')} · " if cur.get("task") else ""
    who = f"{label}{cur['role']} → {cur.get('target', '?')}"

    if cur.get("ended_at") or cur.get("error") or not runner_alive():
        ended = cur.get("ended_at")
        if not ended:
            # Koşucu trace'i kapatamadan öldü (SIGKILL / güç kesintisi):
            # dosyanın son yazılma zamanı 'son canlı iz' olarak kullanılır.
            try:
                ended = max((TRACE / "current.json").stat().st_mtime,
                            live.stat().st_mtime if live.exists() else 0)
            except OSError:
                ended = time.time()
        el = max(0, ended - (cur.get("started_at") or ended))
        L = [f"{RED}✗ KESİLDİ{RESET} {who}",
             f"  {DIM}{cur.get('backend', '?')}/{cur.get('model', '?')} · süre "
             f"{human(el)} · son iz {time.strftime('%H:%M:%S', time.localtime(ended))}{RESET}"]
        if cur.get("error"):
            L.append(f"  {RED}{str(cur['error'])[:cols - 4]}{RESET}")
        else:
            L.append(f"  {DIM}koşucu sonlandı — yeniden başlatılınca "
                     f"kaldığı yerden devam eder{RESET}")
        if live.exists():
            txt = live.read_text(encoding="utf-8", errors="replace").strip()
            for line in txt.splitlines()[-4:]:
                L.append(f"  {DIM}{line[:cols - 4]}{RESET}")
        return L

    el = time.time() - cur.get("started_at", time.time())
    L = [f"{YELLOW}▸ ŞU AN{RESET} {who}",
         f"  {DIM}{cur.get('backend', '?')}/{cur.get('model', '?')} · giden "
         f"{cur.get('prompt_chars', 0):,} krk · geçen {human(el)}{RESET}"]
    if live.exists():
        txt = live.read_text(encoding="utf-8", errors="replace")
        L.append(f"  {DIM}gelen {len(txt):,} krk{RESET}")
        for line in txt[-700:].splitlines()[-6:]:
            L.append(f"  {DIM}{line[:cols - 4]}{RESET}")
    return L


def render_design(cur: dict, cols: int) -> str:
    """Pano henüz yokken tasarım aşamasının ilerlemesini gösterir."""
    org_f = ROOT / "workspace" / "docs" / "org_chart.json"
    if not org_f.exists():
        org_f = ROOT / "org_chart.json"
    org = read_json(org_f, {"hierarchy": []})
    state = {"completed_steps": [], "completed_outputs": []}
    # Önce studio.db'den oku
    try:
        conn = B.db_conn()
        try:
            cur_db = conn.cursor()
            cur_db.execute("SELECT anahtar, deger FROM studio_state WHERE anahtar IN ('completed_steps', 'completed_outputs')")
            rows = dict(cur_db.fetchall())
            if "completed_steps" in rows:
                state["completed_steps"] = json.loads(rows["completed_steps"])
            if "completed_outputs" in rows:
                state["completed_outputs"] = json.loads(rows["completed_outputs"])
        finally:
            conn.close()
    except Exception:
        state = read_json(ROOT / "workspace" / ".state.json",
                          {"completed_steps": [], "completed_outputs": []})
    done = set(state.get("completed_steps", []))
    design = [a for a in org["hierarchy"] if a.get("stage", "design") == "design"]
    active = cur.get("role")

    durum = f"{GREEN}ÇALIŞIYOR{RESET}" if runner_alive() else f"{DIM}BOŞTA{RESET}"
    L = [f"{BOLD}Aşama 1/2 — Tasarım{RESET}   {durum}   "
         f"{len(done & {a['id'] for a in design})}/{len(design)} rol   "
         f"{DIM}{time.strftime('%H:%M:%S')}{RESET}"]
    L += update_banner()
    L += motor_banner()
    L.append("─" * min(cols, 96))

    for a in design:
        eng = f"{a.get('backend', 'cli')}/{a.get('model', '-')}"
        if a["id"] in done:
            L.append(f" {GREEN}✓{RESET} {a['id']:<24}{DIM}{eng}{RESET}")
        elif a["id"] == active:
            L.append(f" {YELLOW}▸{RESET} {BOLD}{a['id']:<24}{RESET}{CYAN}{eng}{RESET}")
        else:
            L.append(f" {DIM}·  {a['id']:<24}{eng}{RESET}")

    L += ["", f"{DIM}Sprint panosu bu aşamanın sonunda 'sprint_planner' tarafından "
              f"üretilecek.{RESET}"]

    if cur.get("role"):
        L += [""] + cur_block(cur, cols)

    L += ["─" * min(cols, 96),
          f"{BOLD}p{RESET} duraklat/sürdür  {BOLD}s{RESET} durdur  {BOLD}q{RESET} çık"]
    return "\n".join(L)


def render(msg: str = "") -> str:
    cols = shutil.get_terminal_size((100, 40)).columns
    ctrl = B.control_state()
    cur = read_json(TRACE / "current.json", {})
    try:
        board = B.load()
    except ValueError as e:
        return (f"{RED}Pano bozuk:{RESET} {e}\n\n"
                f"{DIM}Tasarım görünümüne dönülüyor...{RESET}\n\n"
                + render_design(cur, cols))
    except FileNotFoundError:
        # Pano tasarım aşamasının SONUNDA üretilir; o ana kadar rol ilerlemesini göster.
        return render_design(cur, cols)

    p = B.progress(board)
    L = []

    if ctrl["stopping"]:
        durum = f"{RED}DURDURULUYOR{RESET}"
    elif ctrl["paused"]:
        durum = f"{YELLOW}DURAKLATILDI{RESET}"
    elif runner_alive():
        durum = f"{GREEN}ÇALIŞIYOR{RESET}"
    else:
        durum = f"{DIM}BOŞTA{RESET}"

    slip = B.slip_days(board)
    slip_s = f"  kayma {RED}+{slip}g{RESET}" if slip > 0 else ""
    L.append(f"{BOLD}Sprint Panosu{RESET}   {durum}   "
             f"{p['sprints_done']}/{p['sprints_total']} sprint · "
             f"{p['done']}/{p['total']} görev{slip_s}   {DIM}{time.strftime('%H:%M:%S')}{RESET}")
    L += update_banner()
    L += motor_banner()
    L.append("─" * min(cols, 96))

    for s in sorted(board["sprints"], key=lambda x: x["order"]):
        head = (f" {BOLD}{s['id']}{RESET} {s['name'][:34]:<36}"
                f"{DIM}{s.get('planned_start','?')} → {s.get('planned_end','?')}"
                f"  [{s['status']}]{RESET}")
        L.append(head)
        for t in s["tasks"]:
            m = MARK.get(t["status"], "?")
            dur = f"{DIM}{human(t['duration_s'])}{RESET}" if t.get("duration_s") else ""
            # Not her durumda görünsün: READY'ye dönmüş ama önceki denemesi
            # başarısız olmuş görevin sebebi gizli kalmasın.
            note = f"  {RED}{t['note'][:52]}{RESET}" if t.get("note") else ""
            onc = f"{YELLOW}▲{t['priority']}{RESET} " if t.get("priority") else ""
            L.append(f"   {m} {t['id']:<8} {DIM}{t['phase'][:7]:<8}{RESET}"
                     f"{onc}{t['title'][:38]:<40}{dur}{note}")
        L.append("")

    if cur.get("role"):
        L += cur_block(cur, cols)

    # UAT/canlı test görevi koşuyor veya sırada ama canlı ortam kapalıysa uyar.
    live_needed = []
    _, run = B.find_running(board)
    if run and B.needs_live(run):
        live_needed.append(run["id"])
    try:
        _, nxt = B.next_ready(board)
        if nxt and B.needs_live(nxt) and (not run or nxt["id"] != run["id"]):
            live_needed.append(nxt["id"])
    except Exception:
        pass
    if live_needed:
        st = B.live_status()
        kapali = [str(p) for p, ok in st.items() if not ok]
        if kapali:
            L.append("─" * min(cols, 96))
            L.append(f"{RED}⚠ CANLI ORTAM KAPALI{RESET} — port "
                     f"{', '.join(kapali)} yanıt vermiyor.")
            L.append(f"  {YELLOW}{', '.join(live_needed)} canlı sistem "
                     f"gerektiriyor; UAT doğrulaması başarısız olabilir.{RESET}")
            L.append(f"  {DIM}Başlatmak için ayrı bir terminalde: ./basla.sh --canli{RESET}")

    L.append("─" * min(cols, 96))
    if not runner_alive() and not ctrl["paused"]:
        try:
            _, nxt = B.next_ready(board)
        except Exception:
            nxt = None
        if nxt:
            L.append(f"{YELLOW}! Koşucu çalışmıyor — '{nxt['id']}' hazır ama kimse "
                     f"yürütmüyor.{RESET}")
            L.append(f"  {DIM}Başlatmak için ayrı bir terminalde: ./basla.sh{RESET}")
            L.append("─" * min(cols, 96))
    L.append(f"{BOLD}p{RESET} duraklat/sürdür  {BOLD}s{RESET} durdur  "
             f"{BOLD}x{RESET} acil durdur  {BOLD}k{RESET} atla  {BOLD}K{RESET} kesip atla  "
             f"{BOLD}r{RESET} tekrar dene  {BOLD}o{RESET} çıktı klasörü  {BOLD}q{RESET} çık")
    if msg:
        L.append(f"{CYAN}{msg}{RESET}")
    return "\n".join(L)


def getkey(timeout: float) -> str:
    if select.select([sys.stdin], [], [], timeout)[0]:
        return sys.stdin.read(1)
    return ""


def handle(key: str) -> str:
    if key == "p":
        if B.is_set("pause"):
            B.clear("pause")
            return "Sürdürüldü — koşucu bir sonraki görevi alacak."
        B.request("pause", kaynak="ctl")
        return "Duraklatıldı — çalışan çağrı bitince yeni görev alınmayacak."
    if key == "s":
        B.request("stop", kaynak="ctl")
        return "Durdurma istendi — mevcut çağrı bitince koşucu çıkacak."
    if key == "x":
        ok, msg = B.hard_stop()
        return msg
    if key in ("k", "K"):
        # Önce panodaki RUNNING görev hedeflenir: current.json iki çağrı
        # arasında boşalır, oraya güvenmek yanlış görevi atlatırdı.
        tid = None
        try:
            board = B.load()
            _, run = B.find_running(board)
            if run:
                tid = run["id"]
            else:
                _, t = B.next_ready(board)
                tid = t["id"] if t else None
        except Exception:
            pass
        if not tid:
            cur = read_json(TRACE / "current.json", {})
            tid = cur.get("task")
        if not tid:
            return "Atlanacak görev bulunamadı."
        B.request("skip", tid, kaynak="ctl")
        if key == "K":
            B.request("force", kaynak="ctl")
            return f"{tid} atlanacak — çalışan çağrı hemen kesiliyor."
        return f"{tid} atlanacak — mevcut çağrı bitince kalan çıktılar iptal."
    if key == "r":
        board = B.load()
        stuck = [t for _, t in B.all_tasks(board)
                 if t["status"] in (B.FAILED, B.BLOCKED, B.SKIPPED)]
        if not stuck:
            return "Başarısız/bloke/atlanmış görev yok."
        for t in stuck:
            t["status"] = B.TODO
            t["note"] = ""
        B.refresh(board)
        B.save(board)
        return f"{len(stuck)} görev tekrar sıraya alındı."
    if key == "o":
        subprocess.run(["open", str(ROOT / "workspace")], check=False)
        return "workspace/ açıldı."
    return ""


def servis_kapat(panel=True, ortam=True, kosucu=False) -> str:
    """scripts/servis_kapat.py üzerinden servisleri kapatır; kısa bir özet döndürür."""
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        import servis_kapat as SK
        log = SK.kapat(panel=panel, ortam=ortam, kosucu=kosucu)
        return "; ".join(log) if log else "kapatılacak servis yoktu"
    except Exception as e:  # kapanış hiçbir zaman çıkışı engellemesin
        return f"servisler kapatılamadı: {e}"


def cikis_sec(fd, old_attrs) -> bool:
    """'q' çıkış menüsü. True → çık, False → vazgeç.
    STUDIO_CIKIS=ekran|servisler|hepsi|sor (varsayılan sor): menüyü atlayıp doğrudan o seçimi uygular."""
    mod = os.environ.get("STUDIO_CIKIS", "sor").lower()
    if mod == "sor":
        os.system("clear")
        print(f"{BOLD}Çıkış{RESET}\n")
        print(f"  {BOLD}e{RESET}  yalnız bu ekranı kapat   (koşu, panel ve ortam açık kalır)")
        print(f"  {BOLD}p{RESET}  panel + ortam servislerini de kapat   (koşu arka planda sürer)")
        print(f"  {BOLD}h{RESET}  koşuyu da durdur ve her şeyi kapat")
        print(f"  {BOLD}Enter/Esc{RESET}  vazgeç\n")
        k = ""
        while not k:
            k = getkey(30.0) or "esc"
        mod = {"e": "ekran", "p": "servisler", "h": "hepsi"}.get(k.lower(), "vazgec")
    if mod == "vazgec":
        return False
    if mod in ("servisler", "hepsi"):
        termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
        print("\n" + servis_kapat(panel=True, ortam=True, kosucu=(mod == "hepsi")))
    return True


def main():
    if not sys.stdin.isatty():
        print(render())
        return
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    msg, msg_at = "", 0.0
    try:
        tty.setcbreak(fd)
        while True:
            if msg and time.time() - msg_at > 6:
                msg = ""
            os.system("clear")
            print(render(msg))
            k = getkey(2.0)
            if k == "q":
                if cikis_sec(fd, old):
                    break
                continue
            if k:
                out = handle(k)
                if out:
                    msg, msg_at = out, time.time()
    except KeyboardInterrupt:
        pass
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        print()


if __name__ == "__main__":
    main()
