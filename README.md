# `runpod_now` — Kişisel Bulut Oyun Sistemi (macOS & Windows)

RunPod üzerinde kiralanan **geçici (ephemeral) GPU pod**'larda Steam/Proton oyunlarını çalıştıran, görüntüyü **Moonlight** üzerinden düşük gecikmeyle yerel bilgisayara aktaran ve oyun kayıtlarını (**Steam Cloud** + **yerel bilgisayar kasası / Ludusavi**) SHA-256 doğrulamasıyla yedekleyip her açılışta kaldığı yerden devam ettiren çapraz platform orkestratör.

## Temel Özellikler

- **\$0/ay Depolama Maliyeti (Ephemeral Disk):** Oyunlar oturum açıldığında yüksek hızlı veri merkezi bağlantısıyla (1–10 Gbps) geçici NVMe diske (`/workspace`) indirilir; oturum kapandığında pod tamamen silinerek faturalama anında durdurulur.
- **Kaldığı Yerden Devam (Çift Katmanlı Save & Eşleştirme Koruması):**
  - Kapanışta Steam temizce kapatılır (`steam -shutdown`) ve **Steam Cloud** senkronizasyonunun tamamlanması beklenir.
  - Steam Cloud desteklemeyen veya Steam dışı oyunlar ile Proton prefix kayıtları **Ludusavi** ile paketlenip saf Python **SFTP** üzerinden yerel bilgisayarınıza çekilir ve **SHA-256** ile doğrulanır.
  - **Otomatik Sunshine Web Girişi & Kalıcı Moonlight PIN Eşleştirmesi:** Her oturumda benzersiz bir Sunshine Web Paneli şifresi üretilip arayüzde ve CLI'da gösterilir. İlk PIN eşleştirmesi tamamlandıktan sonra `sunshine_state.json` ve `credentials/` sertifikaları da yerel kasada saklanır ve sonraki geçici pod'lara otomatik geri yüklenir.
  - Yedekleme veya SHA-256 doğrulaması başarısız olursa pod **bilerek kapatılmaz** (veri kaybı koruması).
  - Son 10 oturumun versiyonlu yedeği tutulur (`runpod-now saves rollback <id>`).
- **Tam Çapraz Platform (macOS & Windows):** Harici `rsync` veya WSL gerektirmez; saf Python (`paramiko` SFTP) ile macOS ve Windows 10/11 üzerinde birebir aynı şekilde çalışır.
- **GeForce Now Tarzı Görsel Başlatıcı (`runpod-now ui`):**
  - **Oyun Kütüphanesi:** Steam kapak görselleri (ve çevrimdışı vektörel kapak yedeği), Ludusavi kayıt eşleşmesi (`Yerel kayıt hazır` rozeti), oyun sabitleme/ekleme/düzenleme/silme ve tek tıkla **"Oyna"** akışı.
  - **5 Aşamalı Canlı Rig Yaşam Döngüsü:** `GPU Seçimi -> Ephemeral Pod -> SSH Tüneli -> Save Senkronu -> Moonlight Yayını` adımlarını ve anlık süre/maliyet sayacını canlı izleme.
  - **GPU Marketi, Save Kasası ve Harcama Analizi:** Oturum başına ve kümülatif bulut harcama SVG grafikleri, SHA-256 doğrulamalı tek tıkla eski kayda dönüş (`Rollback`) ve açık unutulmuş pod denetimi (aktif oturum korunur).
  - **Güvenli Yerel Kontrol Sunucusu:** Sadece `127.0.0.1` üzerinde çalışır; `Host` (DNS rebinding), `Origin` (CSRF) ve `Content-Type: application/json` doğrulamaları uygular. RunPod API anahtarı URL sorgu parametresi yerine `Authorization: Bearer` başlığıyla gönderilir ve hata mesajlarından temizlenir.
  - **Klavye ve Erişilebilirlik:** `/` veya `Cmd/Ctrl+K` ile anlık arama, tam klavye navigasyonu, yüksek kontrastlı True-Black Flat tasarım sistemi ([DESIGN.md](DESIGN.md)).
- **Opsiyonel Tailscale 1:1 UDP Desteği:** RunPod dinamik NAT port eşlemelerinin yanı sıra `tailscale_auth_key` tanımlandığında konteyner otomatik Tailscale ağına katılır ve doğrudan `100.x.y.z` üzerinden sıfır port kaymasıyla 1:1 UDP akışı sağlar.
- **Maliyet Güvenliği (Watchdog & Ön Kontrol):** SSH anahtarı veya Docker imajı eksikse pod açıp para harcamadan önce durdurur; kurulum ortasında hata olursa yarım kalan pod'u otomatik siler; Moonlight bağlantısı kopup boşta kalındığında (varsayılan 15 dk) sunucu içi watchdog yedeği alıp pod'u kendi kendine kapatır.

---

## Sıfır Ek Kurulum (Bağımsız Masaüstü Uygulaması & Installer)

