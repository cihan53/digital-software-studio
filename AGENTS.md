# Digital Software Studio — Geliştirme ve İş Akışı Kuralları

Bu dosya, projede yapılacak tüm görevler, hata düzeltmeleri ve özellik geliştirmeleri için zorunlu iş akışı kurallarını tanımlar.

---

## 📌 Zorunlu Görev / Hata Çözüm İş Akışı (Git Issue & Branch & PR Kuralı)

> Bu akış `~/.gemini/config/rules/git_development_workflow.md` global kuralıyla
> aynı konvansiyonu kullanır: `master` taban dalı, `bug/<N>` / `feature/<N>` dalları.

Kullanıcı **"bunu çöz"**, **"bu hatayı gider"**, **"bunu yap"** veya herhangi bir geliştirme/düzeltme istediğinde kesinlikle aşağıdaki adımlar sırasıyla uygulanmalıdır:

1. **GitHub Issue Aç:**
   * Görev veya hata için GitHub üzerinde açıklayıcı bir Issue oluşturulur:
     ```bash
     gh issue create --title "<Kısa ve net başlık>" --body "<Detaylı açıklama ve kabul kriterleri>"
     ```
   * Oluşturulan Issue numarası (örn. `#12`) alınır.

2. **Master'dan Dal (Branch) Aç:**
   * Ana dal güncellenir ve Issue numarası referans alınarak yeni dal açılır.
     Hatalar `bug/<N>`, özellikler/iyileştirmeler `feature/<N>` adını alır:
     ```bash
     git checkout master
     git pull origin master
     git checkout -b bug/<issue_number>        # hata için
     git checkout -b feature/<issue_number>    # özellik için
     ```
   * Not: deponun ana dalı `master` yerine `main` ise `main` kullanılır
     (`git remote show origin | grep 'HEAD branch'` ile görülebilir).

3. **Geliştirmeyi Dal İçerisinde Yap ve Doğrula:**
   * İlgili değişiklikler ve testler sadece bu dal üzerinde gerçekleştirilir.
   * Planlama modu gerekiyorsa plan hazırlanır ve onay alınır, ardından kodlama tamamlanır.
   * Testler ve doğrulamalar çalıştırılır.

4. **Değişiklikleri Commit ve Push Et:**
   ```bash
   git add .
   git commit -m "fix/feat: <açıklama> (#<issue_number>)"
   git push -u origin bug/<issue_number>
   ```

5. **Merge Request / Pull Request (MR/PR) Aç:**
   * GitHub üzerinde `master` dalına doğru bir Pull Request açılır ve Issue ile bağlanır:
     ```bash
     gh pr create --title "<PR Başlığı>" --body "Closes #<issue_number>\n\n<Yapılan değişikliklerin özeti>" --base master
     ```
   * PR linki kullanıcıya sunulur.

---

## 📁 Çalışma Alanı (workspace/) Kuralı

Studio ile bir proje geliştirilirken **projeye ait tüm üretilen dosyalar,
geçici durum ve runtime artefaktları `workspace/` altında yaşar.** Repo
kökü yalnızca framework dosyalarını (sync ile güncellenir) ve genel dokümanları
(AGENTS.md, README) barındırır. **YALITIM KURALI:** projeye özel HER dosya `workspace/`
altında yaşar, framework dosyalarının üzerine yazılmaz; bu sayede framework güncellemesi
(`sync_studio.sh`) projeye hiçbir şekilde dokunmaz:
`workspace/docs/proje_kapsami.md`, `workspace/docs/org_chart.json`, `workspace/studio.config.json`,
`workspace/scripts/<ad>` (framework betiğinin projeye özel sürümü: `workspace/scripts/` öncelikli çözülür,
örn. `uat_live_audit.mjs`, `tarayici_test_izle.mjs`) ve projeye ait tüm betikler.

