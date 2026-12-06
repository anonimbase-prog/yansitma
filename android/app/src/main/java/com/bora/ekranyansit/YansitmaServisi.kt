package com.bora.ekranyansit

import android.Manifest
import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.graphics.Bitmap
import android.graphics.PixelFormat
import android.hardware.display.DisplayManager
import android.hardware.display.VirtualDisplay
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioPlaybackCaptureConfiguration
import android.media.AudioRecord
import android.media.ImageReader
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Handler
import android.os.HandlerThread
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.util.DisplayMetrics
import android.view.Display
import java.io.ByteArrayOutputStream
import kotlin.math.max
import kotlin.math.roundToInt

/** Telefon ekranını ve sesini yakalayıp yerel sunucudan TV'ye yayınlar. */
class YansitmaServisi : Service() {

    companion object {
        const val ACT_BASLAT = "baslat"
        const val ACT_DURDUR = "durdur"
        const val PORT = 8080
        private const val KANAL = "yansitma"

        @Volatile var aktif = false
        @Volatile var sunucu: Sunucu? = null
        @Volatile var sesDurum = "kapalı"
        @Volatile var uzunKenar = 1280
        @Volatile var kalite = 70
        @Volatile var fps = 24
        @Volatile var sesAcik = true
    }

    private var projeksiyon: MediaProjection? = null
    private var sanal: VirtualDisplay? = null
    private var okuyucu: ImageReader? = null
    private var islemci: HandlerThread? = null
    private var handler: Handler? = null
    private var sesKayit: AudioRecord? = null
    private var sesThread: Thread? = null
    private var uyanik: PowerManager.WakeLock? = null
    private var wifiKilit: WifiManager.WifiLock? = null

