# -*- coding: utf-8 -*-
"""
Ekran Yansıt (PC) — PC ekranını ve sesini aynı Wi-Fi'deki TV'ye yansıtır.

TV'de bir şey kurmaya gerek yok: TV'nin tarayıcısında http://<PC-IP>:8080 aç.
  - Görüntü: ekran yakalanır, JPEG olarak gönderilir
  - Ses:     Windows'ta çalan ses (WASAPI loopback) yakalanır, PCM olarak gönderilir
  - İkisi de tek bir WebSocket bağlantısından akar; eski TV'ler için
    sessiz MJPEG ve tek-resim modları da var.

Gerekenler:  pip install -r requirements.txt
Çalıştırma:  python ekran_yansit.py          (pencereli)
             python ekran_yansit.py --konsol (pencere olmadan)
"""

import argparse
import base64
import collections
import hashlib
import io
import json
import os
import socket
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image, ImageDraw

try:
    import mss
except ImportError:
    mss = None

try:
    import pyaudiowpatch as pyaudio  # Windows'ta çalan sesi yakalamak için
except ImportError:
    pyaudio = None

IS_WINDOWS = sys.platform.startswith("win")
SURUM = "2.0"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# --------------------------------------------------------------------------
# Windows: yüksek DPI'da tam çözünürlük + imleç konumu
# --------------------------------------------------------------------------
if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    def imlec_konumu():
        pt = wintypes.POINT()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return pt.x, pt.y
        return None
else:
    def imlec_konumu():
        return None


def tv_sayfasi():
    """ortak/tv.html dosyasını bulur (normal çalışmada ve .exe içinde)."""
    adaylar = []
    if hasattr(sys, "_MEIPASS"):
        adaylar.append(os.path.join(sys._MEIPASS, "ortak", "tv.html"))
    burasi = os.path.dirname(os.path.abspath(__file__))
    adaylar += [os.path.join(burasi, "..", "ortak", "tv.html"),
                os.path.join(burasi, "ortak", "tv.html"),
                os.path.join(burasi, "tv.html")]
    for y in adaylar:
        if os.path.exists(y):
            with open(y, "rb") as f:
                return f.read()
    return b"<h1>tv.html bulunamadi</h1>"


# --------------------------------------------------------------------------
# Ayarlar
# --------------------------------------------------------------------------
class Ayarlar:
    def __init__(self, fps=24, kalite=70, genislik=1280, monitor=1, imlec=True, ses=True):
        self.fps = fps
        self.kalite = kalite
        self.genislik = genislik  # 0 = orijinal
        self.monitor = monitor    # 0 = tüm ekranlar, 1 = ana ekran
        self.imlec = imlec
        self.ses = ses
        self.duraklat = False
        self.kilit = threading.Lock()

    def sozluk(self):
        return {"fps": self.fps, "kalite": self.kalite, "genislik": self.genislik,
                "monitor": self.monitor, "imlec": self.imlec, "ses": self.ses,
                "duraklat": self.duraklat}

    def guncelle(self, d):
        with self.kilit:
            if "fps" in d:
                self.fps = max(1, min(60, int(d["fps"])))
            if "kalite" in d:
                self.kalite = max(10, min(95, int(d["kalite"])))
            if "genislik" in d:
                g = int(d["genislik"])
                self.genislik = 0 if g <= 0 else max(320, min(3840, g))
            if "monitor" in d:
                self.monitor = max(0, int(d["monitor"]))
            for k in ("imlec", "ses", "duraklat"):
                if k in d:
                    setattr(self, k, bool(d[k]))


# --------------------------------------------------------------------------
# WebSocket istemcisi (sunucudan TV'ye). Yavaş TV'de görüntü karesi atlanır,
# ses kuyruğu en fazla ~0.5 sn tutulur ki gecikme birikmesin.
# --------------------------------------------------------------------------
def ws_cerceve(opcode, veri):
    n = len(veri)
    b0 = 0x80 | opcode
    if n < 126:
        bas = struct.pack("!BB", b0, n)
    elif n < 65536:
        bas = struct.pack("!BBH", b0, 126, n)
    else:
        bas = struct.pack("!BBQ", b0, 127, n)
    return bas + veri


