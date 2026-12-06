# Ekran Yansıt 2.0

PC'nin (ve istersen telefonun) **ekranını ve sesini** aynı Wi-Fi'deki TV'ye yansıtır.
TV'ye hiçbir şey kurulmaz: TV'nin internet tarayıcısı yeterli.

## PC'de kullanım
1. `EkranYansit.exe`'yi aç.
2. Pencerede yazan adresi (ör. `http://192.168.1.35:8080`) TV'nin tarayıcısında aç.
3. Kumandada **OK** tuşuna bas: tam ekran olur ve ses açılır.

İlk açılışta Windows Güvenlik Duvarı izin ister: **Özel ağlar** kutusunu işaretleyip izin ver.

Ayarlar: ekran seçimi (birden çok monitör), çözünürlük (720p / 1080p / orijinal), kalite, FPS,
sesi aç/kapat, fare imleci, duraklat.

## Telefonda kullanım (Android 10+)
1. `EkranYansit.apk`'yı kur, aç.
2. **Yansıtmayı başlat** → mikrofon/ses iznine ve "ekranı paylaş" uyarısına izin ver.
3. Uygulamada yazan adresi TV'nin tarayıcısında aç, OK'ye bas.

Xiaomi/Redmi telefonlarda uygulama arka planda kapanıyorsa:
Ayarlar → Uygulamalar → Ekran Yansıt → Pil tasarrufu → **Kısıtlama yok**.

Bazı uygulamalar (Netflix, bazı banka/ödeme uygulamaları) sesinin veya görüntüsünün
kaydedilmesine izin vermez; onlarda ses gitmez ya da ekran siyah görünür.

## İpuçları
- Görüntü takılıyorsa çözünürlüğü 720p'ye, FPS'yi 15–20'ye indir.
- Ses görüntünün biraz önünde/arkasındaysa adrese `?tampon=0.15` ekle (sayı büyüdükçe ses gecikir).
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

Bağlantı: WebSocket üzerinden JPEG kareler + 48 kHz PCM ses; WebSocket'i desteklemeyen
eski TV'ler için sessiz MJPEG ve tek-resim modları.
