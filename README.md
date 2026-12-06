# Ekran Yansıt 3.0

PC'nin (ve istersen telefonun) **ekranını ve sesini** aynı Wi-Fi'deki TV'ye yansıtır.
TV'ye hiçbir şey kurulmaz: TV'nin internet tarayıcısı yeterli.

## PC'de kullanım
1. `EkranYansit.exe`'yi aç (yanında `ffmpeg.exe` olmalı — ikisi aynı klasörde dursun).
2. Pencerede yazan adresi (ör. `http://192.168.1.35:8080`) TV'nin tarayıcısında aç.
3. Kumandada **OK** tuşuna bas: tam ekran olur ve ses açılır.

İlk açılışta Windows Güvenlik Duvarı izin ister: **Özel ağlar** kutusunu işaretleyip izin ver.

**Hızlı mod:** Görüntü ekran kartının donanım kodlayıcısıyla (NVIDIA / Intel / AMD) H.264'e
sıkıştırılır, ses AAC olarak aynı akışa eklenir. 4K 60 FPS'ye kadar. TV video çözemiyorsa program
kendiliğinden **uyumlu moda** (JPEG kareler) geçer.

Ayarlar: çözünürlük (720p / 1080p / 1440p / 4K / orijinal), 30–60 FPS, kalite (bit hızı),
ekran seçimi, ses aç/kapat, ses senkronu (±50 ms adımlarla), duraklat.

### Ses sadece TV'den çıksın
Ses kartında **PC hoparlörü: Sustur** seçiliyse (varsayılan) yansıtma başlayınca PC'nin sesi kapanır,
TV'den gelir; yansıtma bitince veya program kapanınca PC sesi eski haline döner.

Bazı ses sürücülerinde PC'yi susturmak TV'ye giden sesi de keser. Program bunu fark ederse PC sesini
kendiliğinden geri açar ve uyarı gösterir. O durumda çözüm:
1. Ücretsiz **VB-CABLE** sanal ses kartını kur (vb-audio.com/Cable).
2. Yansıtırken Windows ses çıkışını (sağ alttaki hoparlör simgesi) **CABLE Input** yap.
3. Program o sanal kartın sesini TV'ye gönderir, PC hoparlöründen ses çıkmaz.
   Bitince çıkışı tekrar kendi hoparlörüne al.

## Telefonda kullanım (Android 10+)
1. `EkranYansit.apk`'yı kur, aç.
2. **Yansıtmayı başlat** → mikrofon/ses iznine ve "ekranı paylaş" uyarısına izin ver.
3. Uygulamada yazan adresi TV'nin tarayıcısında aç, OK'ye bas.

Xiaomi/Redmi telefonlarda uygulama arka planda kapanıyorsa:
Ayarlar → Uygulamalar → Ekran Yansıt → Pil tasarrufu → **Kısıtlama yok**.

Bazı uygulamalar (Netflix, bazı banka/ödeme uygulamaları) sesinin veya görüntüsünün
kaydedilmesine izin vermez; onlarda ses gitmez ya da ekran siyah görünür.

## İpuçları
- Görüntü takılıyorsa önce **Kalite**'yi, sonra **Çözünürlük**'ü düşür. 4K için güçlü bir Wi-Fi
  (5 GHz, modeme yakın TV) ya da PC'yi kabloyla modeme bağlamak gerekir.
- Gecikmeyi görmek için adrese `?istat=1` ekle (sağ üstte gecikme ve çözünürlük yazar).
- Ses görüntüyle kaymışsa PC'deki **Senkron** düğmeleriyle ayarla.
- TV sayfası açılıyor ama görüntü gelmiyorsa adresin sonuna `?mod=resim` ekle (uyumlu mod, sessiz).
- Adresi TV tarayıcısında **yer imlerine** ekle, bir dahakine tek tıkla açılsın.
  (Modem PC'ye farklı IP verirse adres değişebilir; modemden sabit IP atayabilirsin.)

## GitHub'dan derleme
Klasörün **içindekileri** (`.github`, `android`, `ortak`, `pc`, `README.md`) yeni bir repoya yükle.
**Actions** sekmesinde "Derle" otomatik çalışır; bitince iki dosya çıkar:
- `EkranYansit-PC` → Windows programı
- `EkranYansit-Telefon` → Android APK

## Yapı
- `ortak/tv.html` — TV'de açılan sayfa (PC ve telefon aynı sayfayı kullanır)
- `pc/ekran_yansit.py` — Windows programı (Python)
- `android/` — Telefon uygulaması (Kotlin)

Bağlantı: WebSocket üzerinden parçalı MP4 (H.264 + AAC, Media Source Extensions). Yedekler:
JPEG kareler + PCM ses, sessiz MJPEG ve tek-resim. Telefon sürümü şimdilik JPEG modunu kullanır.