    private var genislik = 0
    private var yukseklik = 0
    private var yatay = false
    private var sonKareZaman = 0L
    private var bitmap: Bitmap? = null
    private val jpeg = ByteArrayOutputStream(256 * 1024)

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACT_DURDUR -> { stopSelf(); return START_NOT_STICKY }
            ACT_BASLAT -> {
                if (aktif) return START_NOT_STICKY
                val kod = intent.getIntExtra("kod", 0)
                val veri: Intent? = if (Build.VERSION.SDK_INT >= 33)
                    intent.getParcelableExtra("veri", Intent::class.java)
                else @Suppress("DEPRECATION") intent.getParcelableExtra("veri")
                if (veri == null) { stopSelf(); return START_NOT_STICKY }
                onPlanaGec()
                try {
                    baslat(kod, veri)
                } catch (e: Exception) {
                    sesDurum = "Başlatılamadı: ${e.message}"
                    stopSelf()
                }
            }
        }
        return START_NOT_STICKY
    }

    // ---------------------------------------------------------------- bildirim
    private fun bildirim(): Notification {
        val nm = getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(
            NotificationChannel(KANAL, "Ekran yansıtma", NotificationManager.IMPORTANCE_LOW)
        )
        val durdur = PendingIntent.getService(
            this, 1, Intent(this, YansitmaServisi::class.java).setAction(ACT_DURDUR),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )
        val ac = PendingIntent.getActivity(
            this, 2, Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )
        return Notification.Builder(this, KANAL)
            .setSmallIcon(android.R.drawable.ic_menu_share)
            .setContentTitle("Ekran TV'ye yansıtılıyor")
            .setContentText(Ag.adresler().firstOrNull()?.let { "http://$it:$PORT" } ?: "Wi-Fi bekleniyor")
            .setContentIntent(ac)
            .setOngoing(true)
            .addAction(Notification.Action.Builder(null, "Durdur", durdur).build())
            .build()
    }

    private fun onPlanaGec() {
        val n = bildirim()
        if (Build.VERSION.SDK_INT >= 29) {
            var tip = ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION
            val sesIzni = checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED
            if (Build.VERSION.SDK_INT >= 30 && sesIzni && sesAcik) tip = tip or ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE
            try {
                startForeground(1, n, tip)
            } catch (e: Exception) {
                startForeground(1, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION)
            }
        } else {
            startForeground(1, n)
        }
    }

    // ---------------------------------------------------------------- başlat
    private fun baslat(kod: Int, veri: Intent) {
        val mpm = getSystemService(MediaProjectionManager::class.java)
        val p = mpm.getMediaProjection(kod, veri) ?: throw IllegalStateException("izin yok")
        projeksiyon = p
        p.registerCallback(object : MediaProjection.Callback() {
            override fun onStop() { stopSelf() }
        }, Handler(Looper.getMainLooper()))

        val ht = HandlerThread("yakalama").also { it.start() }
        islemci = ht
        val h = Handler(ht.looper)
        handler = h

        val s = Sunucu(PORT, assets.open("tv.html").use { it.readBytes() })
        s.baslat()
        sunucu = s

        val m = gercekBoyut()
        boyutHesapla(m)
        val r = yeniOkuyucu()
        sanal = p.createVirtualDisplay(
            "EkranYansit", genislik, yukseklik, dpi(m),
            DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR, r.surface, null, h
        )
        h.postDelayed(donusKontrol, 700)

        aktif = true
        sesBaslat(p)

        uyanik = (getSystemService(Context.POWER_SERVICE) as PowerManager)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "EkranYansit:yayin").also { it.acquire() }
        @Suppress("DEPRECATION")
        val wifiTip = if (Build.VERSION.SDK_INT >= 29) WifiManager.WIFI_MODE_FULL_LOW_LATENCY
        else WifiManager.WIFI_MODE_FULL_HIGH_PERF
        wifiKilit = (applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager)
            .createWifiLock(wifiTip, "EkranYansit:wifi").also { it.acquire() }
    }

    // ---------------------------------------------------------------- görüntü
    private fun gercekBoyut(): DisplayMetrics {
        val d = getSystemService(DisplayManager::class.java).getDisplay(Display.DEFAULT_DISPLAY)
        val m = DisplayMetrics()
        @Suppress("DEPRECATION") d.getRealMetrics(m)
        return m
    }

    private fun olcek(m: DisplayMetrics): Float {
        val uzun = max(m.widthPixels, m.heightPixels)
        return if (uzunKenar in 1 until uzun) uzunKenar.toFloat() / uzun else 1f
    }

    private fun dpi(m: DisplayMetrics) = max(120, (m.densityDpi * olcek(m)).roundToInt())

    private fun boyutHesapla(m: DisplayMetrics) {
        val o = olcek(m)
        genislik = ((m.widthPixels * o).roundToInt() / 2) * 2
        yukseklik = ((m.heightPixels * o).roundToInt() / 2) * 2
        yatay = m.widthPixels > m.heightPixels
    }

    private fun yeniOkuyucu(): ImageReader {
        val r = ImageReader.newInstance(genislik, yukseklik, PixelFormat.RGBA_8888, 2)
        r.setOnImageAvailableListener({ kareIsle(it) }, handler)
        okuyucu = r
        return r
    }

    /** Telefon yan çevrilince (video izlerken) sanal ekranı yeniden boyutlandırır. */
    private val donusKontrol: Runnable = object : Runnable {
        override fun run() {
            try {
                val m = gercekBoyut()
                val simdiYatay = m.widthPixels > m.heightPixels
                val v = sanal
                if (v != null && simdiYatay != yatay) {
                    val eski = okuyucu
                    boyutHesapla(m)
                    val r = yeniOkuyucu()
                    v.resize(genislik, yukseklik, dpi(m))
                    v.surface = r.surface
                    eski?.close()
                    bitmap = null
                }
            } catch (_: Exception) {}
            handler?.postDelayed(this, 500)
        }
    }

    private fun kareIsle(r: ImageReader) {
        val img = try { r.acquireLatestImage() } catch (_: Exception) { null } ?: return
        try {
            val s = sunucu ?: return
            val simdi = SystemClock.uptimeMillis()
            val izleniyor = s.izleyici > 0 || System.currentTimeMillis() - s.sonResimIstek < 3000
            // Kimse izlemiyorsa saniyede 1 kare (yeni bağlanan TV'ye hazır kare olsun)
            val aralik = if (izleniyor) 1000L / max(1, fps) else 1000L
            if (simdi - sonKareZaman < aralik) return
            sonKareZaman = simdi

            val plane = img.planes[0]
            val pixStride = plane.pixelStride
            val dolgu = plane.rowStride - pixStride * img.width
            val bw = img.width + dolgu / pixStride
            var bmp = bitmap
            if (bmp == null || bmp.width != bw || bmp.height != img.height) {
                bmp = Bitmap.createBitmap(bw, img.height, Bitmap.Config.ARGB_8888)
                bitmap = bmp
            }
            plane.buffer.rewind()
            bmp!!.copyPixelsFromBuffer(plane.buffer)
            val cikti = if (bw != img.width) Bitmap.createBitmap(bmp, 0, 0, img.width, img.height) else bmp
            jpeg.reset()
            cikti.compress(Bitmap.CompressFormat.JPEG, kalite, jpeg)
            if (cikti !== bmp) cikti.recycle()
            s.kareYayinla(jpeg.toByteArray())
        } catch (_: Exception) {
        } finally {
            img.close()
        }
    }

    // ---------------------------------------------------------------- ses
    @SuppressLint("MissingPermission")
    private fun sesBaslat(p: MediaProjection) {
        val s = sunucu ?: return
        if (!sesAcik) { sesDurum = "kapalı"; return }
        if (Build.VERSION.SDK_INT < 29) { sesDurum = "Android 10 ve üstü gerekir"; return }
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            sesDurum = "ses izni verilmedi"; return
        }
        try {
            val cfg = AudioPlaybackCaptureConfiguration.Builder(p)
                .addMatchingUsage(AudioAttributes.USAGE_MEDIA)
                .addMatchingUsage(AudioAttributes.USAGE_GAME)
                .addMatchingUsage(AudioAttributes.USAGE_UNKNOWN)
                .build()
            val hz = 48000
            val bicim = AudioFormat.Builder()
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .setSampleRate(hz)
                .setChannelMask(AudioFormat.CHANNEL_IN_STEREO)
                .build()
            val enAz = AudioRecord.getMinBufferSize(hz, AudioFormat.CHANNEL_IN_STEREO, AudioFormat.ENCODING_PCM_16BIT)
            val kayit = AudioRecord.Builder()
                .setAudioFormat(bicim)
                .setBufferSizeInBytes(max(enAz, 3840 * 8))
                .setAudioPlaybackCaptureConfig(cfg)
                .build()
            kayit.startRecording()
            sesKayit = kayit
            s.sesBilgi = "{\"hz\":$hz,\"kanal\":2}"
            s.sesBilgisiDuyur()
            sesDurum = "açık"
            sesThread = Thread {
                val parca = ByteArray(3840) // 20 ms
                while (aktif) {
                    val n = try { kayit.read(parca, 0, parca.size) } catch (_: Exception) { -1 }
                    if (n < 0) break
                    if (n > 0 && s.wsSayisi > 0) s.sesYayinla(parca.copyOf(n - n % 4))
                }
            }.also { it.isDaemon = true; it.start() }
        } catch (e: Exception) {
            sesDurum = "ses açılamadı: ${e.message}"
        }
    }

    // ---------------------------------------------------------------- kapat
    override fun onDestroy() {
        aktif = false
        handler?.removeCallbacksAndMessages(null)
        try { sesKayit?.stop() } catch (_: Exception) {}
        try { sesThread?.join(300) } catch (_: Exception) {}
        try { sesKayit?.release() } catch (_: Exception) {}
        try { sanal?.release() } catch (_: Exception) {}
        try { okuyucu?.close() } catch (_: Exception) {}
        try { projeksiyon?.stop() } catch (_: Exception) {}
        sunucu?.durdur()
        sunucu = null
        try { uyanik?.release() } catch (_: Exception) {}
        try { wifiKilit?.release() } catch (_: Exception) {}
        islemci?.quitSafely()
        sesDurum = "kapalı"
        super.onDestroy()
    }
}