class WsIstemci:
    def __init__(self, sock):
        self.sock = sock
        self.gonder_kilit = threading.Lock()
        self.kosul = threading.Condition()
        self.kare = None
        self.ses = collections.deque(maxlen=25)
        self.canli = True

    def gonder(self, opcode, veri):
        with self.gonder_kilit:
            self.sock.sendall(ws_cerceve(opcode, veri))

    def kare_koy(self, jpeg):
        with self.kosul:
            self.kare = jpeg
            self.kosul.notify()

    def ses_koy(self, pcm):
        with self.kosul:
            self.ses.append(pcm)
            self.kosul.notify()

    def kapat(self):
        with self.kosul:
            self.canli = False
            self.kosul.notify()

    def gonderici(self):
        try:
            while True:
                with self.kosul:
                    self.kosul.wait_for(lambda: not self.canli or self.kare is not None or self.ses,
                                        timeout=5)
                    if not self.canli:
                        return
                    sesler = list(self.ses)
                    self.ses.clear()
                    kare, self.kare = self.kare, None
                for p in sesler:
                    self.gonder(0x2, b"\x02" + p)
                if kare is not None:
                    self.gonder(0x2, b"\x01" + kare)
        except OSError:
            self.canli = False

    def okuyucu(self, rfile):
        """TV'den gelen çerçeveleri okur: kapatma ve ping için."""
        try:
            while self.canli:
                bas = rfile.read(2)
                if len(bas) < 2:
                    break
                op = bas[0] & 0x0F
                n = bas[1] & 0x7F
                maskeli = bas[1] & 0x80
                if n == 126:
                    n = struct.unpack("!H", rfile.read(2))[0]
                elif n == 127:
                    n = struct.unpack("!Q", rfile.read(8))[0]
                maske = rfile.read(4) if maskeli else b"\0\0\0\0"
                veri = bytearray(rfile.read(n))
                for i in range(len(veri)):
                    veri[i] ^= maske[i % 4]
                if op == 0x8:
                    try:
                        self.gonder(0x8, b"")
                    except OSError:
                        pass
                    break
                if op == 0x9:
                    self.gonder(0xA, bytes(veri))
        except (OSError, struct.error):
            pass
        self.kapat()


# --------------------------------------------------------------------------
# Ekran yakalama
# --------------------------------------------------------------------------
def imlec_ciz(img, x, y, olcek):
    s = max(1.0, olcek)
    ok = [(0, 0), (0, 17), (4, 13), (7, 20), (10, 19), (7, 12), (12, 12)]
    ImageDraw.Draw(img).polygon([(x + px * s, y + py * s) for px, py in ok],
                                fill=(255, 255, 255), outline=(0, 0, 0))


class Yakalayici:
    def __init__(self):
        self._sct = None

    def monitorler(self):
        if mss:
            with mss.mss() as s:
                return s.monitors
        return [{"left": 0, "top": 0, "width": 0, "height": 0}]

    def yakala(self, monitor_no):
        if mss:
            if self._sct is None:
                self._sct = mss.mss()
            mons = self._sct.monitors
            if monitor_no >= len(mons):
                monitor_no = 1 if len(mons) > 1 else 0
            m = mons[monitor_no]
            raw = self._sct.grab(m)
            return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX"), m["left"], m["top"]
        from PIL import ImageGrab
        return ImageGrab.grab(all_screens=(monitor_no == 0)).convert("RGB"), 0, 0


