# -*- coding: utf-8 -*-
"""
Ekran Yansıt 3.0 (PC) — PC ekranını ve sesini aynı Wi-Fi'deki TV'ye yansıtır.

TV'de bir şey kurmaya gerek yok: TV'nin tarayıcısında http://<PC-IP>:8080 aç.

Hızlı mod (varsayılan):
    ffmpeg ekranı Masaüstü Çoğaltma (ddagrab) ile yakalar, ekran kartının
    donanım kodlayıcısıyla (NVIDIA NVENC / Intel QSV / AMD AMF, yoksa x264)
    H.264'e sıkıştırır, sesi AAC olarak ekler. Parçalı MP4 WebSocket'ten
    TV'ye gider, TV tarayıcısı Media Source Extensions ile oynatır. 4K'ya kadar.
Uyumlu mod (yedek):
    Video çözemeyen eski TV'ler için JPEG kareler + PCM ses.

Gerekenler:  pip install -r requirements.txt   +  ffmpeg.exe (programın yanında)
"""

import argparse
import array
import base64
import collections
import hashlib
import io
import json
import os
import queue
import shutil
import socket
import struct
import subprocess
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
SURUM = "3.0"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
PENCERESIZ = 0x08000000 if IS_WINDOWS else 0  # ffmpeg için konsol penceresi açma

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


def program_klasoru():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def ffmpeg_bul():
    for y in (os.path.join(program_klasoru(), "ffmpeg.exe"),
              os.path.join(program_klasoru(), "ffmpeg", "bin", "ffmpeg.exe"),
              os.path.join(program_klasoru(), "ffmpeg")):
        if os.path.isfile(y):
            return y
    return shutil.which("ffmpeg")


def tv_sayfasi():
    adaylar = []
    if hasattr(sys, "_MEIPASS"):
        adaylar.append(os.path.join(sys._MEIPASS, "ortak", "tv.html"))
    k = program_klasoru()
    adaylar += [os.path.join(k, "..", "ortak", "tv.html"), os.path.join(k, "ortak", "tv.html"),
                os.path.join(k, "tv.html")]
    for y in adaylar:
        if os.path.exists(y):
            with open(y, "rb") as f:
                return f.read()
    return b"<h1>tv.html bulunamadi</h1>"


# ==========================================================================
# Ayarlar
# ==========================================================================
COZUNURLUKLER = [("720p", 1280), ("1080p", 1920), ("1440p", 2560), ("4K", 3840), ("Orijinal", 0)]
KALITELER = ["Düşük", "Orta", "Yüksek", "En yüksek"]
# Mbit/s, 60 FPS için. 30 FPS'de %70'i kullanılır.
BIT_HIZI = {1280: (3, 5, 8, 12), 1920: (6, 10, 15, 22), 2560: (10, 16, 24, 32),
            3840: (16, 25, 35, 50)}


class Ayarlar:
    def __init__(self):
        self.genislik = 1920
        self.fps = 60
        self.kalite = 2
        self.monitor = 1
        self.ses = True
        self.ses_kaydir = 0     # ms; + ise ses geç gelir
        self.pc_sustur = True   # yansıtırken PC hoparlörünü sustur, ses sadece TV'den
        self.duraklat = False
        self.kilit = threading.Lock()

    def bit_hizi(self, kaynak_genislik=1920):
        g = self.genislik or kaynak_genislik
        anahtar = min(BIT_HIZI, key=lambda k: abs(k - g))
        mbps = BIT_HIZI[anahtar][self.kalite]
        if self.fps <= 30:
            mbps *= 0.7
        return int(mbps * 1_000_000)

    def video_imzasi(self):
        return (self.genislik, self.fps, self.kalite, self.monitor, self.ses_kaydir)

    def guncelle(self, **d):
        with self.kilit:
            for k, v in d.items():
                setattr(self, k, v)


# ==========================================================================
# WebSocket
# ==========================================================================
def ws_cerceve(opcode, veri):
    n = len(veri)
    b0 = 0x80 | opcode
    if n < 126:
        return struct.pack("!BB", b0, n) + veri
    if n < 65536:
        return struct.pack("!BBH", b0, 126, n) + veri
    return struct.pack("!BBQ", b0, 127, n) + veri


VIDEO_TAMPON_SINIRI = 12 * 1024 * 1024  # TV bu kadar geride kalırsa atla, canlıya dön


class WsIstemci:
    """Mesaj tipleri (ilk bayt): 1=JPEG, 2=PCM16 ses, 3=MP4 başlangıç, 4=MP4 parça."""

    def __init__(self, sock, mod):
        self.sock = sock
        self.mod = mod
        self.gonder_kilit = threading.Lock()
        self.kosul = threading.Condition()
        self.kare = None
        self.ses = collections.deque(maxlen=25)
        self.init = None
        self.video = collections.deque()
        self.video_bayt = 0
        self.kf_bekle = True
        self.canli = True
        self.gonderilen = 0

    def gonder(self, opcode, veri):
        with self.gonder_kilit:
            self.sock.sendall(ws_cerceve(opcode, veri))
        self.gonderilen += len(veri)

    def metin(self, d):
        try:
            self.gonder(0x1, json.dumps(d).encode("utf-8"))
        except OSError:
            self.kapat()

    def kare_koy(self, jpeg):
        with self.kosul:
            self.kare = jpeg
            self.kosul.notify()

    def ses_koy(self, pcm):
        with self.kosul:
            self.ses.append(pcm)
            self.kosul.notify()

    def video_baslat(self, init, gop):
        with self.kosul:
            self.init = init
            self.video.clear()
            self.video.extend(gop)
            self.video_bayt = sum(len(f) for f in gop)
            self.kf_bekle = not gop
            self.kosul.notify()

    def video_parca(self, parca, kf):
        with self.kosul:
            if self.kf_bekle and not kf:
                return
            if self.video_bayt > VIDEO_TAMPON_SINIRI:
                # TV/Wi-Fi yetişemiyor: biriken her şeyi at, sonraki anahtar kareden devam
                self.video.clear()
                self.video_bayt = 0
                self.kf_bekle = True
                if not kf:
                    return
            self.kf_bekle = False
            self.video.append(parca)
            self.video_bayt += len(parca)
            self.kosul.notify()

    def kapat(self):
        with self.kosul:
            self.canli = False
            self.kosul.notify()

    def gonderici(self):
        try:
            while True:
                with self.kosul:
                    self.kosul.wait_for(lambda: not self.canli or self.kare is not None or self.ses
                                        or self.video or self.init is not None, timeout=5)
                    if not self.canli:
                        return
                    init, self.init = self.init, None
                    videolar = list(self.video)
                    self.video.clear()
                    self.video_bayt = 0
                    sesler = list(self.ses)
                    self.ses.clear()
                    kare, self.kare = self.kare, None
                if init is not None:
                    self.gonder(0x2, b"\x03" + init)
                for v in videolar:
                    self.gonder(0x2, b"\x04" + v)
                for p in sesler:
                    self.gonder(0x2, b"\x02" + p)
                if kare is not None:
                    self.gonder(0x2, b"\x01" + kare)
        except OSError:
            self.canli = False

    def okuyucu(self, rfile):
        try:
            while self.canli:
                bas = rfile.read(2)
                if len(bas) < 2:
                    break
                op, n, maskeli = bas[0] & 0x0F, bas[1] & 0x7F, bas[1] & 0x80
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