`runpod_now` son kullanıcıdan **hiçbir harici araç kurulumu beklemez**:
- **Gömülü Moonlight:** Resmi Moonlight yayın motoru kurulum paketinin (`vendor/`) içine doğrudan gömülür (veya geliştirici modunda ilk açılışta uygulama içine otomatik indirilir — macOS'ta `sudo` istemez, Windows'ta UAC istemez).
- **Gömülü SSH Anahtarı:** `ssh-keygen` komutuna ihtiyaç duymadan saf Python ile uygulama içi `Ed25519` anahtar çiftini ilk açılışta otomatik üretir.
- **Yerleşik Uygulama İkonları:** macOS (`.icns`) ve Windows (`.ico`) simgeleri harici görsel araç gerektirmeden saf Python ile üretilir.
- **Uygulama İçi Hızlı Başlangıç:** Kullanıcı yalnızca uygulamayı açıp ilk ekrandan RunPod API anahtarını ve Docker imajını kaydeder ve doğrudan hesap bağlantısını doğrular.

### Tek Dosya Kurulum Paketi Üretme (`.dmg` / `Setup.exe`)

Python, arayüz, ikon ve Moonlight'ı tek bir bağımsız masaüstü kurulum paketinde birleştirmek için:

```bash
# macOS'ta imzası doğrulanmış dist/runpod_now.app ve dist/runpod_now-macOS-Installer.dmg üretir
# Windows'ta dist/runpod_now-Windows-Setup.exe (Inno Setup yoksa tek tıkla kurulan .zip) üretir
.venv/bin/runpod-now build-installer
```

### GitHub Actions ile Otomatik Build & Yayınlama

Depoda hazır 3 iş akışı (`.github/workflows/`) bulunur:
- **`ci.yml`:** `ubuntu-latest`, `macos-latest` ve `windows-latest` üzerinde tüm pytest paketini çalıştırır.
- **`docker-image.yml`:** `docker/Dockerfile` imajını `linux/amd64` için derleyip otomatik olarak `ghcr.io/mertcanureten/runpod-now:latest` adresine yükler.
- **`release-installers.yml`:** `v*` etiketi (`git tag v0.1.0 && git push --tags`) gönderildiğinde macOS `.dmg` ve Windows `Setup.exe` kurulum paketlerini derleyip GitHub Release'e ekler.

---

## Geliştirici Ortamından Çalıştırma (macOS & Windows)

### 1. Projeyi Kurma
```bash
uv sync --extra dev
```

### 2. Sistem Denetimi (`doctor`) ve Sürüm Kontrolü
```bash
.venv/bin/runpod-now --version
.venv/bin/runpod-now doctor
```

### 3. Masaüstü Uygulamasını Açma
```bash
.venv/bin/runpod-now ui
```
*(Geliştirici ortamında ilk açılışta Moonlight sistemde yoksa uygulama kendi `vendor/` klasörüne otomatik indirip kurar.)*

---

## Docker İmajını Yerelden Build & Push Etme

RunPod pod'ları `linux/amd64` mimarisinde çalışır. Apple Silicon Mac'te build alıyorsanız `--platform linux/amd64` kullanın:

```bash
docker buildx build \
  --platform linux/amd64 \
  -f docker/Dockerfile \
  -t ghcr.io/mertcanureten/runpod-now:latest \
  --push .
```

---

## Masaüstü Uygulaması (macOS & Windows)

`runpod_now` tarayıcı sekmesine ihtiyaç duymadan işletim sisteminin yerleşik pencere katmanıyla (**macOS Cocoa/WKWebView** ve **Windows Edge WebView2**) bağımsız bir masaüstü uygulaması olarak çalışır:

```bash
# Doğrudan masaüstü uygulaması penceresini açar
.venv/bin/runpod-now ui
# veya konsolsuz GUI ikili dosyası ile:
.venv/bin/runpod-now-app
```
*(Windows'ta `.venv\Scripts\runpod-now-app.exe` siyah terminal penceresi açmadan doğrudan masaüstü penceresini başlatır.)*

### Çift Tıklanabilir Uygulama Paketi Oluşturma (`.app` / Masaüstü Kısayolu)

Terminal açmadan Spotlight, Dock, Finder veya Windows Masaüstü üzerinden çift tıklayarak başlatmak için:

```bash
.venv/bin/runpod-now install-desktop
```
- **macOS:** `~/Applications/runpod_now.app` uygulama paketini (ikonuyla birlikte) oluşturur (Dock'a sabitleyebilirsiniz).
- **Windows:** Masaüstünde konsolsuz `runpod_now.vbs` başlatıcısını oluşturur.
- *(İsteğe bağlı olarak yine web tarayıcısında açmak isterseniz `runpod-now ui --browser` kullanabilirsiniz.)*

---

## Komut Satırı (CLI) Kullanımı

```bash
# 0. Kurulumu, SSH anahtarını, Moonlight'ı, save kasasını ve RunPod bağlantısını denetle
runpod-now doctor
runpod-now --version

# 1. Müsait EU GPU'larını ve fiyatları gör
runpod-now gpus

# 2. Oyun oturumu başlat (GPU kirala -> save'leri yükle -> Moonlight'ı aç)
runpod-now up

# İlk oturumda Sunshine Web UI kullanıcı/şifresini görüp Moonlight PIN eşleştirmesi yapın:
runpod-now status

# 3. Oynarken ara yedek (checkpoint) almak isterseniz
runpod-now sync --note "boss-oncesi"

# 4. Oturumu kapat (Steam Cloud bekle -> save'leri yerel kasaya çek & doğrula -> pod'u sil)
runpod-now down

# 5. Yerel save geçmişini gör / eski kayda dön
runpod-now saves list
runpod-now saves rollback <SNAPSHOT_ID>

# 6. Açık unutulmuş pod var mı kontrol et (aktif oturumu korur)
runpod-now recover
```

---

## Testleri Çalıştırma

```bash
pytest -v
```
