#!/usr/bin/env bash
# ChyzTV Sanal Stüdyo — tek giriş noktası.
#
#   ./basla.sh              her şeyi sırayla çalıştırır ve kontrol ekranını açar (Mod 1)
#   ./basla.sh --mod 2      var olan projeyi tahribatsız devralma & iyileştirme (Mod 2)
#   ./basla.sh --mevcut     --mod 2 ile aynı
#   ./basla.sh --analiz     yalnız mevcut proje salt-okunur sağlık denetimi üretir
#   ./basla.sh --kontrol    hiçbir şey çalıştırmaz, sadece ön koşulları denetler
#   ./basla.sh --durdur     çalışan koşuyu nazikçe durdurur
#   ./basla.sh --oldur      koşucuyu ve aktif çağrıyı ANINDA öldürür (hard stop)
#   ./basla.sh --izle       sadece kontrol ekranını açar
#   ./basla.sh --durum      tek satırlık durum özeti (ekran açmadan)
#   ./basla.sh --web        web arayüzünü başlatır (panel + müşteri odası, :8090)
#   ./basla.sh --web-restart web arayüzünü yeniden başlatır (donan paneli kurtarır)
#   ./basla.sh --web-kill   web arayüzünü durdurur
#   ./basla.sh --restart    web panelini ve gerekiyorsa koşucuyu yeniden başlatır
#   ./basla.sh --kapat      koşuyu durdurur + panel ve yerel ortam servislerini kapatır
#   ./basla.sh --servisler-kapat   yalnız panel ve yerel ortam servislerini kapatır (koşu sürer)
#
#   ./basla.sh --musteri    müşteri denetim masasını (istek/şikayet) açar
#   ./basla.sh --onayla     günlük kota dolduğunda bir tur daha izin ver
#   ./basla.sh --surdur     duraklatmayı/devre kesiciyi kaldırır (--duraklat: panoyu duraklatır)
#   ./basla.sh --onayla 5   bugün için 5 görevlik ek kota tanı
#
#   Var olan bir kod tabanını stüdyoya tanıtma (migrasyon/analiz projeleri):
#   ./basla.sh --tara /path/to/kaynak-proje   deterministik kaynak taraması üretir
#                                           (workspace/docs/kaynak_proje_*.md)
#   STUDIO_WORD_SCALE=3 ./basla.sh            rol kelime bütçelerini 3 katına çıkarır
#
#   Git akışı: otomatik commit'ler çalışma dalına (studio/calisma) gider;
#   ./basla.sh --merge     onay — çalışma dalını main'e birleştirir
#
#   Pano yönetimi (studio.db üzerinde çalışır, koşucu bayrakla haberdar edilir):
#   ./basla.sh --oncelik S1-T2 10      görev önceliği (büyük = önce koşar)
#   ./basla.sh --sira S1-T2 0          görevi sprint içinde sıraya taşı
#   ./basla.sh --sprint-sira S3 0      sprint'i yeniden sırala
#   ./basla.sh --gec S2-T1             mevcut çağrı bitince bu göreve geç
#   ./basla.sh --gec S2-T1 --force     çağrıyı anında kesip bu göreve geç
#   ./basla.sh --atla [S1-T2]          görevi atla (id yoksa koşan/sıradaki)
#   ./basla.sh --atla S1-T2 --force    çağrıyı anında kesip atla
#
#   Motor değiştirme (kota dolunca başka AI'a geçmek veya model seçmek için):
#   ./basla.sh --modeller [backend]             güncel modelleri canlı listele ve doğrula
#   ./basla.sh --model <model> [backend]        varsayılan modeli kaydet ('auto' = dinamik)
#   ./basla.sh --motor                          override listesi + kota önerisi
#   ./basla.sh --motor S23-T1 claude [model]    görevin motorunu değiştir
#   ./basla.sh --motor S23 devin                sprint'in tüm görevlerine uygulanır
#   ./basla.sh --motor --temizle S23-T1         override'ı kaldır (role dön)
#
#   Günlük varsayılan: 3 görev / 2 USD. Değiştirmek için:
#   STUDIO_GUNLUK_GOREV, STUDIO_GUNLUK_BUTCE
#   ./basla.sh --sifirla    ilerlemeyi sıfırlar (üretilmiş dosyalar arşive gider)
set -uo pipefail
cd "$(dirname "$0")" || exit 1

PY=".venv/bin/python"
[ -x "$PY" ] || PY="python3"

# Backend/model: ortam değişkeni yoksa proje yapılandırmasından (workspace/studio.config.json → deney) alınır.
# Panelden/elle başlatılsa da kolun backend'i (devin/claude/agy) değişmez.
if [ -z "${STUDIO_BACKEND:-}" ] && [ -f workspace/studio.config.json ]; then
  eval "$($PY - <<'PYEOF' 2>/dev/null
import json
d = json.load(open("workspace/studio.config.json", encoding="utf-8")).get("deney") or {}
b, m = d.get("backend", ""), d.get("model", "")
env = {"claude": "STUDIO_CLAUDE_MODEL", "agy": "STUDIO_AGY_MODEL", "devin": "STUDIO_DEVIN_MODEL"}.get(b)
if b in ("claude", "agy", "devin"):
    print(f'export STUDIO_BACKEND="{b}"')
    if m and env:
        print(f'export {env}="${{{env}:-{m}}}"')
PYEOF
)"
fi
LOG="workspace/logs/pipeline.log"
red()  { printf "\033[31m%s\033[0m\n" "$*"; }
grn()  { printf "\033[32m%s\033[0m\n" "$*"; }
ylw()  { printf "\033[33m%s\033[0m\n" "$*"; }
dim()  { printf "\033[2m%s\033[0m\n" "$*"; }