| Konum | İçerik |
|---|---|
| `workspace/studio.db` | Tek doğruluk kaynağı (pano, talepler, kota, audit); git'e girmez, `workspace/pano_snapshot.json` (`scripts/pano_snapshot.py export`) takip edilir |
| `workspace/scripts/` | Projeye özel betikler ve framework betiklerinin proje override'ları |
| `workspace/logs/` | pipeline.log ve diğer süreç logları |
| `workspace/.trace/` | Çağrı izleri (current.json, index.jsonl, NNNN.json) |
| `workspace/.control/` | Kontrol bayrakları (pause/stop/skip/...) |
| `workspace/docs/` | Üretilen dokümanlar, çözüm planları, talep raporları |
| `workspace/src/` | Üretilen proje kaynak kodu |

Kurallar:
- Yeni runtime/geçici dosya eklerken köke değil `workspace/` (veya uygun alt
  dizinine) yazın; `.gitignore` gerektirmemesi için kökte artefakt bırakmayın.
- Kökte `studio.db` bulunursa `studio_board.db_conn()` ilk bağlantıda
  otomatik olarak `workspace/` altına taşır (tek seferlik migrasyon).
- `.studio-version` tek istisnadır: hangi framework sürümünün kurulu
  olduğunu gösteren kökteki provensans dosyasıdır ve commit'lenir.

---

## ✅ Kalite Kapıları (scripts/kalite_kapilari.py)

Her görev kapanmadan önce deterministik (LLM'siz) denetimler koşar:
regresyon taraması, fix+test eşleştirmesi, smoke checklist
(`workspace/smoke_checklist.json`) ve **derleme/import kapısı**:

- `workspace/src/` altında değişen `.ts/.vue/.js` dosyalarındaki relative
  import'lar diskte çözülüyor mu? Çözülemeyen import (`Cannot find module`)
  görev notuna düşer ve `[BUILD] <task>` müşteri talebi açılır.
- `workspace/build_checklist.json` (opt-in) ile projeye özel derleme
  komutları koşturulabilir:
  `{"checks": [{"name": "...", "command": "npx vue-tsc --noEmit",
   "cwd": "workspace/src/frontend", "timeout_s": 180}]}`
- **Teknik SEO Bütünlük Kapısı (`scripts/kalite_kapilari.py seo`):**
  `.htaccess`, `robots.txt`, `nuxt.config.*`, `next.config.*`, `seo-html` veya
  `sitemap` dosyalarına dokunan her görevde otomatik koşar ve ihlal varsa
  görevi `[SEO]` telafi talebine devreder:
  - Kök URL (`/`) asla `/200.html` boş SPA kabuğuna düşmemelidir (`/index.html`
    öncelikli sunulur).
  - `robots.txt` içinde `Disallow: /api/` yasaktır (Googlebot JS render
    sırasında API verisini çekemez; indeksleme engeli için API yanıtlarında
    `X-Robots-Tag: noindex` kullanılır).
  - `nuxt.config.*` içinde `app.head.htmlAttrs.lang` zorunludur.
  - Genel 2-segmentli dinamik SEO kuralları özel rotaları (örn. il rehberleri)
    yutmamalı, özel kurallar önce gelmelidir.
  - `smoke_checklist.json` HTTP kontrolleri `not_contains`, `header_contains`
    ve `min_length` alanlarını destekler.

---

## 🏷️ Versiyonlama & Release

Ana dala (`main`/`master`) yapılan her merge'de GitHub Actions
(`.github/workflows/release.yml`) otomatik olarak `studio.version` sürümünü
yükseltir, changelog'a merge mesajını düşer ve `vX.Y.Z` tag'i atar:

- `BREAKING`/`!:`/`major:` önekli merge → **major**, `minor:`/`[minor]`
  işaretli merge → **minor**, diğerleri (küçük düzenlemeler ve `feat:`
  dahil) → **patch** — rutin değişiklikler son haneyi artırır (1.x.Y);
  orta hane yalnızca bilinçli `minor` etiketli sürümlerde atlar.
- Release commit'i `chore(release): vX.Y.Z [skip ci]` ile atılır ve yeniden
  tetiklenmez (döngü koruması)
- Projelerdeki `framework_update_info()` bu sürüm değişimini görüp kullanıcıya
  güncelleme bildirimi gösterir — tag/sürüm disiplini bildirim sisteminin
  tetikleyicisidir, elle `studio.version` düzenlenmesi gerekmez.
