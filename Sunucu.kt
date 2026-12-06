package com.bora.ekranyansit

import android.os.Build
import android.util.Base64
import java.io.BufferedOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.security.MessageDigest
import java.util.ArrayDeque
import java.util.concurrent.CopyOnWriteArraySet
import kotlin.concurrent.thread

/**
 * PC sürümüyle aynı protokolü konuşan küçük HTTP + WebSocket sunucusu.
 *   GET /          -> TV sayfası (ortak/tv.html)
 *   GET /ws        -> WebSocket: [1]+JPEG görüntü, [2]+PCM16 ses, metin: {"ses":{...}}
 *   GET /stream    -> MJPEG (sessiz yedek)
 *   GET /kare.jpg  -> tek kare (en uyumlu yedek)
 */
class Sunucu(private val port: Int, private val sayfa: ByteArray) {

    @Volatile var sesBilgi: String = "null"
    @Volatile var sonKare: ByteArray? = null
    @Volatile var sonResimIstek = 0L
    @Volatile var mjpegSayisi = 0
    @Volatile private var calisiyor = false
    @Volatile private var kareNo = 0L

    private val kareKilit = Object()
    private val wsler = CopyOnWriteArraySet<WsIstemci>()
    private var ss: ServerSocket? = null

    val izleyici: Int get() = wsler.size + mjpegSayisi
    val wsSayisi: Int get() = wsler.size

    fun baslat() {
        calisiyor = true
        val s = ServerSocket()
        s.reuseAddress = true
        s.bind(InetSocketAddress(port))
        ss = s
        thread(name = "sunucu", isDaemon = true) {
            while (calisiyor) {
                try {
                    val baglanti = s.accept()
                    thread(isDaemon = true) { isle(baglanti) }
                } catch (e: IOException) {
                    if (!calisiyor) break
                }
            }
        }
    }

    fun durdur() {
        calisiyor = false
        try { ss?.close() } catch (_: Exception) {}
        for (w in wsler) w.kapat()
        wsler.clear()
        synchronized(kareKilit) { kareKilit.notifyAll() }
    }

    fun kareYayinla(jpeg: ByteArray) {
        synchronized(kareKilit) {
            sonKare = jpeg
            kareNo++
            kareKilit.notifyAll()
        }
        for (w in wsler) w.kareKoy(jpeg)
    }

    fun sesYayinla(pcm: ByteArray) {
        for (w in wsler) w.sesKoy(pcm)
    }

    fun sesBilgisiDuyur() {
        val m = sesMesaji()
        for (w in wsler) w.metin(m)
    }

    private fun sesMesaji(): String {
        val ad = (Build.MODEL ?: "Telefon").replace("\"", "").replace("\\", "")
        return "{\"ses\":$sesBilgi,\"ad\":\"$ad\"}"
    }

    // ------------------------------------------------------------------
    private fun satirOku(inp: InputStream): String? {
        val sb = StringBuilder()
        while (sb.length < 8192) {
            val b = inp.read()
            if (b < 0) return null
            if (b == '\n'.code) break
            if (b != '\r'.code) sb.append(b.toChar())
        }
        return sb.toString()
    }

    private fun tamOku(inp: InputStream, n: Int): ByteArray {
        val d = ByteArray(n)
        var o = 0
        while (o < n) {
            val r = inp.read(d, o, n - o)
            if (r < 0) throw IOException("kapandı")
            o += r
        }
        return d
    }

    private fun yanit(out: OutputStream, kod: Int, tur: String, veri: ByteArray) {
        val durum = when (kod) { 200 -> "OK"; 404 -> "Not Found"; else -> "Service Unavailable" }
        val bas = "HTTP/1.0 $kod $durum\r\nContent-Type: $tur\r\nContent-Length: ${veri.size}\r\n" +
                "Cache-Control: no-cache, no-store, must-revalidate\r\nConnection: close\r\n\r\n"
        out.write(bas.toByteArray(Charsets.ISO_8859_1))
        out.write(veri)
        out.flush()
    }

    private fun isle(s: Socket) {
        try {
            s.tcpNoDelay = true
            val inp = s.getInputStream().buffered()
            val out = BufferedOutputStream(s.getOutputStream(), 64 * 1024)
            val istek = satirOku(inp) ?: return
            val basliklar = HashMap<String, String>()
            while (true) {
                val l = satirOku(inp) ?: return
                if (l.isEmpty()) break
                val i = l.indexOf(':')
                if (i > 0) basliklar[l.substring(0, i).trim().lowercase()] = l.substring(i + 1).trim()
            }
            val yol = istek.split(" ").getOrElse(1) { "/" }.substringBefore('?')
            when {
                yol == "/ws" && basliklar["upgrade"]?.lowercase() == "websocket" ->
                    websocket(inp, out, basliklar["sec-websocket-key"] ?: "")
                yol == "/" || yol == "/index.html" -> yanit(out, 200, "text/html; charset=utf-8", sayfa)
                yol == "/stream" -> mjpeg(out)
                yol == "/kare.jpg" -> {
                    sonResimIstek = System.currentTimeMillis()
                    val k = sonKare ?: bekle(3000)
                    if (k == null) yanit(out, 503, "text/plain", "kare yok".toByteArray())
                    else yanit(out, 200, "image/jpeg", k)
                }
                else -> yanit(out, 404, "text/plain", "yok".toByteArray())
            }
        } catch (_: Exception) {
        } finally {
            try { s.close() } catch (_: Exception) {}
        }
    }