# Bu dizine ait koşucu çalışıyor mu? pgrep dizinden bağımsız eşleştiği için
# başka bir stüdyonun koşusunu bizimki sanıyordu; kilit dosyası dizine özgü.
calisiyor_mu() {
    local kilit="workspace/.lock"
    [ -f "$kilit" ] || return 1
    local pid; pid=$(cat "$kilit" 2>/dev/null)
    [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}
kosucu_pid() { cat workspace/.lock 2>/dev/null; }

web_panel_saglikli_mi() {
  local host="${1:-${STUDIO_WEB_HOST:-127.0.0.1}}"
  local port="${2:-${STUDIO_WEB_PORT:-8090}}"
  lsof -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1 || return 1
  $PY -c "
import urllib.request, sys
try:
    with urllib.request.urlopen(f'http://{sys.argv[1]}:{sys.argv[2]}/api/ozet', timeout=2) as r:
        sys.exit(0 if r.status == 200 else 1)
except Exception:
    sys.exit(1)
" "$host" "$port" >/dev/null 2>&1
}

web_panel_durdur() {
  local port="${STUDIO_WEB_PORT:-8090}"
  local pids
  pids=$(lsof -tiTCP:"$port" 2>/dev/null || true)
  if [ -n "$pids" ]; then
    echo "$pids" | xargs kill -9 2>/dev/null || true
  fi
  if [ -f "workspace/.web.pid" ]; then
    local fpid
    fpid=$(cat "workspace/.web.pid" 2>/dev/null || true)
    [ -n "$fpid" ] && kill -9 "$fpid" 2>/dev/null || true
    rm -f "workspace/.web.pid"
  fi
}

web_panel_baslat() {
  [ ! -f studio_web.py ] && return 0
  local port="${STUDIO_WEB_PORT:-8090}"
  local host="${STUDIO_WEB_HOST:-127.0.0.1}"

  if web_panel_saglikli_mi "$host" "$port"; then
    dim "Web paneli aktif: http://$host:$port/panel"
    return 0
  fi

  if lsof -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
    ylw "! Web paneli portunda ($port) asılı/yanıtsız süreç var, temizleniyor..."
    web_panel_durdur
    sleep 1
  fi

  mkdir -p workspace/logs
  nohup $PY studio_web.py > workspace/logs/web.log 2>&1 &
  local new_pid=$!
  echo $new_pid > workspace/.web.pid

  local hazir=0
  for i in 1 2 3 4 5; do
    sleep 1
    if web_panel_saglikli_mi "$host" "$port"; then
      hazir=1
      break
    fi
  done

  if [ "$hazir" = "1" ]; then
    grn "✓ Web paneli: http://$host:$port/panel"
  else
    if kill -0 $new_pid 2>/dev/null; then
      ylw "Web paneli başlatıldı (ısınma sürüyor): http://$host:$port/panel"
    else
      red "✗ Web paneli başlatılamadı — log: workspace/logs/web.log"
    fi
  fi
}

# ---------------------------------------------------------------- alt komutlar
case "${1:-}" in
  --usage|--kullanim)
      # Üç sağlayıcının (Gemini/agy, Claude, Devin) kalan kullanımı + bu projenin sayaçları (scripts/kullanim.py)
      $PY scripts/kullanim.py
      exit 0 ;;
  --kurtar|--deploy|--recovery)
      $PY scripts/recovery_sentinel.py
      exit 0 ;;
  --canli|--dev|--yerel)
      eval "$($PY scripts/yerel_ortam_yonet.py --env 2>/dev/null)"      # port sözleşmesi (WEB_PORT/NUXT_PORT/PORT/MOCK_PORT/BACKEND_PORT) config'ten
      if [ -f "./workspace/yerel_ortam.sh" ]; then
        exec ./workspace/yerel_ortam.sh
      elif [ -f "./yerel_ortam.sh" ]; then
        exec ./yerel_ortam.sh
      else
        red "✗ workspace/yerel_ortam.sh yok."
        dim "  Bu betiği panodaki S1-T1 görevi (devops_engineer) üretir; koşucuyu başlat: ./basla.sh"
        dim "  (backend'i seç: STUDIO_BACKEND=claude STUDIO_CLAUDE_MODEL=sonnet ./basla.sh)"
        exit 1
      fi ;;
  --test-izle)
      if [ -f "workspace/scripts/tarayici_test_izle.mjs" ]; then
        node workspace/scripts/tarayici_test_izle.mjs
      else
        node scripts/tarayici_test_izle.mjs
      fi
      exit 0 ;;
  --analiz)
      $PY scripts/mevcut_proje_analizi.py "${@:2}"
      exit $? ;;
  --faz-planla|--incele|--review)
      $PY studio_engine.py --review
      exit 0 ;;
  --tara|--scan|--kaynak-tara)
      if [ -z "${2:-}" ]; then
        red "Kullanım: ./basla.sh --tara <kaynak-proje-dizini>"
        exit 1
      fi
      $PY scripts/kaynak_tarama.py --kaynak "$2" --docs workspace/docs
      exit $? ;;
  --musteri|--talep|--talepler)
      exec ./musteri.sh "${@:2}" ;;
  --izle)   exec $PY studio_ctl.py ;;
  --web|--panel|--arayuz)
      exec $PY studio_web.py "${@:2}" ;;
  --web-restart|--panel-restart)
      echo "Web paneli yeniden başlatılıyor..."
      web_panel_durdur
      sleep 1
      web_panel_baslat
      exit $? ;;
  --web-kill|--panel-kill|--web-durdur)
      echo "Web paneli durduruluyor..."
      web_panel_durdur
      grn "✓ Web paneli durduruldu."
      exit 0 ;;
  --restart)
      echo "Yeniden başlatılıyor..."
      web_panel_durdur
      sleep 1
      web_panel_baslat
      if calisiyor_mu; then
        echo "Koşucu durdurulup yeniden başlatılıyor..."
        $PY -c "import studio_board as B; B.hard_stop()" 2>/dev/null || true
        sleep 1
      fi
      exec "$0" "${@:2}" ;;
  --surdur|--devam|--duraklat)
      # Devre kesici/duraklatma bayrağını yönetir: --surdur/--devam kaldırır, --duraklat koyar. Koşucu açıksa kendisi devam eder.
      EYLEM="${1}"
      $PY - "$EYLEM" <<'PYEOF'
