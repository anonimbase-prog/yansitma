package com.bora.ekranyansit

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.media.projection.MediaProjectionManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.ViewGroup
import android.widget.Button
import android.widget.CheckBox
import android.widget.LinearLayout
import android.widget.RadioButton
import android.widget.RadioGroup
import android.widget.ScrollView
import android.widget.TextView
import java.net.Inet4Address
import java.net.NetworkInterface

/** Telefonun yerel ağ (Wi-Fi / hotspot) adresleri. */
object Ag {
    fun adresler(): List<String> {
        val wifi = ArrayList<String>()
        val diger = ArrayList<String>()
        try {
            for (ni in NetworkInterface.getNetworkInterfaces()) {
                if (!ni.isUp || ni.isLoopback) continue
                for (a in ni.inetAddresses) {
                    if (a is Inet4Address && a.isSiteLocalAddress) {
                        val ad = ni.name.lowercase()
                        if (ad.startsWith("wlan") || ad.startsWith("ap") || ad.startsWith("swlan")) wifi.add(a.hostAddress ?: continue)
                        else if (!ad.startsWith("rmnet") && !ad.startsWith("ccmni")) diger.add(a.hostAddress ?: continue)
                    }
                }
            }
        } catch (_: Exception) {}
        return wifi + diger
    }
}

class MainActivity : Activity() {

    private val IZIN_KODU = 10
    private val YANSITMA_KODU = 11
    private val ana = Handler(Looper.getMainLooper())

    private lateinit var adres: TextView
    private lateinit var durum: TextView
    private lateinit var dugme: Button
    private lateinit var sesKutu: CheckBox

    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()

    private fun yazi(t: String, boy: Float, renk: Int, kalin: Boolean = false) = TextView(this).apply {
        text = t; textSize = boy; setTextColor(renk); gravity = Gravity.CENTER
        if (kalin) typeface = Typeface.DEFAULT_BOLD
        setPadding(0, dp(6), 0, dp(6))
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val kok = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Color.parseColor("#14161C"))
            setPadding(dp(24), dp(36), dp(24), dp(24))
        }
        kok.addView(yazi("Ekran Yansıt", 26f, Color.WHITE, true))
        kok.addView(yazi("TV'nin tarayıcısında şu adresi aç:", 15f, Color.parseColor("#9AA0AA")))
        adres = yazi("", 26f, Color.parseColor("#4FC3F7"), true)
        kok.addView(adres)
        kok.addView(yazi("Telefon ve TV aynı Wi-Fi'de olmalı.\nSesi açmak için TV'de kumandanın OK tuşuna bas.",
            13f, Color.parseColor("#6B7280")))

        val kalite = RadioGroup(this).apply { orientation = RadioGroup.HORIZONTAL; gravity = Gravity.CENTER }
        val secenek = listOf("720p" to 1280, "1080p" to 1920, "Orijinal" to 0)
        secenek.forEachIndexed { i, (ad, deger) ->
            kalite.addView(RadioButton(this).apply {
                id = 100 + i; text = ad; setTextColor(Color.WHITE); textSize = 15f
                setOnClickListener { YansitmaServisi.uzunKenar = deger }
                isChecked = YansitmaServisi.uzunKenar == deger
            })
        }
        kok.addView(kalite, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
            ViewGroup.LayoutParams.WRAP_CONTENT).apply { topMargin = dp(20) })

        sesKutu = CheckBox(this).apply {
            text = "Sesi de TV'ye aktar"; setTextColor(Color.WHITE); textSize = 16f
            isChecked = YansitmaServisi.sesAcik
            setOnCheckedChangeListener { _, b -> YansitmaServisi.sesAcik = b }
        }
        kok.addView(sesKutu, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT).apply { gravity = Gravity.CENTER_HORIZONTAL; topMargin = dp(8) })

        dugme = Button(this).apply {
            textSize = 20f
            setOnClickListener { if (YansitmaServisi.aktif) durdur() else izinIste() }
        }
        kok.addView(dugme, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(64)).apply {
            topMargin = dp(24)
        })

        durum = yazi("", 15f, Color.parseColor("#9AA0AA"))
        kok.addView(durum)
        kok.addView(yazi("Not: Bazı uygulamalar (ör. Netflix) sesinin kaydedilmesine izin vermez; " +
                "onların sesi TV'ye gitmez.", 12f, Color.parseColor("#6B7280")))

        setContentView(ScrollView(this).apply {
            setBackgroundColor(Color.parseColor("#14161C"))
            addView(kok)
        })
    }

    override fun onResume() {
        super.onResume()
        ana.post(tazele)
    }

    override fun onPause() {
        super.onPause()
        ana.removeCallbacks(tazele)
    }

    private val tazele = object : Runnable {
        override fun run() {
            val ipler = Ag.adresler()
            adres.text = if (ipler.isEmpty()) "Wi-Fi'ye bağlan" else ipler.take(2).joinToString("\n") {
                "http://$it:${YansitmaServisi.PORT}"
            }
            if (YansitmaServisi.aktif) {
                dugme.text = "■  Yansıtmayı durdur"
                val n = YansitmaServisi.sunucu?.izleyici ?: 0
                durum.text = (if (n > 0) "● $n TV bağlı" else "TV bekleniyor…") +
                        "\nSes: ${YansitmaServisi.sesDurum}"
                durum.setTextColor(Color.parseColor(if (n > 0) "#66BB6A" else "#9AA0AA"))
            } else {
                dugme.text = "▶  Yansıtmayı başlat"
                durum.text = if (YansitmaServisi.sesDurum.startsWith("Başlatılamadı")) YansitmaServisi.sesDurum else ""
                durum.setTextColor(Color.parseColor("#9AA0AA"))
            }
            sesKutu.isEnabled = !YansitmaServisi.aktif
            ana.postDelayed(this, 1000)
        }
    }

    private fun izinIste() {
        val gerekli = ArrayList<String>()
        if (YansitmaServisi.sesAcik && checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED)
            gerekli.add(Manifest.permission.RECORD_AUDIO)
        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED)
            gerekli.add(Manifest.permission.POST_NOTIFICATIONS)
        if (gerekli.isEmpty()) yansitmaIste() else requestPermissions(gerekli.toTypedArray(), IZIN_KODU)
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == IZIN_KODU) yansitmaIste()  // ses izni verilmese de görüntü çalışır
    }

    private fun yansitmaIste() {
        val mpm = getSystemService(MediaProjectionManager::class.java)
        @Suppress("DEPRECATION")
        startActivityForResult(mpm.createScreenCaptureIntent(), YANSITMA_KODU)
    }

    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        @Suppress("DEPRECATION")
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode != YANSITMA_KODU) return
        if (resultCode != RESULT_OK || data == null) {
            durum.text = "Ekran kaydı izni verilmedi"
            return
        }
        val i = Intent(this, YansitmaServisi::class.java)
            .setAction(YansitmaServisi.ACT_BASLAT)
            .putExtra("kod", resultCode)
            .putExtra("veri", data)
        startForegroundService(i)
    }

    private fun durdur() {
        stopService(Intent(this, YansitmaServisi::class.java))
    }
}