    private fun bekle(ms: Long): ByteArray? {
        synchronized(kareKilit) {
            val no = kareNo
            val son = System.currentTimeMillis() + ms
            while (kareNo == no && calisiyor) {
                val kalan = son - System.currentTimeMillis()
                if (kalan <= 0) break
                kareKilit.wait(kalan)
            }
            return sonKare
        }
    }

    private fun mjpeg(out: OutputStream) {
        out.write(("HTTP/1.0 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=kare\r\n" +
                "Cache-Control: no-cache, no-store, must-revalidate\r\nPragma: no-cache\r\n\r\n")
            .toByteArray(Charsets.ISO_8859_1))
        out.flush()
        synchronized(kareKilit) { mjpegSayisi++ }
        try {
            var son = -1L
            while (calisiyor) {
                var k: ByteArray? = null
                synchronized(kareKilit) {
                    if (kareNo == son) kareKilit.wait(2000)
                    if (kareNo != son) {
                        son = kareNo
                        k = sonKare
                    }
                }
                val kare = k ?: continue
                out.write("--kare\r\nContent-Type: image/jpeg\r\nContent-Length: ${kare.size}\r\n\r\n"
                    .toByteArray(Charsets.ISO_8859_1))
                out.write(kare)
                out.write("\r\n".toByteArray())
                out.flush()
            }
        } finally {
            synchronized(kareKilit) { mjpegSayisi-- }
        }
    }

    private fun websocket(inp: InputStream, out: OutputStream, anahtar: String) {
        val kabul = Base64.encodeToString(
            MessageDigest.getInstance("SHA-1")
                .digest((anahtar + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").toByteArray()),
            Base64.NO_WRAP
        )
        out.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n" +
                "Sec-WebSocket-Accept: $kabul\r\n\r\n").toByteArray(Charsets.ISO_8859_1))
        out.flush()
        val ist = WsIstemci(out)
        ist.metin(sesMesaji())
        wsler.add(ist)
        sonKare?.let { ist.kareKoy(it) }
        thread(isDaemon = true) { ist.gondericiDongu() }
        try {
            // TV'den gelen çerçeveler: kapatma ve ping
            while (ist.canli) {
                val b0 = inp.read()
                val b1 = inp.read()
                if (b0 < 0 || b1 < 0) break
                val op = b0 and 0x0F
                var n = (b1 and 0x7F).toLong()
                if (n == 126L) {
                    val d = tamOku(inp, 2)
                    n = (((d[0].toInt() and 0xFF) shl 8) or (d[1].toInt() and 0xFF)).toLong()
                } else if (n == 127L) {
                    val d = tamOku(inp, 8)
                    n = 0
                    for (x in d) n = (n shl 8) or (x.toLong() and 0xFF)
                }
                val maske = if ((b1 and 0x80) != 0) tamOku(inp, 4) else ByteArray(4)
                if (n > 1_000_000) break
                val veri = tamOku(inp, n.toInt())
                for (i in veri.indices) veri[i] = (veri[i].toInt() xor maske[i % 4].toInt()).toByte()
                if (op == 0x8) {
                    try { ist.gonder(0x8, ByteArray(0), -1) } catch (_: Exception) {}
                    break
                }
                if (op == 0x9) ist.gonder(0xA, veri, -1)
            }
        } catch (_: Exception) {
        } finally {
            ist.kapat()
            wsler.remove(ist)
        }
    }

    // ------------------------------------------------------------------
    inner class WsIstemci(private val out: OutputStream) {
        private val kilit = Object()
        private val gonderKilit = Any()
        private var kare: ByteArray? = null
        private val ses = ArrayDeque<ByteArray>()
        @Volatile var canli = true

        fun kareKoy(j: ByteArray) = synchronized(kilit) { kare = j; kilit.notifyAll() }

        fun sesKoy(p: ByteArray) = synchronized(kilit) {
            if (ses.size >= 25) ses.pollFirst()  // en fazla ~0.5 sn ses biriktir
            ses.addLast(p)
            kilit.notifyAll()
        }

        fun kapat() = synchronized(kilit) { canli = false; kilit.notifyAll() }

        fun metin(t: String) {
            try { gonder(0x1, t.toByteArray(Charsets.UTF_8), -1) } catch (_: Exception) { kapat() }
        }

        /** tip >= 0 ise veri başına o tip baytı eklenir (1=görüntü, 2=ses). */
        fun gonder(op: Int, veri: ByteArray, tip: Int) {
            synchronized(gonderKilit) {
                val n = veri.size + (if (tip >= 0) 1 else 0)
                out.write(0x80 or op)
                when {
                    n < 126 -> out.write(n)
                    n < 65536 -> { out.write(126); out.write((n shr 8) and 0xFF); out.write(n and 0xFF) }
                    else -> {
                        out.write(127)
                        for (i in 7 downTo 0) out.write(((n.toLong() shr (8 * i)) and 0xFF).toInt())
                    }
                }
                if (tip >= 0) out.write(tip)
                out.write(veri)
                out.flush()
            }
        }

        fun gondericiDongu() {
            try {
                while (true) {
                    var sesler: List<ByteArray> = emptyList()
                    var k: ByteArray? = null
                    synchronized(kilit) {
                        while (canli && kare == null && ses.isEmpty()) kilit.wait(5000)
                        if (!canli) return
                        sesler = ses.toList()
                        ses.clear()
                        k = kare
                        kare = null
                    }
                    for (p in sesler) gonder(0x2, p, 2)
                    k?.let { gonder(0x2, it, 1) }
                }
            } catch (_: Exception) {
                canli = false
            }
        }
    }
}