import sys, studio_board as B
e = sys.argv[1]
if e == "--duraklat":
    B.request("pause", "elle", kaynak="cli")
    print("⏸ Pano duraklatıldı (kaldırmak için: ./basla.sh --surdur).")
else:
    onceki = B.value_of("pause") if hasattr(B, "value_of") else None
    B.clear("pause")
    print("▶ Duraklatma kaldırıldı" + (f" (neden: {onceki})" if onceki else "") + ". Koşucu kapalıysa başlatın: ./basla.sh")
PYEOF
      exit 0 ;;
  --onayla)
      $PY - "$@" <<'PYEOF'
import sys, studio_board as B
gorev = int(sys.argv[2]) if len(sys.argv) > 2 else None
d = B.ledger_approve(gorev=gorev)
B.clear("onay_bekliyor")
mg, mb = B.ledger_limits()
print(f"✓ Onay verildi. Bugünkü kota: {d['gorev']}/{mg} görev, "
      f"${d['maliyet']:.2f}/${mb:.2f}")
print("  Başlatmak için: ./basla.sh")
PYEOF
      exit 0 ;;
  --merge|--onayla-merge)
      DAL="${STUDIO_GIT_BRANCH:-studio/calisma}"
      if [ ! -d .git ]; then
        red "Bu klasör bir git reposu değil."; exit 1
      fi
      ANA_DAL="main"
      if git show-ref --verify --quiet refs/heads/master || git show-ref --verify --quiet refs/remotes/origin/master; then
        if ! git show-ref --verify --quiet refs/heads/main && ! git show-ref --verify --quiet refs/remotes/origin/main; then
          ANA_DAL="master"
        fi
      fi
      echo "Onay: çalışma dalı '$DAL' → $ANA_DAL"
      git checkout "$ANA_DAL" \
        && git pull --ff-only origin "$ANA_DAL" \
        && git merge --no-ff -X theirs "$DAL" \
             -m "merge: $DAL (onaylandı)" \
        && git push origin "$ANA_DAL" \
        && git checkout -q "$DAL" \
        && echo "OK merge tamam - tekrar '$DAL' dalindasin."
      exit $? ;;
  --durum)
      $PY - <<'PYEOF'
import json, pathlib, subprocess, time, os, sys
root = pathlib.Path(".")
lock = root / "workspace/.lock"
BOLD="\033[1m"; GREEN="\033[32m"; YELLOW="\033[33m"; RED="\033[31m"
CYAN="\033[36m"; DIM="\033[2m"; NC="\033[0m"; BLUE="\033[34m"

def bar(done, total, width=24):
    if total == 0: return "[" + "─"*width + "]"
    filled = int(width * done / total)
    return "[" + "█"*filled + "░"*(width-filled) + f"]"

# ── Process Kontrolü ──────────────────────────────────────────────────────────
pid = None
alive = False
if lock.exists():
    try:
        pid = int(lock.read_text().strip())
        os.kill(pid, 0)
        alive = True
    except (ValueError, OSError):
        pass

print()
print(f"{BOLD}{'─'*62}{NC}")
if alive:
    try:
        ps = subprocess.run(
            ["ps", "-o", "pid,%cpu,%mem,etime", "-p", str(pid)],
            capture_output=True, text=True
        )
        ps_lines = ps.stdout.strip().splitlines()
        if len(ps_lines) > 1:
            parts = ps_lines[1].split()
            cpu, mem, etime = parts[1], parts[2], parts[3]
            print(f"  {GREEN}●{NC} {BOLD}ÇALIŞIYOR{NC}  PID:{pid}  CPU:{cpu}%  RAM:{mem}%  Çalışma:{etime}")
    except Exception:
        print(f"  {GREEN}●{NC} {BOLD}ÇALIŞIYOR{NC}  PID:{pid}")
else:
    if lock.exists():
        print(f"  {RED}●{NC} {BOLD}DURDU{NC} {DIM}(lock takılı kaldı — ./basla.sh --sifirla önerilir){NC}")
    else:
        print(f"  {DIM}●  Boşta{NC}")

# ── Aktif Görev Detayı ───────────────────────────────────────────────────────
cur = {}
try:
    cur = json.loads((root/"workspace/.trace/current.json").read_text())
except Exception:
    pass

# Koşucu ölmüşse bayat 'started_at' sayacı gösterme; kesilme sebebini bas.
if cur.get("role") and (cur.get("ended_at") or cur.get("error") or not alive):
    ended = cur.get("ended_at") or cur.get("started_at") or time.time()
    kesildi = max(0, int(ended - cur.get("started_at", ended)))
    print(f"\n  {RED}✗ Son çağrı kesildi{NC}: {cur.get('task','?')} · {cur.get('role','?')}  "
          f"{DIM}({kesildi//60}dk {kesildi%60:02d}s sürdü){NC}")
    if cur.get("error"):
        print(f"  {DIM}sebep: {str(cur['error'])[:100]}{NC}")
    cur = {}