class Yayinci:
    """Görüntü ve ses kaynaklarını tüm izleyicilere dağıtır."""

    def __init__(self, ayarlar):
        self.ayarlar = ayarlar
        self.kosul = threading.Condition()
        self.kare = None
        self.kare_no = 0
        self.mjpeg_izleyici = 0
        self.ws_istemciler = set()
        self.ws_kilit = threading.Lock()
        self.son_istek = 0.0
        self.olculen_fps = 0.0
        self.ses_bilgi = None       # {"hz":48000,"kanal":2} ya da None
        self.ses_durum = "kapalı"
        self.calisiyor = True
        threading.Thread(target=self._goruntu_dongu, daemon=True).start()
        threading.Thread(target=self._ses_dongu, daemon=True).start()

    # --- izleyiciler ---
    @property
    def izleyici(self):
        return self.mjpeg_izleyici + len(self.ws_istemciler)

    def mjpeg_ekle(self, n):
        with self.kosul:
            self.mjpeg_izleyici += n

    def ws_ekle(self, ist):
        with self.ws_kilit:
            self.ws_istemciler.add(ist)

    def ws_cikar(self, ist):
        with self.ws_kilit:
            self.ws_istemciler.discard(ist)

    def _wsler(self):
        with self.ws_kilit:
            return list(self.ws_istemciler)

    def ses_mesaji(self):
        bilgi = self.ses_bilgi if self.ayarlar.ses else None
        return json.dumps({"ses": bilgi, "ad": socket.gethostname()}).encode("utf-8")

    def ses_bilgisini_duyur(self):
        for w in self._wsler():
            try:
                w.gonder(0x1, self.ses_mesaji())
            except OSError:
                pass

    # --- görüntü ---
    def _goruntu_dongu(self):
        yak = Yakalayici()
        sayac, t0 = 0, time.time()
        while self.calisiyor:
            a = self.ayarlar
            aktif = self.izleyici > 0 or (time.time() - self.son_istek) < 3
            if not aktif or a.duraklat:
                time.sleep(0.1)
                continue
            bas = time.time()
            try:
                img, ox, oy = yak.yakala(a.monitor)
                w, h = img.size
                olcek = 1.0
                if a.genislik and w > a.genislik:
                    olcek = a.genislik / w
                    img = img.resize((a.genislik, int(h * olcek)), Image.BILINEAR)
                if a.imlec:
                    p = imlec_konumu()
                    if p:
                        cx, cy = (p[0] - ox) * olcek, (p[1] - oy) * olcek
                        if 0 <= cx < img.width and 0 <= cy < img.height:
                            imlec_ciz(img, cx, cy, olcek * 1.2)
                buf = io.BytesIO()
                img.save(buf, "JPEG", quality=a.kalite)
                jpeg = buf.getvalue()
                with self.kosul:
                    self.kare = jpeg
                    self.kare_no += 1
                    self.kosul.notify_all()
                for wsi in self._wsler():
                    wsi.kare_koy(jpeg)
            except Exception as e:
                print("Yakalama hatası:", e)
                time.sleep(0.5)
            sayac += 1
            if time.time() - t0 >= 1:
                self.olculen_fps = sayac / (time.time() - t0)
                sayac, t0 = 0, time.time()
            bekle = 1.0 / a.fps - (time.time() - bas)
            if bekle > 0:
                time.sleep(bekle)

    def sonraki_kare(self, son_no, zaman_asimi=2.0):
        with self.kosul:
            self.kosul.wait_for(lambda: self.kare_no != son_no, timeout=zaman_asimi)
            return self.kare, self.kare_no

    # --- ses (Windows WASAPI loopback) ---
    def _ses_dongu(self):
        if pyaudio is None:
            self.ses_durum = "yok (pyaudiowpatch kurulu değil)" if IS_WINDOWS else "yok (sadece Windows)"
            return
        pa = None
        while self.calisiyor:
            if not self.ayarlar.ses or not self.ws_istemciler or self.ayarlar.duraklat:
                self.ses_durum = "kapalı" if not self.ayarlar.ses else "hazır"
                time.sleep(0.2)
                continue
            akis = None
            try:
                if pa is None:
                    pa = pyaudio.PyAudio()
                cihaz = pa.get_default_wasapi_loopback()
                hz = int(cihaz["defaultSampleRate"])
                kanal = max(1, int(cihaz["maxInputChannels"]))
                parca = hz // 50  # 20 ms
                akis = pa.open(format=pyaudio.paInt16, channels=kanal, rate=hz,
                               input=True, input_device_index=cihaz["index"],
                               frames_per_buffer=parca)
                self.ses_bilgi = {"hz": hz, "kanal": kanal}
                self.ses_durum = "açık: " + cihaz["name"].replace(" [Loopback]", "")
                self.ses_bilgisini_duyur()
                while (self.calisiyor and self.ayarlar.ses and self.ws_istemciler
                       and not self.ayarlar.duraklat):
                    pcm = akis.read(parca, exception_on_overflow=False)
                    for wsi in self._wsler():
                        wsi.ses_koy(pcm)
            except Exception as e:
                self.ses_durum = "hata: " + str(e)[:60]
                print("Ses hatası:", e)
                try:
                    if pa:
                        pa.terminate()
                except Exception:
                    pass
                pa = None
                time.sleep(2)
            finally:
                if akis is not None:
                    try:
                        akis.stop_stream()
                        akis.close()
                    except Exception:
                        pass