# ==========================================================================
# Ses: Windows'ta çalan sesi (WASAPI loopback) yakalar. Ses yokken bile
# gerçek zamanda sessizlik üretir ki video kodlayıcı hiç beklemesin.
# ==========================================================================
class SesKaynagi(threading.Thread):
    def __init__(self, yayinci):
        super().__init__(daemon=True)
        self.y = yayinci
        self.hz = 48000
        self.kanal = 2
        self.durum = "bekliyor"
        self.cihaz_adi = ""
        self.calisiyor = True
        self.son_sesli = 0.0    # yakalanan seste en son gerçek ses duyulan an
        self.dinleyiciler = []  # fonksiyon(pcm_bytes)
        self.bicim_degisti = threading.Event()

    def dagit(self, pcm):
        for f in list(self.dinleyiciler):
            try:
                f(pcm)
            except Exception:
                pass

    def run(self):
        pa = None
        while self.calisiyor:
            if not self.y.izleyici_var():
                self.durum = "bekliyor"
                time.sleep(0.2)
                continue
            akis = None
            try:
                if pyaudio is not None and self.y.ayarlar.ses:
                    if pa is None:
                        pa = pyaudio.PyAudio()
                    cihaz = pa.get_default_wasapi_loopback()
                    hz, kanal = int(cihaz["defaultSampleRate"]), max(1, int(cihaz["maxInputChannels"]))
                    akis = pa.open(format=pyaudio.paInt16, channels=kanal, rate=hz, input=True,
                                   input_device_index=cihaz["index"], frames_per_buffer=hz // 100)
                    self.cihaz_adi = cihaz["name"].replace(" [Loopback]", "")
                    self.durum = "açık · " + self.cihaz_adi
                else:
                    hz, kanal = 48000, 2
                    if not self.y.ayarlar.ses:
                        self.durum = "kapalı"
                    else:
                        self.durum = "yok (pyaudiowpatch kurulu değil)" if IS_WINDOWS else "yok (sadece Windows)"
                if (hz, kanal) != (self.hz, self.kanal):
                    self.hz, self.kanal = hz, kanal
                    self.bicim_degisti.set()
                self.y.ses_bilgisini_duyur()
                self._dongu(akis, hz, kanal)
            except Exception as e:
                self.durum = "hata: " + str(e)[:70]
                try:
                    if pa:
                        pa.terminate()
                except Exception:
                    pass
                pa = None
                # Ses aygıtı sorunluyken bile sessizlik akmaya devam etsin (görüntü durmasın)
                self._dongu(None, self.hz, self.kanal, sure=3)
            finally:
                if akis is not None:
                    try:
                        akis.stop_stream()
                        akis.close()
                    except Exception:
                        pass

    def _dongu(self, akis, hz, kanal, sure=None):
        ornek_bayt = 2 * kanal
        t0 = time.perf_counter()
        uretilen = 0
        ses_acik = self.y.ayarlar.ses
        while self.calisiyor and self.y.izleyici_var() and self.y.ayarlar.ses == ses_acik:
            if sure and time.perf_counter() - t0 > sure:
                return
            if akis is not None:
                mevcut = akis.get_read_available()
                if mevcut > 0:
                    pcm = akis.read(mevcut, exception_on_overflow=False)
                    ornekler = array.array("h", pcm[:len(pcm) // 2 * 2])
                    if ornekler and max(max(ornekler), -min(ornekler)) > 300:
                        self.son_sesli = time.time()
                    self.dagit(pcm)
                    uretilen += len(pcm) // ornek_bayt
            beklenen = int((time.perf_counter() - t0) * hz)
            if uretilen < beklenen - hz // 25:          # 40 ms'den fazla geride: sessizlik ekle
                eksik = beklenen - uretilen
                self.dagit(bytes(eksik * ornek_bayt))
                uretilen += eksik
            elif uretilen > beklenen + hz // 4:         # saat kayması
                t0 = time.perf_counter() - uretilen / hz
            time.sleep(0.01)


# ==========================================================================
# MP4 kutu (box) yardımcıları
# ==========================================================================
def kutular(b, bas=0, son=None):
    i, son = bas, (len(b) if son is None else son)
    while i + 8 <= son:
        boy = int.from_bytes(b[i:i + 4], "big")
        tip = bytes(b[i + 4:i + 8])
        h = 8
        if boy == 1:
            boy, h = int.from_bytes(b[i + 8:i + 16], "big"), 16
        elif boy == 0:
            boy = son - i
        if boy < h:
            return
        yield tip, i + h, i + boy
        i += boy


def video_iz_no(init):
    for tip, s, e in kutular(init):
        if tip != b"moov":
            continue
        for t2, s2, e2 in kutular(init, s, e):
            if t2 != b"trak":
                continue
            iz, video = None, False
            for t3, s3, e3 in kutular(init, s2, e2):
                if t3 == b"tkhd":
                    iz = int.from_bytes(init[s3 + (20 if init[s3] == 1 else 12):][:4], "big")
                elif t3 == b"mdia":
                    for t4, s4, e4 in kutular(init, s3, e3):
                        if t4 == b"hdlr" and init[s4 + 8:s4 + 12] == b"vide":
                            video = True
            if video:
                return iz
    return 1


def anahtar_kare_mi(moof, iz):
    try:
        for tip, s, e in kutular(moof):
            if tip != b"moof":
                continue
            for t2, s2, e2 in kutular(moof, s, e):
                if t2 != b"traf":
                    continue
                varsayilan, bu_iz = None, None
                for t3, s3, e3 in kutular(moof, s2, e2):
                    if t3 == b"tfhd":
                        f = int.from_bytes(moof[s3 + 1:s3 + 4], "big")
                        bu_iz = int.from_bytes(moof[s3 + 4:s3 + 8], "big")
                        o = s3 + 8 + (8 if f & 1 else 0) + (4 if f & 2 else 0) + (4 if f & 8 else 0) + (4 if f & 0x10 else 0)
                        if f & 0x20:
                            varsayilan = int.from_bytes(moof[o:o + 4], "big")
                    elif t3 == b"trun" and bu_iz == iz:
                        f = int.from_bytes(moof[s3 + 1:s3 + 4], "big")
                        o = s3 + 8 + (4 if f & 1 else 0)
                        if f & 4:
                            bayrak = int.from_bytes(moof[o:o + 4], "big")
                        elif f & 0x400:
                            o2 = o + (4 if f & 0x100 else 0) + (4 if f & 0x200 else 0)
                            bayrak = int.from_bytes(moof[o2:o2 + 4], "big")
                        elif varsayilan is not None:
                            bayrak = varsayilan
                        else:
                            return True
                        return not (bayrak & 0x10000)
    except Exception:
        pass
    return True


# ==========================================================================
# Hızlı mod: ffmpeg ile H.264 + AAC, parçalı MP4
# ==========================================================================
KODLAYICI_ADI = {"h264_nvenc": "NVIDIA (NVENC)", "h264_qsv": "Intel (Quick Sync)",
                 "h264_amf": "AMD (AMF)", "libx264": "İşlemci (x264)"}


class VideoKodlayici(threading.Thread):
    def __init__(self, yayinci, test_kaynak=False):
        super().__init__(daemon=True)
        self.y = yayinci
        self.ffmpeg = ffmpeg_bul()
        self.test_kaynak = test_kaynak
        self.proc = None
        self.imza = None
        self.calisan = None            # (kodlayıcı, yol) — çalıştığı bilinen
        self.bozuklar = set()
        self.init = None
        self.gop = []
        self.iz = 1
        self.kilit = threading.Lock()
        self.ses_kuyruk = None
        self.durum = "hazır" if self.ffmpeg else "ffmpeg bulunamadı (uyumlu mod kullanılacak)"
        self.cozunurluk = ""
        self.son_hata = ""
        self.bos_since = None
        self.basarisiz = None          # tüm adaylar bu ayarlarla denendi ve olmadı
        self.calisiyor = True
        self.bayt_sayac = 0
        self.mbps = 0.0
        self.init_olay = threading.Event()

    @property
    def kullanilabilir(self):
        return bool(self.ffmpeg)

    # ---------- komut ----------
    def kaynak_boyutu(self):
        if self.test_kaynak:
            return 3840, 2160
        try:
            if mss:
                with mss.mss() as s:
                    mons = s.monitors
                    m = mons[self.y.ayarlar.monitor] if self.y.ayarlar.monitor < len(mons) else mons[1]
                    return m["width"], m["height"]
        except Exception:
            pass
        return 1920, 1080

    def adaylar(self, olcek_var):
        liste = []
        if self.test_kaynak:
            return [("libx264", "test")]
        if IS_WINDOWS:
            for kod in ("h264_nvenc", "h264_qsv", "h264_amf"):
                if not olcek_var:
                    liste.append((kod, "gpu"))
                liste.append((kod, "dda"))
            liste += [("libx264", "dda"), ("libx264", "gdi")]
        else:
            liste.append(("libx264", "x11"))
        if self.calisan in liste:
            liste.remove(self.calisan)
            liste.insert(0, self.calisan)
        return [a for a in liste if a not in self.bozuklar]

    def komut(self, aday, hedef_w, kw, kh, ses_hz, ses_kanal):
        kod, yol = aday
        a = self.y.ayarlar
        fps = a.fps
        mon = a.monitor
        olcek = f"scale=w=min({hedef_w}\\,iw):h=-2:flags=bicubic" if hedef_w else None
        sw_bicim = "yuv420p" if kod == "libx264" else "nv12"
        k = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostats", "-fflags", "nobuffer"]

        if yol == "test":
            k += ["-re", "-f", "lavfi", "-i", f"testsrc2=size={kw}x{kh}:rate={fps}"]
            vf = ",".join(filter(None, [olcek, f"format={sw_bicim}"]))
        elif yol == "gdi" or (yol == "dda" and mon == 0):
            k += ["-f", "gdigrab", "-framerate", str(fps), "-draw_mouse", "1"]
            if mon > 0 and mss:
                with mss.mss() as s:
                    m = s.monitors[min(mon, len(s.monitors) - 1)]
                k += ["-offset_x", str(m["left"]), "-offset_y", str(m["top"]),
                      "-video_size", f"{m['width']}x{m['height']}"]
            k += ["-i", "desktop"]
            vf = ",".join(filter(None, [olcek, f"format={sw_bicim}"]))
        elif yol == "x11":
            k += ["-f", "x11grab", "-framerate", str(fps), "-i", os.environ.get("DISPLAY", ":0")]
            vf = ",".join(filter(None, [olcek, f"format={sw_bicim}"]))
        else:
            k += ["-f", "lavfi", "-i", f"ddagrab=output_idx={max(0, mon - 1)}:framerate={fps}:draw_mouse=1"]
            if yol == "gpu":
                # Görüntü ekran kartından hiç çıkmadan kodlanır (en hızlısı)
                vf = "hwmap=derive_device=qsv,format=qsv" if kod == "h264_qsv" else None
            else:
                vf = ",".join(filter(None, ["hwdownload", "format=bgra", olcek, f"format={sw_bicim}"]))

        if a.ses_kaydir:
            k += ["-itsoffset", f"{a.ses_kaydir / 1000:.3f}"]
        k += ["-thread_queue_size", "1024", "-f", "s16le", "-ar", str(ses_hz), "-ac", str(ses_kanal),
              "-i", "pipe:0", "-map", "0:v", "-map", "1:a"]
        if vf:
            k += ["-vf", vf]

        bit = a.bit_hizi(kw)
        k += ["-c:v", kod, "-b:v", str(bit), "-maxrate", str(bit), "-bufsize", str(bit // 2),
              "-g", str(fps), "-bf", "0"]
        if kod == "h264_nvenc":
            k += ["-preset", "p2", "-tune", "ull", "-rc", "cbr", "-zerolatency", "1", "-delay", "0",
                  "-profile:v", "high"]
        elif kod == "h264_qsv":
            k += ["-preset", "veryfast", "-look_ahead", "0", "-async_depth", "1", "-profile:v", "high"]
        elif kod == "h264_amf":
            k += ["-usage", "ultralowlatency", "-quality", "speed", "-profile:v", "high"]
        else:
            k += ["-preset", "ultrafast", "-tune", "zerolatency", "-profile:v", "high"]
        k += ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
              "-af", "aresample=async=1000",
              "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof",
              "-frag_duration", "50000", "-flush_packets", "1", "pipe:1"]
        return k

    # ---------- çalıştırma ----------
    def run(self):
        threading.Thread(target=self._olcum, daemon=True).start()
        if not self.ffmpeg:
            return
        while self.calisiyor:
            a = self.y.ayarlar
            istek = self.y.video_izleyici() > 0 and not a.duraklat
            if not istek:
                if self.proc and (a.duraklat or (self.bos_since and time.time() - self.bos_since > 8)):
                    self.durdur()
                    self.durum = "duraklatıldı" if a.duraklat else "hazır"
                if self.bos_since is None:
                    self.bos_since = time.time()
                time.sleep(0.2)
                continue
            self.bos_since = None
            ses = self.y.ses
            imza = a.video_imzasi() + (ses.hz, ses.kanal)
            olu = self.proc is not None and self.proc.poll() is not None
            if self.proc is None and imza == self.basarisiz:
                time.sleep(0.5)
                continue
            if self.proc is None or imza != self.imza or olu or ses.bicim_degisti.is_set():
                ses.bicim_degisti.clear()
                if olu and self.calisan:
                    self.son_hata = self._hata_oku(self.proc)
                self.baslat(imza)
            time.sleep(0.2)

    def _hata_oku(self, p):
        try:
            return (p.stderr.read() or b"").decode("utf-8", "replace").strip().splitlines()[-1][:160]
        except Exception:
            return ""

    def durdur(self):
        p, self.proc = self.proc, None
        with self.kilit:
            self.ses_kuyruk = None
        if p:
            try:
                p.stdin.close()
            except Exception:
                pass
            try:
                p.kill()
            except Exception:
                pass

    def baslat(self, imza):
        self.durdur()
        self.imza = imza
        self.basarisiz = None
        kw, kh = self.kaynak_boyutu()
        hedef = self.y.ayarlar.genislik
        olcek_var = bool(hedef) and hedef < kw
        if not self.adaylar(olcek_var):
            self.bozuklar.clear()
        for aday in self.adaylar(olcek_var):
            self.durum = f"başlatılıyor · {KODLAYICI_ADI[aday[0]]}"
            if self._dene(aday, hedef if olcek_var else 0, kw, kh):
                self.calisan = aday
                w = min(hedef, kw) if olcek_var else kw
                self.cozunurluk = f"{w}x{int(kh * w / kw) // 2 * 2}"
                self.durum = f"açık · {KODLAYICI_ADI[aday[0]]}" + (" · ekran kartında" if aday[1] == "gpu" else "")
                return
            self.bozuklar.add(aday)
        self.basarisiz = imza
        self.durum = "video kodlanamadı → uyumlu mod" + (f" ({self.son_hata})" if self.son_hata else "")
        self.y.video_basarisiz()

    def _dene(self, aday, hedef, kw, kh):
        ses = self.y.ses
        try:
            p = subprocess.Popen(self.komut(aday, hedef, kw, kh, ses.hz, ses.kanal),
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 bufsize=0, creationflags=PENCERESIZ)
        except OSError as e:
            self.son_hata = str(e)
            return False
        self.init_olay.clear()
        kuyruk = queue.Queue(maxsize=200)
        with self.kilit:
            self.ses_kuyruk = kuyruk
        self.proc = p
        threading.Thread(target=self._ses_yazici, args=(p, kuyruk), daemon=True).start()
        threading.Thread(target=self._okuyucu, args=(p,), daemon=True).start()
        if self.init_olay.wait(6) and p.poll() is None:
            return True
        self.son_hata = self._hata_oku(p) if p.poll() is not None else "zaman aşımı"
        self.durdur()
        return False

    def ses_yaz(self, pcm):
        k = self.ses_kuyruk
        if k is not None:
            try:
                k.put_nowait(pcm)
            except queue.Full:
                pass

    def _ses_yazici(self, p, kuyruk):
        try:
            while p.poll() is None:
                try:
                    pcm = kuyruk.get(timeout=1)
                except queue.Empty:
                    continue
                p.stdin.write(pcm)
        except (OSError, ValueError):
            pass

    def _oku(self, f, n):
        b = bytearray()
        while len(b) < n:
            c = f.read(n - len(b))
            if not c:
                raise EOFError
            b += c
        return bytes(b)

    def _okuyucu(self, p):
        f = p.stdout
        init = b""
        moof = None
        try:
            while True:
                bas = self._oku(f, 8)
                boy = int.from_bytes(bas[:4], "big")
                tip = bas[4:8]
                if boy == 1:
                    ek = self._oku(f, 8)
                    bas += ek
                    boy = int.from_bytes(ek, "big")
                govde = self._oku(f, boy - len(bas))
                kutu = bas + govde
                if tip in (b"ftyp", b"moov"):
                    init += kutu
                    if tip == b"moov":
                        if p is not self.proc:
                            return
                        self.init = init
                        self.iz = video_iz_no(init)
                        self.gop = []
                        self.y.video_init_yayinla(init)
                        self.init_olay.set()
                elif tip == b"moof":
                    moof = kutu
                elif tip == b"mdat" and moof is not None:
                    if p is not self.proc:
                        return
                    parca = moof + kutu
                    kf = anahtar_kare_mi(moof, self.iz)
                    if kf:
                        self.gop = []
                    self.gop.append(parca)
                    self.bayt_sayac += len(parca)
                    self.y.video_parca_yayinla(parca, kf)
                    moof = None
        except (EOFError, OSError, ValueError):
            pass

    def _olcum(self):
        while self.calisiyor:
            time.sleep(1)
            self.mbps = self.bayt_sayac * 8 / 1_000_000
            self.bayt_sayac = 0


# ==========================================================================
# Uyumlu mod: JPEG kareler
# ==========================================================================
def imlec_ciz(img, x, y, olcek):
    s = max(1.0, olcek)
    ok = [(0, 0), (0, 17), (4, 13), (7, 20), (10, 19), (7, 12), (12, 12)]
    ImageDraw.Draw(img).polygon([(x + px * s, y + py * s) for px, py in ok],
                                fill=(255, 255, 255), outline=(0, 0, 0))


class JpegYayini(threading.Thread):
    def __init__(self, yayinci, test_kaynak=False):
        super().__init__(daemon=True)
        self.y = yayinci
        self.test_kaynak = test_kaynak
        self.kosul = threading.Condition()
        self.kare = None
        self.kare_no = 0
        self.son_istek = 0.0
        self.calisiyor = True

    def _yakala(self, sct):
        if self.test_kaynak:
            return Image.new("RGB", (1920, 1080), (int(time.time() * 90) % 255, 80, 160)), 0, 0
        a = self.y.ayarlar
        if sct is not None:
            mons = sct.monitors
            m = mons[a.monitor] if a.monitor < len(mons) else mons[1 if len(mons) > 1 else 0]
            raw = sct.grab(m)
            return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX"), m["left"], m["top"]
        from PIL import ImageGrab
        return ImageGrab.grab(all_screens=(a.monitor == 0)).convert("RGB"), 0, 0

    def run(self):
        sct = mss.mss() if (mss and not self.test_kaynak) else None
        while self.calisiyor:
            a = self.y.ayarlar
            aktif = self.y.jpeg_izleyici() > 0 or (time.time() - self.son_istek) < 3
            if not aktif or a.duraklat:
                time.sleep(0.1)
                continue
            bas = time.time()
            try:
                img, ox, oy = self._yakala(sct)
                hedef = min(a.genislik or 1920, 1920)   # JPEG'de 1080p üstü anlamsız
                olcek = 1.0
                if img.width > hedef:
                    olcek = hedef / img.width
                    img = img.resize((hedef, int(img.height * olcek)), Image.BILINEAR)
                p = imlec_konumu()
                if p:
                    cx, cy = (p[0] - ox) * olcek, (p[1] - oy) * olcek
                    if 0 <= cx < img.width and 0 <= cy < img.height:
                        imlec_ciz(img, cx, cy, olcek * 1.2)
                buf = io.BytesIO()
                img.save(buf, "JPEG", quality=(55, 65, 75, 85)[a.kalite])
                jpeg = buf.getvalue()
                with self.kosul:
                    self.kare = jpeg
                    self.kare_no += 1
                    self.kosul.notify_all()
                self.y.jpeg_kare_yayinla(jpeg)
            except Exception as e:
                print("Yakalama hatası:", e)
                time.sleep(0.5)
            bekle = 1.0 / min(a.fps, 30) - (time.time() - bas)
            if bekle > 0:
                time.sleep(bekle)

    def sonraki_kare(self, son_no, zaman_asimi=2.0):
        with self.kosul:
            self.kosul.wait_for(lambda: self.kare_no != son_no, timeout=zaman_asimi)
            return self.kare, self.kare_no


# ==========================================================================
# PC hoparlörü: yansıtma sırasında susturur, bitince eski haline getirir.
# Susturunca TV'ye giden ses de kesiliyorsa (bazı ses sürücüleri) kendiliğinden geri açar.
# ==========================================================================
class HoparlorKontrol(threading.Thread):
    def __init__(self, yayinci):
        super().__init__(daemon=True)
        self.y = yayinci
        self.calisiyor = True
        self.uygulandi = False
        self.ise_yaramiyor = False
        self.vol = None
        self.meter = None
        self.eski_mute = 0
        self.mute_zaman = 0.0
        self.onceden_sesli = False
        self.durum = "yalnızca Windows" if not IS_WINDOWS else "açık"

    def _arayuzler(self):
        from ctypes import POINTER, cast
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume, IAudioMeterInformation
        dev = AudioUtilities.GetSpeakers()
        ham = getattr(dev, "_dev", dev)   # yeni pycaw sürümleri cihazı sarmalıyor

        def al(iface):
            return cast(ham.Activate(iface._iid_, CLSCTX_ALL, None), POINTER(iface))
        vol = getattr(dev, "EndpointVolume", None) or al(IAudioEndpointVolume)
        try:
            meter = al(IAudioMeterInformation)
        except Exception:
            meter = None
        return vol, meter

    def _sustur(self):
        try:
            self.vol, self.meter = self._arayuzler()
            self.eski_mute = int(self.vol.GetMute())
            self.vol.SetMute(1, None)
        except Exception as e:
            self.vol = None
            self.durum = "susturulamadı (" + str(e)[:50] + ")"
            self.ise_yaramiyor = True
            return
        self.uygulandi = True
        self.mute_zaman = time.time()
        self.onceden_sesli = time.time() - self.y.ses.son_sesli < 0.6
        self.durum = "susturuldu · ses sadece TV'de"

    def geri_al(self):
        if self.uygulandi and self.vol is not None:
            try:
                self.vol.SetMute(self.eski_mute, None)
            except Exception:
                pass
        self.uygulandi = False
        self.vol = None
        if not self.ise_yaramiyor:
            self.durum = "açık"

    def _kontrol(self):
        simdi = time.time()
        ses = self.y.ses
        sesli_sonra = ses.son_sesli > self.mute_zaman + 0.2
        bozuk = False
        if self.onceden_sesli and not sesli_sonra and simdi - self.mute_zaman > 2.0:
            bozuk = True                       # müzik çalıyordu, susturunca TV'ye giden ses de kesildi
        elif self.meter is not None and simdi - max(ses.son_sesli, self.mute_zaman) > 2.5:
            try:
                if self.meter.GetPeakValue() > 0.02:
                    bozuk = True               # hoparlörde ses var ama yakalanan ses sessiz
            except Exception:
                pass
        if bozuk:
            self.ise_yaramiyor = True
            self.geri_al()
            self.durum = ("bu PC'de susturunca TV sesi de kesiliyor, hoparlör açık bırakıldı "
                          "(çözüm için README: VB-CABLE)")

    def run(self):
        if not IS_WINDOWS or pyaudio is None:
            return
        try:
            import comtypes
            comtypes.CoInitialize()
        except Exception:
            self.durum = "kullanılamıyor (pycaw kurulu değil)"
            return
        while self.calisiyor:
            a = self.y.ayarlar
            istek = (a.pc_sustur and a.ses and not a.duraklat and self.y.izleyici_var()
                     and not self.ise_yaramiyor)
            if istek and not self.uygulandi:
                self._sustur()
            elif not istek and self.uygulandi:
                self.geri_al()
            elif self.uygulandi:
                self._kontrol()
            if not a.pc_sustur and not self.uygulandi and not self.ise_yaramiyor:
                self.durum = "açık (susturma kapalı)"
            time.sleep(0.3)
        self.geri_al()


# ==========================================================================
# Yayıncı: hepsini birbirine bağlar
# ==========================================================================
class Yayinci:
    def __init__(self, ayarlar, test_kaynak=False):
        self.ayarlar = ayarlar
        self.istemciler = set()
        self.kilit = threading.Lock()
        self.mjpeg = 0
        self.ses = SesKaynagi(self)
        self.video = VideoKodlayici(self, test_kaynak)
        self.jpeg = JpegYayini(self, test_kaynak)
        self.hoparlor = HoparlorKontrol(self)
        self.ses.dinleyiciler.append(self.video.ses_yaz)
        self.ses.dinleyiciler.append(self._jpeg_ses)
        for t in (self.ses, self.video, self.jpeg, self.hoparlor):
            t.start()

    def _liste(self, mod=None):
        with self.kilit:
            return [i for i in self.istemciler if mod is None or i.mod == mod]

    def video_izleyici(self):
        return len(self._liste("video"))

    def jpeg_izleyici(self):
        return len(self._liste("jpeg")) + self.mjpeg

    def izleyici(self):
        return len(self._liste()) + self.mjpeg

    def izleyici_var(self):
        return self.izleyici() > 0

    def ekle(self, ist):
        with self.kilit:
            self.istemciler.add(ist)

    def cikar(self, ist):
        with self.kilit:
            self.istemciler.discard(ist)

    def ses_mesaji(self):
        ses = {"hz": self.ses.hz, "kanal": self.ses.kanal} if self.ayarlar.ses else None
        return {"ses": ses, "ad": socket.gethostname()}

    def ses_bilgisini_duyur(self):
        m = self.ses_mesaji()
        for i in self._liste("jpeg"):
            i.metin(m)

    def _jpeg_ses(self, pcm):
        if self.ayarlar.ses:
            for i in self._liste("jpeg"):
                i.ses_koy(pcm)

    def jpeg_kare_yayinla(self, jpeg):
        for i in self._liste("jpeg"):
            i.kare_koy(jpeg)

    def video_init_yayinla(self, init):
        for i in self._liste("video"):
            i.video_baslat(init, [])

    def video_parca_yayinla(self, parca, kf):
        for i in self._liste("video"):
            i.video_parca(parca, kf)

    def video_basarisiz(self):
        for i in self._liste("video"):
            i.metin({"mod": "jpeg"})   # TV uyumlu moda geçsin

    def yeni_istemci(self, ist):
        if ist.mod == "video":
            if not self.video.kullanilabilir or (self.video.durum.startswith("video kodlanamadı")):
                ist.mod = "jpeg"
                ist.metin({"mod": "jpeg"})
            else:
                ist.metin({"mod": "video", "ad": socket.gethostname()})
                v = self.video
                if v.init and v.proc and v.proc.poll() is None:
                    ist.video_baslat(v.init, list(v.gop))
        if ist.mod == "jpeg":
            ist.metin(dict(self.ses_mesaji(), mod="jpeg"))
            if self.jpeg.kare is not None:
                ist.kare_koy(self.jpeg.kare)
        self.ekle(ist)

    def durdur(self):
        for t in (self.ses, self.video, self.jpeg, self.hoparlor):
            t.calisiyor = False
        self.video.durdur()
        if self.hoparlor.is_alive():
            self.hoparlor.join(2)   # PC hoparlörünü eski haline getirsin


# ==========================================================================
# HTTP + WebSocket sunucusu
# ==========================================================================
def handler_olustur(y):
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
            yol, _, sorgu = self.path.partition("?")
            if yol == "/ws" and "websocket" in self.headers.get("Upgrade", "").lower():
                self._websocket("video" if "mod=video" in sorgu else "jpeg")
            elif yol in ("/", "/index.html"):
                self._gonder(200, "text/html; charset=utf-8", sayfa)
            elif yol == "/stream":
                self._mjpeg()
            elif yol == "/kare.jpg":
                y.jpeg.son_istek = time.time()
                kare, _ = y.jpeg.sonraki_kare(y.jpeg.kare_no if y.jpeg.kare is None else -1, 3)
                if kare is None:
                    self._gonder(503, "text/plain", b"kare yok")
                else:
                    self._gonder(200, "image/jpeg", kare)
            elif yol == "/durum":
                d = {"izleyici": y.izleyici(), "video": y.video.durum, "ses": y.ses.durum,
                     "mbps": round(y.video.mbps, 1), "cozunurluk": y.video.cozunurluk}
                self._gonder(200, "application/json", json.dumps(d).encode())
            else:
                self._gonder(404, "text/plain", b"yok")

        def _websocket(self, mod):
            anahtar = self.headers.get("Sec-WebSocket-Key", "")
            kabul = base64.b64encode(hashlib.sha1((anahtar + WS_GUID).encode()).digest())
            self.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                             b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + kabul + b"\r\n\r\n")
            self.wfile.flush()
            sock = self.connection
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
            except OSError:
                pass
            ist = WsIstemci(sock, mod)
            y.yeni_istemci(ist)
            threading.Thread(target=ist.gonderici, daemon=True).start()
            try:
                ist.okuyucu(self.rfile)
            finally:
                ist.kapat()
                y.cikar(ist)
            self.close_connection = True

        def _mjpeg(self):
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=kare")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.end_headers()
            with y.kilit:
                y.mjpeg += 1
            son = -1
            try:
                while True:
                    kare, yeni = y.jpeg.sonraki_kare(son)
                    if kare is None or yeni == son:
                        continue
                    son = yeni
                    self.wfile.write(b"--kare\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                     + str(len(kare)).encode() + b"\r\n\r\n" + kare + b"\r\n")
                    self.wfile.flush()
            except OSError:
                pass
            finally:
                with y.kilit:
                    y.mjpeg -= 1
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


def sunucu_baslat(port, ayarlar, test_kaynak=False):
    y = Yayinci(ayarlar, test_kaynak)
    srv = ThreadingHTTPServer(("0.0.0.0", port), handler_olustur(y))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, y


# ==========================================================================
# Arayüz
# ==========================================================================
R = {"arka": "#0f1115", "kart": "#181b22", "cizgi": "#262a33", "yazi": "#eef0f3",
     "soluk": "#8b93a1", "vurgu": "#3b82f6", "vurgu2": "#60a5fa", "yesil": "#22c55e",
     "sari": "#eab308", "kirmizi": "#ef4444", "dugme": "#232733"}


def pencere(port, ayarlar, test_kaynak=False):
    import tkinter as tk
    from tkinter import ttk

    srv, y = sunucu_baslat(port, ayarlar, test_kaynak)
    ipler = yerel_ipler()

    kok = tk.Tk()
    kok.title(f"Ekran Yansıt {SURUM}")
    kok.configure(bg=R["arka"])
    kok.resizable(False, False)
    try:
        kok.tk.call("tk", "scaling", kok.winfo_fpixels("1i") / 72.0)
    except Exception:
        pass
    olc = kok.winfo_fpixels("1i") / 96.0

    def px(n):
        return int(n * olc)

    YAZI = "Segoe UI" if IS_WINDOWS else "DejaVu Sans"

    def F(boy, kalin=False):
        return (YAZI, boy, "bold") if kalin else (YAZI, boy)

    def kart(ust, baslik=None):
        dis = tk.Frame(ust, bg=R["kart"], highlightbackground=R["cizgi"], highlightthickness=1)
        dis.pack(fill="x", padx=px(20), pady=(0, px(14)))
        ic = tk.Frame(dis, bg=R["kart"])
        ic.pack(fill="x", padx=px(18), pady=px(14))
        if baslik:
            tk.Label(ic, text=baslik.upper(), bg=R["kart"], fg=R["soluk"], font=F(9, True)).pack(anchor="w")
        return ic

    def satir(ust, etiket):
        f = tk.Frame(ust, bg=R["kart"])
        f.pack(fill="x", pady=(px(10), 0))
        tk.Label(f, text=etiket, bg=R["kart"], fg=R["yazi"], font=F(11), width=12, anchor="w").pack(side="left")
        return f

    def secici(ust, secenekler, deger, degisince):
        """Yan yana düğmelerden oluşan seçim (segment)."""
        f = tk.Frame(ust, bg=R["kart"])
        f.pack(side="left")
        var = tk.StringVar(value=str(deger))
        for ad, v in secenekler:
            tk.Radiobutton(f, text=ad, value=str(v), variable=var, indicatoron=False,
                           command=lambda: degisince(var.get()), font=F(10), width=8,
                           bg=R["dugme"], fg=R["yazi"], selectcolor=R["vurgu"],
                           activebackground=R["cizgi"], activeforeground=R["yazi"],
                           bd=0, relief="flat", padx=px(4), pady=px(6), cursor="hand2",
                           highlightthickness=0).pack(side="left", padx=(0, px(4)))
        return var

    # ---- başlık
    ust = tk.Frame(kok, bg=R["arka"])
    ust.pack(fill="x", padx=px(20), pady=(px(18), px(14)))
    tk.Label(ust, text="Ekran Yansıt", bg=R["arka"], fg=R["yazi"], font=F(18, True)).pack(side="left")
    tk.Label(ust, text=f"  PC → TV · aynı Wi-Fi · v{SURUM}", bg=R["arka"], fg=R["soluk"],
             font=F(10)).pack(side="left", pady=(px(6), 0))

    # ---- adres
    k1 = kart(kok, "TV'nin tarayıcısında aç")
    adres = f"http://{ipler[0]}:{port}"
    af = tk.Frame(k1, bg=R["kart"])
    af.pack(fill="x", pady=(px(6), 0))
    tk.Label(af, text=adres, bg=R["kart"], fg=R["vurgu2"], font=F(24, True)).pack(side="left")

    def kopyala():
        kok.clipboard_clear()
        kok.clipboard_append(adres)
        kbtn.config(text="Kopyalandı ✓")
        kok.after(1500, lambda: kbtn.config(text="Kopyala"))
    kbtn = tk.Button(af, text="Kopyala", command=kopyala, font=F(10), bg=R["dugme"], fg=R["yazi"],
                     activebackground=R["cizgi"], activeforeground=R["yazi"], bd=0, padx=px(12),
                     pady=px(6), cursor="hand2")
    kbtn.pack(side="right")
    alt = "Sesi açmak ve tam ekran için TV kumandasında OK'ye bas."
    if len(ipler) > 1:
        alt += "  Diğer adresler: " + ", ".join(ipler[1:3])
    tk.Label(k1, text=alt, bg=R["kart"], fg=R["soluk"], font=F(9), wraplength=px(520),
             justify="left").pack(anchor="w", pady=(px(6), 0))

    # ---- durum
    k2 = kart(kok, "Durum")
    df = tk.Frame(k2, bg=R["kart"])
    df.pack(fill="x", pady=(px(6), 0))
    nokta = tk.Label(df, text="●", bg=R["kart"], fg=R["soluk"], font=F(16))
    nokta.pack(side="left")
    durum = tk.Label(df, text="", bg=R["kart"], fg=R["yazi"], font=F(14, True))
    durum.pack(side="left", padx=(px(6), 0))
    bilgi = tk.Frame(k2, bg=R["kart"])
    bilgi.pack(fill="x", pady=(px(8), 0))
    bilgi_etiket = {}
    for i, ad in enumerate(("Mod", "Görüntü", "Aktarım", "Ses", "PC hoparlörü")):
        tk.Label(bilgi, text=ad, bg=R["kart"], fg=R["soluk"], font=F(10), anchor="w").grid(
            row=i, column=0, sticky="w", pady=px(1))
        e = tk.Label(bilgi, text="—", bg=R["kart"], fg=R["yazi"], font=F(10), anchor="w",
                     wraplength=px(430), justify="left")
        e.grid(row=i, column=1, sticky="w", padx=(px(14), 0), pady=px(1))
        bilgi_etiket[ad] = e

    # ---- görüntü ayarları
    k3 = kart(kok, "Görüntü")
    secici(satir(k3, "Çözünürlük"), COZUNURLUKLER, ayarlar.genislik,
           lambda v: ayarlar.guncelle(genislik=int(v)))
    secici(satir(k3, "Kare hızı"), [("30 FPS", 30), ("60 FPS", 60)], ayarlar.fps,
           lambda v: ayarlar.guncelle(fps=int(v)))
    secici(satir(k3, "Kalite"), [(k, i) for i, k in enumerate(KALITELER)], ayarlar.kalite,
           lambda v: ayarlar.guncelle(kalite=int(v)))
    mons = []
    try:
        if mss:
            with mss.mss() as s:
                mons = s.monitors
    except Exception:
        pass
    if len(mons) > 2:
        secici(satir(k3, "Ekran"), [("Tümü", 0)] + [(f"Ekran {i}", i) for i in range(1, len(mons))],
               ayarlar.monitor, lambda v: ayarlar.guncelle(monitor=int(v)))
    tk.Label(k3, text="Görüntü takılıyorsa önce Kalite'yi, sonra Çözünürlük'ü düşür.",
             bg=R["kart"], fg=R["soluk"], font=F(9)).pack(anchor="w", pady=(px(10), 0))

    # ---- ses ayarları
    k4 = kart(kok, "Ses")
    sr = satir(k4, "TV'ye aktar")
    secici(sr, [("Açık", 1), ("Kapalı", 0)], int(ayarlar.ses), lambda v: ayarlar.guncelle(ses=v == "1"))
    hs = satir(k4, "PC hoparlörü")

    def hoparlor_sec(v):
        ayarlar.guncelle(pc_sustur=v == "1")
        if v == "1":
            y.hoparlor.ise_yaramiyor = False   # kullanıcı yeniden denemek istedi
    secici(hs, [("Sustur", 1), ("Açık kalsın", 0)], int(ayarlar.pc_sustur), hoparlor_sec)
    sk = satir(k4, "Senkron")
    kaydir_lbl = tk.Label(sk, text="", bg=R["kart"], fg=R["yazi"], font=F(10), width=16)

    def kaydir(d):
        yeni = max(-1000, min(1000, ayarlar.ses_kaydir + d))
        ayarlar.guncelle(ses_kaydir=yeni)
        kaydir_yaz()

    def kaydir_yaz():
        v = ayarlar.ses_kaydir
        kaydir_lbl.config(text="tam senkron" if v == 0 else (f"ses {v} ms geç" if v > 0 else f"ses {-v} ms erken"))
    for t, d in (("◀ 50 ms", -50),):
        tk.Button(sk, text=t, command=lambda d=d: kaydir(d), font=F(10), bg=R["dugme"], fg=R["yazi"],
                  bd=0, padx=px(10), pady=px(5), activebackground=R["cizgi"], cursor="hand2").pack(side="left")
    kaydir_lbl.pack(side="left")
    tk.Button(sk, text="50 ms ▶", command=lambda: kaydir(50), font=F(10), bg=R["dugme"], fg=R["yazi"],
              bd=0, padx=px(10), pady=px(5), activebackground=R["cizgi"], cursor="hand2").pack(side="left")
    kaydir_yaz()
    tk.Label(k4, text="Sustur: yansıtırken ses sadece TV'den çıkar, bitince PC sesi geri gelir.\n"
                      "Ses görüntüden önce geliyorsa ▶, sonra geliyorsa ◀ düğmesine bas.",
             justify="left",
             bg=R["kart"], fg=R["soluk"], font=F(9)).pack(anchor="w", pady=(px(10), 0))

    # ---- alt düğme
    alt_f = tk.Frame(kok, bg=R["arka"])
    alt_f.pack(fill="x", padx=px(20), pady=(0, px(18)))

    def duraklat():
        ayarlar.guncelle(duraklat=not ayarlar.duraklat)
        dbtn.config(text="▶  Devam et" if ayarlar.duraklat else "⏸  Duraklat",
                    bg=R["vurgu"] if ayarlar.duraklat else R["dugme"])
    dbtn = tk.Button(alt_f, text="⏸  Duraklat", command=duraklat, font=F(11, True), bg=R["dugme"],
                     fg=R["yazi"], activebackground=R["cizgi"], activeforeground=R["yazi"], bd=0,
                     pady=px(10), cursor="hand2")
    dbtn.pack(fill="x")

    def tazele():
        n = y.izleyici()
        nv, nj = y.video_izleyici(), y.jpeg_izleyici()
        if ayarlar.duraklat:
            durum.config(text="Duraklatıldı"); nokta.config(fg=R["sari"])
        elif n:
            durum.config(text=f"Yayında · {n} TV bağlı"); nokta.config(fg=R["yesil"])
        else:
            durum.config(text="TV bekleniyor…"); nokta.config(fg=R["soluk"])
        if nv:
            mod = "Hızlı (H.264 video)"
            if nj:
                mod += f" + {nj} uyumlu"
        elif nj:
            mod = "Uyumlu (JPEG) — TV video çözemedi"
        else:
            mod = "Hızlı (H.264 video)" if y.video.kullanilabilir else "Uyumlu (ffmpeg bulunamadı)"
        bilgi_etiket["Mod"].config(text=mod)
        bilgi_etiket["Görüntü"].config(
            text=(f"{y.video.cozunurluk} · {ayarlar.fps} FPS · {y.video.durum}" if nv else y.video.durum))
        bilgi_etiket["Aktarım"].config(
            text=(f"{y.video.mbps:.1f} Mbit/s (hedef {ayarlar.bit_hizi() / 1e6:.0f})" if nv else "—"))
        bilgi_etiket["Ses"].config(text=y.ses.durum)
        h = y.hoparlor
        bilgi_etiket["PC hoparlörü"].config(text=h.durum, fg=R["sari"] if h.ise_yaramiyor else R["yazi"])
        kok.after(700, tazele)
    tazele()

    def kapat():
        y.durdur()
        srv.shutdown()
        kok.destroy()
    kok.protocol("WM_DELETE_WINDOW", kapat)
    kok.mainloop()


def konsol(port, ayarlar, test_kaynak=False):
    srv, y = sunucu_baslat(port, ayarlar, test_kaynak)
    print(f"Ekran Yansıt {SURUM} çalışıyor. TV'nin tarayıcısında şu adresi aç:")
    for ip in yerel_ipler():
        print(f"   http://{ip}:{port}")
    print("Kapatmak için Ctrl+C")
    try:
        while True:
            time.sleep(2)
            print(f"  TV: {y.izleyici()}  video: {y.video.durum}  {y.video.mbps:.1f} Mbit/s  ses: {y.ses.durum}   ",
                  end="\r")
    except KeyboardInterrupt:
        y.durdur()
        srv.shutdown()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="PC ekranını ve sesini Wi-Fi üzerinden TV'ye yansıtır.")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--konsol", action="store_true", help="Pencere açmadan çalış")
    p.add_argument("--test-kaynak", action="store_true", help=argparse.SUPPRESS)
    a = p.parse_args()
    ay = Ayarlar()
    if a.konsol:
        konsol(a.port, ay, a.test_kaynak)
    else:
        try:
            pencere(a.port, ay, a.test_kaynak)
        except ImportError:
            konsol(a.port, ay, a.test_kaynak)