if cur.get("role"):
    elapsed = int(time.time() - cur.get("started_at", time.time()))
    el_m, el_s = elapsed // 60, elapsed % 60

    # Aynı role ait geçmiş ortalama süre
    avg_s = None
    idx_f = root/"workspace/.trace/index.jsonl"
    if idx_f.exists():
        rows = [json.loads(l) for l in idx_f.read_text().splitlines() if l.strip()]
        durations = [r["duration_s"] for r in rows
                     if r.get("duration_s") and r.get("role") == cur["role"]]
        if durations:
            avg_s = sum(durations) / len(durations)

    print(f"\n{BOLD}  ▸ Aktif Görev{NC}")
    print(f"  {'─'*58}")
    print(f"  {CYAN}Rol    {NC}: {BOLD}{cur['role']}{NC}  {DIM}({cur.get('title','')}){NC}")
    print(f"  {CYAN}Hedef  {NC}: {cur.get('target','?')}")
    print(f"  {CYAN}Sprint {NC}: {cur.get('sprint','?')} › {cur.get('task','?')}")
    print(f"  {CYAN}Model  {NC}: {cur.get('model','?')}  {DIM}({cur.get('effort','?')} effort){NC}")

    süre_str = f"{el_m}dk {el_s}s"
    if avg_s and elapsed > avg_s * 1.5:
        print(f"  {CYAN}Süre   {NC}: {YELLOW}{süre_str}  ⚠ Normalden uzun (ort. {int(avg_s)}s){NC}")
    elif avg_s:
        kalan = max(0, int(avg_s) - elapsed)
        kalan_str = f"{kalan//60}dk {kalan%60}s" if kalan > 0 else "bitiyor..."
        print(f"  {CYAN}Süre   {NC}: {süre_str}  {DIM}≈ {kalan_str} kaldı (ort. {int(avg_s)}s){NC}")
    else:
        print(f"  {CYAN}Süre   {NC}: {süre_str}")

    print(f"  {CYAN}Token  {NC}: {cur.get('prompt_chars',0):,} karakter")

    # ── Pipeline log: 429 / hata durumu ──────────────────────────────────────
    log_f = root / "workspace/logs/pipeline.log"
    if not log_f.exists():
        log_f = root / "pipeline.log"  # eski sürümden kalan kök logu
    if log_f.exists():
        log_lines = log_f.read_text(errors="replace").splitlines()
        # Son 60 satırda quota/hata ara
        son60 = log_lines[-60:]
        quota_lines = [l for l in son60 if "RESOURCE_EXHAUSTED" in l or "429" in l or "Kota/limit" in l]
        err_lines   = [l for l in son60 if "hata koduyla" in l.lower() or "ERROR" in l or "error:" in l.lower()]
        bekleme_lines = [l for l in son60 if "beklenip tekrar" in l]

        if quota_lines:
            # Kaç dakikadır bekleniyor?
            bekleme_sure = "?"
            for bl in reversed(bekleme_lines):
                import re
                m = re.search(r"(\d+)dk", bl)
                if m:
                    bekleme_sure = m.group(1) + "dk"
                    break
            print(f"\n  {BOLD}{'─'*58}{NC}")
            print(f"  {RED}⏸  API KOTASI DOLDU — 429 RESOURCE_EXHAUSTED{NC}")
            print(f"  {YELLOW}   Sistem 20s'de bir tekrar deniyor ({bekleme_sure} bekleniyor, maks 5sa){NC}")
            print(f"  {DIM}   Quota açılınca otomatik devam eder.{NC}")
            print(f"  {DIM}   Durdurmak için: ./basla.sh --durdur{NC}")
            print(f"  {BOLD}{'─'*58}{NC}")
        elif err_lines:
            last_err = err_lines[-1].strip()[:100]
            print(f"\n  {RED}⚠  Son hata:{NC} {DIM}{last_err}{NC}")

    # Canlı çıktının son satırları
    out_f = root/"workspace/.trace/current.out"
    if out_f.exists():
        content = out_f.read_text(errors="replace").strip()
        if content:
            son = [l for l in content.splitlines() if l.strip()][-3:]
            print(f"\n  {BOLD}Son çıktı:{NC}")
            for sat in son:
                print(f"  {DIM}│ {sat[:80]}{NC}")

# ── Sprint İlerlemesi ────────────────────────────────────────────────────────
p = None
try:
    import studio_board as B
    p = B.load()
except Exception:
    pass

if p and p.get("sprints"):
    try:
        sprints = p.get("sprints", [])
        total_s = len(sprints)
        done_s = sum(1 for s in sprints if s.get("status") == "DONE")
        all_tasks = [t for s in sprints for t in s.get("tasks", [])]
        total_t = len(all_tasks)
        done_t = sum(1 for t in all_tasks if t.get("status") in ("done", "DONE"))
        fail_t = sum(1 for t in all_tasks if t.get("status") in ("error", "failed", "FAILED"))

        print(f"\n{BOLD}  Sprint İlerlemesi (studio.db){NC}")
        print(f"  {'─'*58}")
        print(f"  Sprint  {bar(done_s, total_s)} {done_s}/{total_s}")
        print(f"  Görev   {bar(done_t, total_t)} {done_t}/{total_t}")
        if fail_t:
            print(f"  {RED}  ⚠  {fail_t} görev hatalı!{NC}")

        bloke_sprintler = [s for s in sprints if s.get("status") == "BLOCKED"]
        if bloke_sprintler:
            print(f"\n  {RED}{BOLD}⚠ Bloke Sprintler:{NC}")
            for bs in bloke_sprintler:
                sebep = bs.get("blocked_reason")
                if not sebep:
                    for t in bs.get("tasks", []):
                        if "telafi TALEP-" in (t.get("note") or ""):
                            sebep = f"{t['id']} telafiye devredildi"
                            break
                        elif t.get("status") in ("BLOCKED", "FAILED"):
                            sebep = f"{t['id']} ({t.get('status')})"
                            break
                print(f"  {RED}  • {bs['id']}{NC} — {bs.get('name','')[:40]} {YELLOW}[{sebep or 'Bağımlılık bekliyor'}]{NC}")

        # Aktif sprint detayı
        aktif = next((s for s in sprints if s.get("status") in ("READY","RUNNING")), None)
        if aktif:
            tasks = aktif.get("tasks", [])
            done_st = sum(1 for t in tasks if t.get("status") in ("done", "DONE"))
            print(f"\n  {BOLD}Aktif:{NC} {aktif['id']} — {aktif.get('name','')[:45]}")
            print(f"         {bar(done_st, len(tasks), 16)} {done_st}/{len(tasks)}")
            for t in tasks:
                st = t.get("status","?")
                icon = (f"{GREEN}✓{NC}" if st in ("done", "DONE")
                        else f"{YELLOW}▸{NC}" if st in ("RUNNING","running","in_progress")
                        else f"{RED}✗{NC}" if st in ("error","failed","FAILED")
                        else f"{DIM}·{NC}")
                note = f" {DIM}{t.get('note','')[:35]}{NC}" if t.get("note") else ""
                dur = f" {DIM}{t.get('duration_s',0):.0f}s{NC}" if t.get("duration_s") else ""
                print(f"    {icon} {t['id']:<10} {t.get('title','')[:40]}{dur}{note}")

        # Bir sonraki sprint
        sonraki = next((s for s in sprints if s.get("status") == "TODO"), None)
        if sonraki:
            tasks = sonraki.get("tasks", [])
            print(f"\n  {DIM}Sıradaki: {sonraki['id']} — {sonraki.get('name','')[:42]}  ({len(tasks)} görev){NC}")
    except Exception as e:
        print(f"  {DIM}Pano okunurken hata: {e}{NC}")