# --------------------------------------------------------------------------
# HTTP + WebSocket sunucusu
# --------------------------------------------------------------------------
def handler_olustur(yayinci):
    sayfa = tv_sayfasi()

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *a):
            pass

        def _gonder(self, kod, tur, veri):
            self.send_response(kod)
            self.send_header("Content-Type", tur)
            self.send_header("Content-Length", str(len(veri)))
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.end_headers()
            self.wfile.write(veri)

        def do_GET(self):
            yol = self.path.split("?")[0]
            if yol == "/ws" and "websocket" in self.headers.get("Upgrade", "").lower():
                self._websocket()
            elif yol in ("/", "/index.html"):
                self._gonder(200, "text/html; charset=utf-8", sayfa)
            elif yol == "/stream":
                self._mjpeg()
            elif yol == "/kare.jpg":
                yayinci.son_istek = time.time()
                kare, _ = yayinci.sonraki_kare(yayinci.kare_no if yayinci.kare is None else -1, 3)
                if kare is None:
                    self._gonder(503, "text/plain", b"kare yok")
                else:
                    self._gonder(200, "image/jpeg", kare)
            elif yol == "/durum":
                d = yayinci.ayarlar.sozluk()
                d.update(izleyici=yayinci.izleyici, fps_olculen=round(yayinci.olculen_fps, 1),
                         ses_durum=yayinci.ses_durum)
                self._gonder(200, "application/json", json.dumps(d).encode())
            else:
                self._gonder(404, "text/plain", b"yok")

        def _websocket(self):
            anahtar = self.headers.get("Sec-WebSocket-Key", "")
            kabul = base64.b64encode(hashlib.sha1((anahtar + WS_GUID).encode()).digest())
            self.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                             b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + kabul + b"\r\n\r\n")
            self.wfile.flush()
            sock = self.connection
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            ist = WsIstemci(sock)
            try:
                ist.gonder(0x1, yayinci.ses_mesaji())
            except OSError:
                return
            yayinci.ws_ekle(ist)
            if yayinci.kare is not None:
                ist.kare_koy(yayinci.kare)
            threading.Thread(target=ist.gonderici, daemon=True).start()
            try:
                ist.okuyucu(self.rfile)
            finally:
                ist.kapat()
                yayinci.ws_cikar(ist)
            self.close_connection = True

        def _mjpeg(self):
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=kare")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.end_headers()
            yayinci.mjpeg_ekle(1)
            son = -1
            try:
                while True:
                    kare, yeni = yayinci.sonraki_kare(son)
                    if kare is None or yeni == son:
                        continue
                    son = yeni
                    self.wfile.write(b"--kare\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                     + str(len(kare)).encode() + b"\r\n\r\n" + kare + b"\r\n")
                    self.wfile.flush()
            except OSError:
                pass
            finally:
                yayinci.mjpeg_ekle(-1)
    return H


def yerel_ipler():
    ipler = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ipler.append(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not ip.startswith("127.") and ip not in ipler:
                ipler.append(ip)
    except Exception:
        pass
    return ipler or ["127.0.0.1"]


def sunucu_baslat(port, ayarlar):
    yayinci = Yayinci(ayarlar)
    srv = ThreadingHTTPServer(("0.0.0.0", port), handler_olustur(yayinci))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, yayinci


# --------------------------------------------------------------------------
# Pencere
# --------------------------------------------------------------------------
def pencere(port, ayarlar):
    import tkinter as tk
    from tkinter import ttk

    srv, yayinci = sunucu_baslat(port, ayarlar)
    ipler = yerel_ipler()
    ARKA, YAZI, SOLUK = "#14161c", "#e8e8e8", "#9aa0aa"

    kok = tk.Tk()
    kok.title("Ekran Yansıt " + SURUM)
    kok.geometry("540x560")
    kok.resizable(False, False)
    kok.configure(bg=ARKA)
    st = ttk.Style()
    try:
        st.theme_use("clam")
    except Exception:
        pass
    st.configure(".", background=ARKA, foreground=YAZI, font=("Segoe UI", 10))
    st.configure("TCheckbutton", background=ARKA, foreground=YAZI)
    st.configure("TButton", padding=6)

    tk.Label(kok, text="TV'nin tarayıcısında şu adresi aç:", bg=ARKA, fg=SOLUK,
             font=("Segoe UI", 11)).pack(pady=(18, 4))
    for ip in ipler[:3]:
        tk.Label(kok, text=f"http://{ip}:{port}", bg=ARKA, fg="#4fc3f7",
                 font=("Segoe UI", 22, "bold")).pack()
    tk.Label(kok, text="PC ve TV aynı Wi-Fi'de olmalı · Sesi açmak için TV'de OK'ye bas",
             bg=ARKA, fg="#6b7280", font=("Segoe UI", 9)).pack(pady=(2, 12))

    c = ttk.Frame(kok)
    c.pack(fill="x", padx=28)

    mons = Yakalayici().monitorler()
    sec = ["Tüm ekranlar"] + [f"Ekran {i}  ({m['width']}x{m['height']})" for i, m in enumerate(mons) if i > 0]
    ttk.Label(c, text="Ekran").grid(row=0, column=0, sticky="w", pady=4)
    ekran_var = tk.StringVar(value=sec[min(ayarlar.monitor, len(sec) - 1)])
    cb = ttk.Combobox(c, values=sec, textvariable=ekran_var, state="readonly", width=30)
    cb.grid(row=0, column=1, sticky="w")
    cb.bind("<<ComboboxSelected>>", lambda e: ayarlar.guncelle({"monitor": sec.index(ekran_var.get())}))

    coz = {"720p (akıcı)": 1280, "900p": 1600, "1080p (net)": 1920, "Orijinal": 0}
    ttk.Label(c, text="Çözünürlük").grid(row=1, column=0, sticky="w", pady=4)
    coz_var = tk.StringVar(value=next((k for k, v in coz.items() if v == ayarlar.genislik), "720p (akıcı)"))
    cb2 = ttk.Combobox(c, values=list(coz), textvariable=coz_var, state="readonly", width=30)
    cb2.grid(row=1, column=1, sticky="w")
    cb2.bind("<<ComboboxSelected>>", lambda e: ayarlar.guncelle({"genislik": coz[coz_var.get()]}))

    def kaydirici(satir, ad, deger, alt, ust, anahtar):
        ttk.Label(c, text=ad).grid(row=satir, column=0, sticky="w", pady=4)
        etiket = ttk.Label(c, text=str(deger), width=4)
        etiket.grid(row=satir, column=2, sticky="w")

        def degisti(v):
            v = int(float(v))
            etiket.config(text=str(v))
            ayarlar.guncelle({anahtar: v})
        ttk.Scale(c, from_=alt, to=ust, value=deger, length=220, command=degisti).grid(
            row=satir, column=1, sticky="w")

    kaydirici(2, "Görüntü kalitesi", ayarlar.kalite, 20, 95, "kalite")
    kaydirici(3, "Kare hızı (FPS)", ayarlar.fps, 5, 30, "fps")

    ses_var = tk.BooleanVar(value=ayarlar.ses)

    def ses_degisti():
        ayarlar.guncelle({"ses": ses_var.get()})
        yayinci.ses_bilgisini_duyur()
    ttk.Checkbutton(c, text="Sesi de TV'ye aktar", variable=ses_var, command=ses_degisti).grid(
        row=4, column=0, columnspan=2, sticky="w", pady=(8, 2))
    imlec_var = tk.BooleanVar(value=ayarlar.imlec)
    ttk.Checkbutton(c, text="Fare imlecini göster", variable=imlec_var,
                    command=lambda: ayarlar.guncelle({"imlec": imlec_var.get()})).grid(
        row=5, column=0, columnspan=2, sticky="w", pady=2)

    durum = tk.Label(kok, text="", bg=ARKA, fg=SOLUK, font=("Segoe UI", 10))
    durum.pack(pady=(12, 0))
    ses_lbl = tk.Label(kok, text="", bg=ARKA, fg=SOLUK, font=("Segoe UI", 9))
    ses_lbl.pack(pady=(2, 8))

    def duraklat():
        ayarlar.guncelle({"duraklat": not ayarlar.duraklat})
        btn.config(text="▶  Devam et" if ayarlar.duraklat else "⏸  Duraklat")
    btn = ttk.Button(kok, text="⏸  Duraklat", command=duraklat)
    btn.pack()

    def tazele():
        if ayarlar.duraklat:
            t, renk = "Duraklatıldı", SOLUK
        elif yayinci.izleyici:
            t, renk = f"● {yayinci.izleyici} TV bağlı  —  {yayinci.olculen_fps:.0f} FPS", "#66bb6a"
        else:
            t, renk = "TV bekleniyor…", SOLUK
        durum.config(text=t, fg=renk)
        ses_lbl.config(text="Ses: " + yayinci.ses_durum)
        kok.after(500, tazele)
    tazele()

    def kapat():
        yayinci.calisiyor = False
        srv.shutdown()
        kok.destroy()
    kok.protocol("WM_DELETE_WINDOW", kapat)
    kok.mainloop()


def konsol(port, ayarlar):
    srv, yayinci = sunucu_baslat(port, ayarlar)
    print(f"Ekran Yansıt {SURUM} çalışıyor. TV'nin tarayıcısında şu adresi aç:")
    for ip in yerel_ipler():
        print(f"   http://{ip}:{port}")
    print("Kapatmak için Ctrl+C")
    try:
        while True:
            time.sleep(2)
            print(f"  izleyici: {yayinci.izleyici}  fps: {yayinci.olculen_fps:.1f}  ses: {yayinci.ses_durum}   ",
                  end="\r")
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="PC ekranını ve sesini Wi-Fi üzerinden TV'ye yansıtır.")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--fps", type=int, default=24)
    p.add_argument("--kalite", type=int, default=70)
    p.add_argument("--genislik", type=int, default=1280, help="0 = orijinal çözünürlük")
    p.add_argument("--monitor", type=int, default=1, help="1 = ana ekran, 0 = tüm ekranlar")
    p.add_argument("--sessiz", action="store_true", help="Sesi aktarma")
    p.add_argument("--konsol", action="store_true", help="Pencere açmadan çalış")
    a = p.parse_args()
    ay = Ayarlar(a.fps, a.kalite, a.genislik, a.monitor, ses=not a.sessiz)
    if a.konsol:
        konsol(a.port, ay)
    else:
        try:
            pencere(a.port, ay)
        except ImportError:
            konsol(a.port, ay)