else:
    print(f"  {DIM}Pano: henüz üretilmedi{NC}")

# ── Son Çağrı İstatistikleri ─────────────────────────────────────────────────
idx_f = root/"workspace/.trace/index.jsonl"
if idx_f.exists():
    rows = [json.loads(l) for l in idx_f.read_text().splitlines() if l.strip()]
    if rows:
        tot_cost = sum(r.get("cost_usd") or 0 for r in rows)
        tot_tok  = sum(r.get("tokens_total") or 0 for r in rows)
        avg_dur  = sum(r.get("duration_s") or 0 for r in rows) / len(rows)
        errors   = [r for r in rows if r.get("error")]
        last5    = rows[-5:]

        print(f"\n{BOLD}  Çağrı Özeti{NC}  {DIM}(toplam {len(rows)} çağrı){NC}")
        print(f"  {'─'*58}")
        print(f"  Maliyet:{DIM} ${tot_cost:.4f}{NC}   Token:{DIM} {tot_tok:,}{NC}   Ort.süre:{DIM} {avg_dur:.0f}s{NC}")
        if errors:
            print(f"  {RED}⚠  {len(errors)} hatalı çağrı{NC}")

        print(f"\n  {DIM}Son 5 çağrı:{NC}")
        for r in last5:
            dur  = r.get("duration_s", 0)
            tok  = r.get("tokens_in", 0)
            cost = r.get("cost_usd") or 0
            icon = f"{RED}✗{NC}" if r.get("error") else f"{GREEN}✓{NC}"
            err_hint = f" {RED}{str(r.get('error',''))[:30]}{NC}" if r.get("error") else ""
            print(f"    {icon} #{r['seq']:<4} {r.get('role','?'):<22} {dur:>5.0f}s  {tok:>8,}t{err_hint}")

# ── Kota ─────────────────────────────────────────────────────────────────────
try:
    import studio_board as B
    d = B.ledger_read(); mg, mb = B.ledger_limits()
    doldu = d["gorev"] >= mg or d["maliyet"] >= mb
    dolmak_uzere = d["gorev"] >= mg * 0.8
    kr = RED if doldu else (YELLOW if dolmak_uzere else GREEN)
    ds = "DOLDU — onay bekliyor" if doldu else ("Dolmak üzere" if dolmak_uzere else "açık")
    print(f"\n  {BOLD}Kota:{NC} {kr}bugün {d['gorev']}/{mg} görev  ${d['maliyet']:.2f}/${mb:.2f}  [{ds}]{NC}")
except Exception:
    pass

# ── Framework Güncelleme Bildirimi ───────────────────────────────────────────
try:
    import studio_board as B
    g = B.framework_update_info()
    if g and g.get("update"):
        print(f"\n  {YELLOW}⚠  Studio v{g['remote']} güncellemesi mevcut{NC} "
              f"{DIM}(kurulu v{g['local']}){NC}")
        for c in (g.get("changes") or [])[:4]:
            print(f"     {DIM}• {c[:84]}{NC}")
        print(f"  {CYAN}   İncele: python3 scripts/studio_updater.py --kontrol{NC}")
except Exception:
    pass

# ── Motor Önerisi (kota beklemesi veya silinmiş model) ────────────────────────
try:
    import studio_board as B
    o = B.motor_oneri_oku()
    if o:
        if o.get("tur") == "gecersiz_model":
            on_ids = [m["id"] if isinstance(m, dict) else str(m)
                      for m in (o.get("oneriler") or [])[:4]]
            ilk = on_ids[0] if on_ids else "<model>"
            print(f"\n  {YELLOW}⚠  {o.get('backend', 'AI')} modeli artık mevcut değil: "
                  f"{o.get('model', '?')}{NC} {DIM}({o.get('hedef') or 'genel'}){NC}")
            if on_ids:
                print(f"  {CYAN}   Önerilen: {', '.join(on_ids)} → ./basla.sh --model {ilk} {o.get('backend', 'agy')}{NC}")
        else:
            alt = ", ".join(o.get("alternatifler") or []) or "—"
            print(f"\n  {YELLOW}⚠  {o['backend']} kotası bekleniyor{NC} "
                  f"{DIM}({o.get('hedef') or 'aktif görev'}){NC}")
            print(f"     {DIM}{o.get('reason','')[:80]}{NC}")
            print(f"  {CYAN}   Alternatif: {alt} → örn. ./basla.sh --motor "
                  f"{o.get('hedef') or '<görev>'} {(o.get('alternatifler') or ['claude'])[0]}{NC}")
except Exception:
    pass

print(f"{BOLD}{'─'*62}{NC}")
print()
PYEOF
      exit 0 ;;
  --durdur)
      if ! calisiyor_mu; then ylw "Çalışan koşu yok."; exit 0; fi
      $PY -c "import studio_board as B; B.request('stop', kaynak='cli')"
      grn "Durdurma istendi — çalışan çağrı bitince koşucu çıkacak."
      dim "Hemen kesmek için: ./basla.sh --oldur"
      exit 0 ;;
  --kapat)
      $PY scripts/servis_kapat.py kapat --panel --ortam --kosucu
      exit 0 ;;
  --servisler-kapat)
      $PY scripts/servis_kapat.py kapat --panel --ortam
      exit 0 ;;
  --servisler)
      $PY scripts/servis_kapat.py liste
      exit 0 ;;
  --oldur|--hard-stop)
      ok_msg=$($PY -c "import studio_board as B; ok, m = B.hard_stop(); print(('OK|' if ok else 'NO|') + m)")
      case "$ok_msg" in
        OK\|*)  grn "${ok_msg#OK|}" ;;
        *)      ylw "${ok_msg#NO|}" ;;
      esac
      exit 0 ;;
  --motor)
      shift
      $PY studio_board.py motor "$@"
      exit 0 ;;
  --modeller)
      shift
      if [ $# -gt 0 ] && [[ "${1:-}" != --* ]]; then
        _B="$1"; shift
        $PY scripts/modeller.py --backend "$_B" "$@"
      else
        $PY scripts/modeller.py "$@"
      fi
      exit $? ;;
  --model)
      shift
      if [ $# -lt 1 ]; then
        echo "Kullanım: ./basla.sh --model <model_id|auto> [agy|claude|devin]"
        exit 1
      fi
      _M="$1"; shift
      _B="${1:-${STUDIO_BACKEND:-agy}}"
      $PY scripts/modeller.py --backend "$_B" --sec "$_M"
      exit $? ;;
  --oncelik|--sira|--sprint-sira|--gec|--atla)
      $PY - "$@" <<'PYEOF'
import sys
import studio_board as B

cmd = sys.argv[1]
args = [a for a in sys.argv[2:] if not a.startswith("--")]
force = "--force" in sys.argv[2:]

if cmd == "--oncelik":
    if len(args) < 2:
        sys.exit("Kullanım: ./basla.sh --oncelik <görev_id> <değer>")
    tid, deger = args[0], int(args[1])
    if not B.set_priority(tid, deger):
        sys.exit(f"Görev bulunamadı: {tid}")
    B.request("reload", kaynak="cli")
    print(f"✓ {tid} önceliği {deger} olarak ayarlandı (büyük = önce koşar).")

elif cmd == "--sira":
    if len(args) < 2:
        sys.exit("Kullanım: ./basla.sh --sira <görev_id> <pozisyon>")
    tid, poz = args[0], int(args[1])
    if not B.reorder_task(tid, poz):
        sys.exit(f"Görev bulunamadı: {tid}")
    B.request("reload", kaynak="cli")
    print(f"✓ {tid} sprint içinde {poz}. sıraya taşındı.")

elif cmd == "--sprint-sira":
    if len(args) < 2:
        sys.exit("Kullanım: ./basla.sh --sprint-sira <sprint_id> <pozisyon>")
    sid, poz = args[0], int(args[1])
    if not B.reorder_sprint(sid, poz):
        sys.exit(f"Sprint bulunamadı: {sid}")
    B.request("reload", kaynak="cli")
    print(f"✓ {sid} {poz}. sıraya taşındı.")

elif cmd == "--gec":
    if len(args) < 1:
        sys.exit("Kullanım: ./basla.sh --gec <görev_id> [--force]")
    tid = args[0]
    try:
        board = B.load()
    except Exception:
        sys.exit("Pano yok — önce ./basla.sh ile koşu başlatın.")
    s, t = B.find_task(board, tid)
    if t is None:
        sys.exit(f"Görev bulunamadı: {tid}")
    if t["status"] in B.TERMINAL:
        sys.exit(f"{tid} zaten kapalı ({t['status']}).")
    B.request("goto", tid, kaynak="cli")
    if force:
        B.request("force", kaynak="cli")
        print(f"✓ {tid} hedeflendi — çalışan çağrı anında kesilip bu göreve geçilecek.")
    else:
        print(f"✓ {tid} hedeflendi — mevcut çağrı bitince bu göreve geçilecek.")

elif cmd == "--atla":
    tid = args[0] if args else None
    if not tid:
        try:
            board = B.load()
            _, run = B.find_running(board)
            if run:
                tid = run["id"]
            else:
                _, t = B.next_ready(board)
                tid = t["id"] if t else None
        except Exception:
            tid = None
    if not tid:
        sys.exit("Atlanacak görev bulunamadı.")
    B.request("skip", tid, kaynak="cli")
    if force:
        B.request("force", kaynak="cli")
        print(f"✓ {tid} atlanacak — çalışan çağrı anında kesiliyor.")
    else:
        print(f"✓ {tid} atlanacak — mevcut çağrı bitince uygulanır.")
PYEOF
      exit 0 ;;
  --sifirla)
      if calisiyor_mu; then red "Önce koşuyu durdur: ./basla.sh --durdur"; exit 1; fi
      TS=$(date +%Y%m%d_%H%M%S)
      mkdir -p "_arsiv/$TS"
      for d in workspace/docs workspace/src workspace/tests; do
        [ -d "$d" ] && mv "$d" "_arsiv/$TS/" 2>/dev/null
      done
      # Panoyu arşivle (yedek) ve studio.db'den temizle
      $PY - "_arsiv/$TS" <<'PYEOF'
import json, pathlib, sys
import studio_board as B
try:
    board = B.db_load_board()
    if board and board.get("sprints"):
        pathlib.Path(sys.argv[1], "sprint_panosu_yedek.json").write_text(
            json.dumps(board, indent=2, ensure_ascii=False), encoding="utf-8")
except Exception:
    pass
B.board_reset()
PYEOF
      rm -f workspace/pano.json
      rm -f workspace/.state.json
      rm -rf workspace/.trace workspace/.control workspace/.stale
      grn "Sıfırlandı. Önceki çıktılar: _arsiv/$TS/"
      exit 0 ;;
esac

STUDIO_ONLY_GEMINI="${STUDIO_ONLY_GEMINI:-0}"
for _arg in "$@"; do
  if [ "$_arg" = "--gemini" ]; then
    export STUDIO_BACKEND="agy"
    export STUDIO_ONLY_GEMINI="1"
    break
  fi
done

SADECE_KONTROL=0
[ "${1:-}" = "--kontrol" ] && SADECE_KONTROL=1

STUDIO_MOD="${STUDIO_MOD:-}"
if [ "${1:-}" = "--mevcut" ] || [ "${1:-}" = "--mod2" ]; then
  STUDIO_MOD="2"
  shift
elif [ "${1:-}" = "--mod" ]; then
  STUDIO_MOD="${2:-}"
  if [ "$STUDIO_MOD" != "1" ] && [ "$STUDIO_MOD" != "2" ]; then
    red "Kullanım: ./basla.sh --mod <1|2>"
    exit 1
  fi
  shift 2
fi

# Güvenli koruma: workspace/src altında mevcut kod varsa ve mod belirtilmemişse Mod 1'in üzerine yazmasını önle
if [ -z "$STUDIO_MOD" ] && [ "$SADECE_KONTROL" = "0" ] && [ -d workspace/src ] && [ -n "$(ls -A workspace/src 2>/dev/null)" ]; then
  if [ ! -f workspace/studio.db ] && [ ! -f workspace/docs/mod2_mutabakat.json ]; then
    ylw "! workspace/src altında mevcut kod tabanı tespit edildi (Mod 2 önerilir)."
    dim "  Mevcut koda ve manuel değişikliklere zarar vermeden devralmak için: ./basla.sh --mod 2"
    dim "  Yine de sıfırdan Mod 1 akışını zorlamak için: ./basla.sh --mod 1"
    if [ -t 0 ]; then
      printf "Mod 2 (mevcut proje devralma) ile devam edilsin mi? (e/h): "
      read -r _MOD_SECIM
      if [ "$_MOD_SECIM" = "e" ] || [ "$_MOD_SECIM" = "E" ]; then
        STUDIO_MOD="2"
      else
        exit 2
      fi
    else
      exit 2
    fi
  fi
fi
STUDIO_MOD="${STUDIO_MOD:-1}"

# ---------------------------------------------------------------- ön koşullar
echo "── Ön koşullar ──────────────────────────────"
HATA=0

if [ ! -x "$PY" ]; then
  ylw "· venv yok, kuruluyor..."
  python3 -m venv .venv || { red "✗ venv kurulamadı"; exit 1; }
fi
grn "✓ Python ortamı hazır"

# PATH'e ~/.local/bin ekle
export PATH="$HOME/.local/bin:$PATH"

# Model arka ucu kontrolü (STUDIO_BACKEND: agy | devin)
if [ "$STUDIO_ONLY_GEMINI" = "1" ]; then
  STUDIO_BACKEND="agy"
  grn "✓ Motor: Yalnızca Google Gemini (agy) kilitlendi (harici motorlar devre dışı)"
else
  STUDIO_BACKEND="${STUDIO_BACKEND:-agy}"
fi

if [ "$STUDIO_BACKEND" = "devin" ]; then
  DEVIN_EXE="$(command -v devin 2>/dev/null || true)"
  if [ -z "$DEVIN_EXE" ] && [ -x "$HOME/.local/bin/devin" ]; then
    DEVIN_EXE="$HOME/.local/bin/devin"
  fi
  if [ -z "$DEVIN_EXE" ] && [ -x "/Applications/Devin.app/Contents/Resources/app/extensions/windsurf/devin/bin/devin" ]; then
    DEVIN_EXE="/Applications/Devin.app/Contents/Resources/app/extensions/windsurf/devin/bin/devin"
  fi

  if [ -n "$DEVIN_EXE" ]; then
    grn "✓ devin bulundu ($DEVIN_EXE)"
    [ "${STUDIO_DEVIN_CLOUD:-0}" = "1" ] && dim "  · Devin Cloud oturumları etkin (STUDIO_DEVIN_CLOUD=1)"
    # Oturum kontrolü: token süresizdir; koşu ortasında patlamamak için erken uyar.
    if "$DEVIN_EXE" auth status 2>&1 | grep -qi "not logged in"; then
      red "✗ devin oturumu yok. Bir kez 'devin auth login' çalıştırın (token süresizdir)."; HATA=1
    else
      grn "✓ devin oturumu açık"
    fi
  else
    red "✗ devin bulunamadı. Lütfen Devin CLI'nın kurulu olduğundan emin olun (~/.local/bin/devin)"; HATA=1
  fi
else
  AGY_EXE="$(command -v agy 2>/dev/null || true)"
  if [ -z "$AGY_EXE" ] && [ -x "$HOME/.local/bin/agy" ]; then
    AGY_EXE="$HOME/.local/bin/agy"
  fi

  if [ -n "$AGY_EXE" ]; then
    grn "✓ agy bulundu ($AGY_EXE)"
  else
    red "✗ agy bulunamadı. Lütfen Antigravity CLI'nın kurulu olduğundan emin olun (~/.local/bin/agy)"; HATA=1
  fi
fi

# Dinamik model doğrulaması: ayarlı model sağlayıcı listesinden silinmişse öner ve seçtir (#392)
if [ "$HATA" = "0" ]; then
  _MOD_ARGS=(--backend "$STUDIO_BACKEND" --kontrol)
  if [ "$SADECE_KONTROL" != "1" ] && [ -t 0 ]; then
    _MOD_ARGS+=(--etkilesimli)
  fi
  if ! STUDIO_AGY_BIN="${AGY_EXE:-${STUDIO_AGY_BIN:-}}" STUDIO_DEVIN_BIN="${DEVIN_EXE:-${STUDIO_DEVIN_BIN:-}}" \
       $PY scripts/modeller.py "${_MOD_ARGS[@]}"; then
    if [ "$SADECE_KONTROL" = "1" ]; then
      ylw "! Ayarlı model artık mevcut değil (yukarıdaki önerilerden birini './basla.sh --model <id>' ile seçebilirsiniz)"
    else
      ylw "! Ayarlı model listede bulunamadı — koşucu açılışta panelden veya './basla.sh --model <id>' ile seçim bekleyecek"
    fi
  fi
fi

# Kapsam dokümanı workspace kuralıyla workspace/docs/ altında durabilir.
KAPSAM="workspace/docs/proje_kapsami.md"
[ -f "$KAPSAM" ] || KAPSAM="proje_kapsami.md"
if [ ! -f "$KAPSAM" ]; then
  if [ "$STUDIO_MOD" = "2" ]; then
    ylw "! proje_kapsami.md yok (Mod 2'de mevcut kod tabanından analizle başlanabilir)"
  else
    red "✗ proje_kapsami.md yok (kökte ve workspace/docs/ altında bulunamadı)"; HATA=1
  fi
elif grep -q "BURAYI DOLDUR" "$KAPSAM"; then
  ylw "! proje_kapsami.md'de doldurulmamış bölümler var — roller varsayım üretecek"
else
  grn "✓ Kapsam dokümanı hazır ($(wc -l < "$KAPSAM" | tr -d ' ') satır)"
fi

if calisiyor_mu; then
  PIDS=$(kosucu_pid)
  web_panel_baslat
  if [ "$SADECE_KONTROL" = "1" ]; then
    # Denetim modunda çalışan koşu sorun değil, bilgi.
    grn "✓ Koşu hâlihazırda çalışıyor (pid: $PIDS)"
    echo
    $0 --durum
    echo
    dim "İzlemek için: ./basla.sh --izle    Durdurmak için: ./basla.sh --durdur"
    exit 0
  fi
  ylw "! Zaten çalışan bir koşu var (pid: $PIDS) — ikinci koşucu başlatılmayacak."
  dim "  Aynı dosyalara iki süreç yazmasın diye engelleniyor."
  echo
  dim "  Kontrol ekranı açılıyor..."
  sleep 1
  exec $PY studio_ctl.py
fi

[ "$HATA" = "1" ] && { echo; red "Ön koşullar sağlanmadı."; exit 1; }

if [ "$SADECE_KONTROL" = "1" ]; then
  echo; grn "Her şey hazır. Başlatmak için: ./basla.sh"
  exit 0
fi

# ---------------------------------------------------------------- 1. Kurtarma ve Dağıtım Nöbetçisi (Failover & Deploy Sentinel)
$PY scripts/recovery_sentinel.py

# ---------------------------------------------------------------- 2. Müşteri Talepleri Senkronizasyonu
$PY - <<'PYEOF'
import sys
sys.path.insert(0, "scripts")
try:
    import studio_yetkilisi as SY
    eklenen = SY.otomatik_musteri_talepleri_senkronize_et()
    if eklenen > 0:
        print(f"  [✓] {eklenen} adet müşteri talebi algılandı ve sprint panosuna eklendi.")
except Exception:
    pass

try:
    import github_issue_bridge as GH
    eslenmemis = GH.eslenmemis_github_islerini_bul()
    if eslenmemis:
        print(f"  [!] 🐙 GitHub üzerinde stüdyoya henüz aktarılmamış {len(eslenmemis)} açık iş var:")
        for item in eslenmemis[:3]:
            tur = 'PR' if item.get('is_pr') else 'Issue'
            print(f"      • #{item.get('number')} [{tur}] {item.get('title')}")
        if len(eslenmemis) > 3:
            print(f"      ... ve {len(eslenmemis) - 3} adet daha.")
        print("      Stüdyo iş listesine almak için: ./musteri.sh --sync-github")
except Exception:
    pass
PYEOF

# ---------------------------------------------------------------- çalıştır
echo
echo "── Başlatılıyor ─────────────────────────────"
dim "Aşama 1/2  tasarım rolleri → mimari, backlog, güvenlik, paket raporu, sprint panosu"
dim "Aşama 2/2  yapım görevleri → pano sırasına göre kod ve testler"
echo
$PY studio_engine.py --dry-run 2>&1 | grep -E "^\[i\] (Motor|[0-9]+ rol)" | sed 's/^/  /'
echo
dim "Log: $LOG    Durdurmak için kontrol ekranında 's'"
echo

web_panel_baslat

# Mod 2: Eğer mutabakat henüz planlanmadıysa doğrudan terminal sihirbazını aç
if [ "$STUDIO_MOD" = "2" ] && [ -t 0 ]; then
  _MUT_DURUM="$($PY -c "import json; p='workspace/docs/mod2_mutabakat.json'; print(json.load(open(p)).get('durum') if __import__('os').path.exists(p) else '')" 2>/dev/null || true)"
  if [ "$_MUT_DURUM" != "PLANLANDI" ]; then
    $PY scripts/mod2_mutabakat.py --wizard
    _WIZ_EXIT=$?
    if [ $_WIZ_EXIT -ne 0 ]; then
      dim "Mod 2 mutabakatı tamamlanmadı. Çıkılıyor."
      exit $_WIZ_EXIT
    fi
  fi
fi

# Bilinçli başlatma: 'acil durdur' (devre_disi) bayrağı kalmışsa temizle,
# yoksa koşucu ilk döngüde hiçbir şey yapmadan çıkar.
$PY -c "import studio_board as B; B.clear('devre_disi')" 2>/dev/null || true

# Arka plan sürecine mutlak komut yollarını ve backend ayarlarını geçir
export STUDIO_BACKEND="${STUDIO_BACKEND:-agy}"
export STUDIO_AGY_BIN="${AGY_EXE:-$HOME/.local/bin/agy}"
[ -n "${DEVIN_EXE:-}" ] && export STUDIO_DEVIN_BIN="$DEVIN_EXE"
mkdir -p "$(dirname "$LOG")"
nohup $PY studio_engine.py --full --mod "$STUDIO_MOD" ${STUDIO_ONLY_GEMINI:+--gemini} --yes ${STUDIO_BUTCE:+--max-cost $STUDIO_BUTCE} "$@" > "$LOG" 2>&1 &
PID=$!
sleep 2
if ! kill -0 "$PID" 2>/dev/null; then
  red "✗ Koşucu hemen düştü. Son satırlar:"; tail -15 "$LOG"
  dim "Panel açık kaldı (log ve durum için): http://${STUDIO_WEB_HOST:-127.0.0.1}:${STUDIO_WEB_PORT:-8090}/panel"
  exit 1
fi
grn "✓ Koşucu çalışıyor (pid $PID)"

echo
dim "Kontrol ekranı açılıyor — çıkmak için 'q' (çıkışta servisleri de kapatmayı seçebilirsin; koşu arka planda devam eder)"
sleep 2
exec $PY studio_ctl.py
