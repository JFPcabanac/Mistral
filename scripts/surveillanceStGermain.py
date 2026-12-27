#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Serveur de surveillance : caméras USB détectées automatiquement, localhost.
- Détection auto des /dev/videoX fonctionnels au démarrage.
- Tâche de fond (10 s) qui scrute /dev/video* : ajoute/retire les caméras
  du parc connu, nettoie le cache et déclenche un rafraîchissement de la page.
- Page HTML intégrée, rafraîchissement automatique toutes les 60 s ou sur demande.
- Capture à la demande, avec cache de 60 s par caméra (évite de marteler les USB).
- Bouton Reset machine pour reboot propre.
- Reboot automatique quotidien à 3h30.
- Lancement :  python3 surveillance.py   (puis http://localhost:8000)
- Dépendance :  pip3 install opencv-python   (ou opencv-python-headless sur serveur)
"""

import glob
import json
import math
import os
import re
import sys
import time
import threading
import subprocess
from array import array
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import cv2

HOST = "0.0.0.0"
PORT = 8000
REFRESH_S = 60
SCAN_S = 10              # période de scrutation du parc de caméras
WIDTH, HEIGHT = 640, 480
REBOOT_HOUR = 3
REBOOT_MINUTE = 30
AUDIO_RATE = 8000
AUDIO_CHUNK_S = 1
AUDIO_TONE_HZ = 1000
AUDIO_MIN_RMS = 100
AUDIO_TONE_RATIO = 0.20

_lock = threading.Lock()
_cache = {}              # index_cam -> (timestamp, jpeg_bytes)

_cams_lock = threading.Lock()
CAMERAS = []             # parc connu, mis à jour par le watcher
_presence = {}
_tone_durations = {}
_detection_counts = {}
_presence_lock = threading.Lock()
_audio_threads = {}
_audio_threads_lock = threading.Lock()
_boot_time = None


def is_capture_device(index: int) -> bool:
    """Teste qu'un nœud /dev/videoN est bien une caméra qui délivre des images.

    N'appeler que pour des nœuds NOUVEAUX (hors parc connu) : l'ouverture
    est lente (~1 s) et entrerait en conflit avec une capture en cours.
    """
    cap = cv2.VideoCapture(index, cv2.CAP_V4L2)
    try:
        if not cap.isOpened():
            return False
        for _ in range(3):            # la 1re lecture échoue souvent (exposition)
            ok, _ = cap.read()
            if ok:
                return True
            time.sleep(0.3)
        return False
    finally:
        cap.release()


def usb_video_nodes():
    """Renvoie l'ensemble des index /dev/videoN rattachés au bus USB.

    Écarte les nœuds internes du Raspberry Pi (bcm2835-isp : video10-15...),
    qui ne sont pas des webcams et font timeouts à l'ouverture.
    """
    nodes = set()
    for p in glob.glob("/sys/class/video4linux/video*"):
        try:
            if "usb" in os.path.realpath(os.path.join(p, "device")):
                nodes.add(int(re.search(r'video(\d+)$', p).group(1)))
        except OSError:
            pass
    return nodes


def detect_cameras():
    """Détection complète (démarrage uniquement) : teste les /dev/video* USB."""
    cameras = []
    for index in sorted(usb_video_nodes()):
        if is_capture_device(index):
            cameras.append(index)
    return cameras


def get_cameras():
    with _cams_lock:
        return list(CAMERAS)


def set_cameras(new_list):
    global CAMERAS
    with _cams_lock:
        removed = [c for c in CAMERAS if c not in new_list]
        added = [c for c in new_list if c not in CAMERAS]
        CAMERAS = list(new_list)
    for c in removed:
        with _lock:
            _cache.pop(c, None)   # on purge les images des caméras retirées
    if removed or added:
        print("[%s] Parc de caméras : %s (ajouts: %s, retraits: %s)"
              % (datetime.now().strftime("%H:%M:%S"), new_list, added, removed))
    return added, removed


def usb_device_path(path):
    match = re.match(
        r"^(.*)/[^/]+:\d+(?:\.\d+)*(?:/|$)",
        os.path.realpath(path)
    )
    return match.group(1) if match else None


def audio_card_for_camera(cam_index):
    video_path = "/sys/class/video4linux/video%d/device" % cam_index
    usb_path = usb_device_path(video_path)
    if usb_path is None:
        return None
    for card_path in glob.glob("/sys/class/sound/card*"):
        card_name = os.path.basename(card_path)
        if not card_name[4:].isdigit():
            continue
        if not glob.glob(os.path.join(card_path, "pcmC*D*c")):
            continue
        card_usb_path = usb_device_path(os.path.join(card_path, "device"))
        if card_usb_path == usb_path:
            return int(card_name[4:])
    return None


def tone_detected(data, rate=AUDIO_RATE):
    if len(data) < rate // 2:
        return False
    samples = array("h")
    samples.frombytes(data[:len(data) - len(data) % 2])
    if sys.byteorder != "little":
        samples.byteswap()
    if not samples:
        return False
    mean = sum(samples) / len(samples)
    centered = [sample - mean for sample in samples]
    energy = sum(sample * sample for sample in centered)
    if energy <= 0 or math.sqrt(energy / len(centered)) < AUDIO_MIN_RMS:
        return False
    coefficient = 2.0 * math.cos(2.0 * math.pi * AUDIO_TONE_HZ / rate)
    previous = 0.0
    previous2 = 0.0
    for sample in centered:
        current = sample + coefficient * previous - previous2
        previous2 = previous
        previous = current
    power = (previous * previous + previous2 * previous2
             - coefficient * previous * previous2)
    return power / (len(centered) * energy) > AUDIO_TONE_RATIO


def register_detection(cam_index):
    with _presence_lock:
        _detection_counts[cam_index] = _detection_counts.get(cam_index, 0) + 1
        _presence[cam_index] = datetime.now().strftime("%H:%M:%S")


def set_tone_duration(cam_index, duration):
    with _presence_lock:
        _tone_durations[cam_index] = duration


def presence_by_camera():
    cameras = get_cameras()
    with _presence_lock:
        return {
            str(cam): {
                "count": _detection_counts.get(cam, 0),
                "time": _presence.get(cam),
                "duration": _tone_durations.get(cam, 0)
            }
            for cam in cameras
        }


def audio_monitor(cam_index, stop_event):
    tone_duration = 0
    missing_reported = False
    try:
        while not stop_event.is_set():
            card = audio_card_for_camera(cam_index)
            if card is None:
                if not missing_reported:
                    print("Micro caméra %d : carte ALSA USB introuvable" % cam_index,
                          flush=True)
                    missing_reported = True
                stop_event.wait(SCAN_S)
                continue
            missing_reported = False
            try:
                result = subprocess.run(
                    ["arecord", "-q", "-D", "plughw:%d" % card,
                     "-t", "raw", "-f", "S16_LE", "-r", str(AUDIO_RATE),
                     "-c", "1", "-d", str(AUDIO_CHUNK_S)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=4,
                    check=False
                )
                if result.returncode != 0:
                    errors = result.stderr.decode("utf-8", errors="replace").strip()
                    print("Micro caméra %d : %s" %
                          (cam_index, errors or "arecord a échoué"), flush=True)
                    tone_duration = 0
                    stop_event.wait(5)
                    continue
                if tone_detected(result.stdout):
                    if tone_duration == 0:
                        register_detection(cam_index)
                    tone_duration += AUDIO_CHUNK_S
                    set_tone_duration(cam_index, tone_duration)
                else:
                    tone_duration = 0
            except (OSError, subprocess.SubprocessError) as error:
                print("Micro caméra %d : %s" % (cam_index, error), flush=True)
                tone_duration = 0
                stop_event.wait(5)
                continue
            stop_event.wait(0.2)
    except Exception as error:
        print("Micro caméra %d : erreur %s" % (cam_index, error), flush=True)
    finally:
        with _audio_threads_lock:
            if _audio_threads.get(cam_index) is stop_event:
                del _audio_threads[cam_index]


def sync_audio_monitors():
    current = set(get_cameras())
    with _audio_threads_lock:
        for cam_index in list(_audio_threads):
            if cam_index not in current:
                _audio_threads.pop(cam_index).set()
        for cam_index in current:
            if cam_index not in _audio_threads:
                stop_event = threading.Event()
                _audio_threads[cam_index] = stop_event
                threading.Thread(
                    target=audio_monitor,
                    args=(cam_index, stop_event),
                    daemon=True
                ).start()


def audio_watcher():
    while True:
        try:
            sync_audio_monitors()
        except Exception as error:
            print("Watcher audio : erreur %s" % error, flush=True)
        time.sleep(SCAN_S)


def camera_watcher():
    """Tâche de fond : scrute /dev/video* toutes les SCAN_S secondes.

    Scrutation incrémentale et non intrusive :
    - retrait : le nœud /dev/videoN a disparu -> retrait immédiat (sans ouverture) ;
    - ajout : seuls les nœuds inconnus sont testés (une seule fois chacun) ;
    - les caméras connues ne sont jamais rouvertes : aucune collision
      avec les captures en cours, scan quasi instantané.
    """
    while True:
        try:
            current = get_cameras()
            nodes = usb_video_nodes()
            removed = [c for c in current if c not in nodes]
            added = []
            for idx in sorted(nodes):
                if idx not in current and is_capture_device(idx):
                    added.append(idx)
            if removed or added:
                set_cameras(sorted([c for c in current if c not in removed] + added))
        except Exception as e:
            print("Watcher cameras : erreur %s" % e)
        time.sleep(SCAN_S)


def get_health():
    """Santé du Raspberry Pi : température, fréquence, tension, bridaire."""
    h = {}
    try:  # température : sysfs, marche sans droit particulier
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            h["temp"] = round(int(f.read().strip()) / 1000.0, 1)
    except Exception:
        pass
    if "freq" not in h:  # repli sans vcgencmd : fréquence via sysfs
        try:
            with open("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq") as f:
                h["freq"] = int(f.read().strip()) // 1000
        except Exception:
            pass
    try:  # tension et bridaire : vcgencmd (nécessite le groupe video)
        vcmd = "/usr/bin/vcgencmd"
        out = subprocess.check_output([vcmd, "measure_volts", "core"],
                                      timeout=3, text=True)
        h["volt"] = out.split("=")[1].strip()
        out = subprocess.check_output([vcmd, "get_throttled"],
                                      timeout=3, text=True)
        h["throttled"] = out.split("=")[1].strip()
    except Exception as e:
        print("get_health : vcgencmd indisponible (%s)" % e)
    return h


def get_next_reboot():
    """Calcule la date/heure du prochain reboot (quotidien à 3h30)."""
    now = datetime.now()
    next_reboot = now.replace(hour=REBOOT_HOUR, minute=REBOOT_MINUTE, second=0, microsecond=0)
    if next_reboot <= now:
        next_reboot += timedelta(days=1)
    return next_reboot


def get_boot_time():
    global _boot_time
    if _boot_time is not None:
        return _boot_time
    try:
        with open("/proc/stat") as f:
            for line in f:
                if line.startswith("btime "):
                    _boot_time = datetime.fromtimestamp(int(line.split()[1]))
                    break
    except (OSError, ValueError, IndexError, OverflowError):
        pass
    return _boot_time


def format_french_datetime(value, include_time=False):
    if value is None:
        return "date indisponible"
    date_str = value.strftime("%A %d %B %Y")
    if include_time:
        date_str += value.strftime(", %H:%M:%S")
    jours = {'Monday': 'lundi', 'Tuesday': 'mardi', 'Wednesday': 'mercredi',
             'Thursday': 'jeudi', 'Friday': 'vendredi', 'Saturday': 'samedi', 'Sunday': 'dimanche'}
    mois = {'January': 'janvier', 'February': 'février', 'March': 'mars', 'April': 'avril',
            'May': 'mai', 'June': 'juin', 'July': 'juillet', 'August': 'août',
            'September': 'septembre', 'October': 'octobre', 'November': 'novembre', 'December': 'décembre'}
    for en, fr in jours.items():
        date_str = date_str.replace(en, fr)
    for en, fr in mois.items():
        date_str = date_str.replace(en, fr)
    return date_str


def ntp_is_synchronized():
    try:
        out = subprocess.check_output(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            text=True,
            timeout=3
        )
        return out.strip() == "yes"
    except (OSError, subprocess.SubprocessError):
        return False


def reboot_scheduler():
    while True:
        now = datetime.now()
        if (now.hour == REBOOT_HOUR and now.minute == REBOOT_MINUTE
                and ntp_is_synchronized()):
            print("[%s] Redémarrage automatique" %
                  now.strftime("%Y-%m-%d %H:%M:%S"), flush=True)
            subprocess.Popen(
                ["sudo", "systemctl", "reboot"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
            return
        time.sleep(30)


def capture(cam_index: int, force: bool = False) -> bytes:
    now = time.time()
    if not force:
        with _lock:
            hit = _cache.get(cam_index)
            if hit and now - hit[0] < REFRESH_S:
                return hit[1]

    cap = cv2.VideoCapture(cam_index, cv2.CAP_V4L2)
    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, WIDTH)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, HEIGHT)
    cap.set(cv2.CAP_PROP_FPS, 30)

    try:
        ok, frame = False, None
        for _ in range(5):
            ok, frame = cap.read()
            if ok:
                break
            time.sleep(0.2)
        if not ok:
            frame = placeholder(cam_index, "Camera %d indisponible" % cam_index)
    finally:
        cap.release()

    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
    jpeg = buf.tobytes() if ok else b""
    with _lock:
        _cache[cam_index] = (now, jpeg)
    return jpeg


def placeholder(cam_index: int, msg: str):
    import numpy as np
    img = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
    img[:] = (30, 30, 30)
    cv2.putText(img, msg, (60, HEIGHT // 2),
                cv2.FONT_HERSHEY_SIMPLEX, 1.6, (200, 200, 200), 3)
    return img


PAGE = """<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<title>Surveillance des accès</title>
<style>
  body { background:#111; color:#ddd; font-family:sans-serif; margin:0; padding:16px; }
  h1 { font-size:18px; margin:0 0 4px; }
  #status { font-size:15px; color:#8a8; margin-bottom:12px; }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(420px,1fr)); gap:12px; }
  .cam { background:#1b1b1b; border:1px solid #333; border-radius:8px; padding:8px; }
  .cam h2 { font-size:15px; margin:0 0 6px; color:#9cf; }
  .cam img { width:100%; border-radius:4px; display:block; background:#000; min-height:240px; }
  .cam .ts { font-size:15px; color:#777; margin-top:4px; }
  .cam .presence { font-size:15px; color:#9cf; margin-top:4px; white-space:pre-line; }
  button { background:#2b6cb0; color:#fff; border:0; border-radius:6px;
           padding:6px 14px; cursor:pointer; margin-right:8px; }
  button:hover { background:#2c5282; }
  button.danger { background:#c53030; }
  button.danger:hover { background:#9b2c2c; }
</style>
</head>
<body>
<h1>Saint-Germain-lès-Corbeil, surveillance des accès</h1>
<div style="margin-bottom:12px;">
  <button onclick="refreshAll(true)">Capture générale</button>
  <span id="status">Chargement...</span>&nbsp;&nbsp;
  <button class="danger" onclick="rebootMachine()">Redémarrage manuel</button>
  <span style="font-size:15px;color:#8a8;">prochain redémarrage __DATE__, à __HEURE__, dans <span id="reboot-countdown" data-seconds="__REBOOT_SECONDS__">__REBOOT_COUNTDOWN__</span></span>
  <div id="health" style="font-size:14px;color:#888;margin-top:6px;">Santé du Pi : ...</div>
</div>
<div class="grid" id="grid"></div>

<script>
let CAMS = [];
const PERIOD_S = 60;
const SCAN_S = 10;
const grid = document.getElementById('grid');
const statusEl = document.getElementById('status');
const rebootCountdownEl = document.getElementById('reboot-countdown');
const rebootDeadline = Date.now() + parseInt(rebootCountdownEl.dataset.seconds, 10) * 1000;
const BOOT_DATE = '__BOOT_DATE__';

function formatRebootCountdown(totalSeconds) {
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  return `${String(hours).padStart(2, '0')}h ${String(minutes).padStart(2, '0')}mn ${String(seconds).padStart(2, '0')}s`;
}

function updateRebootCountdown() {
  const seconds = Math.max(0, Math.ceil((rebootDeadline - Date.now()) / 1000));
  rebootCountdownEl.textContent = formatRebootCountdown(seconds);
}

updateRebootCountdown();
setInterval(updateRebootCountdown, 1000);

function buildGrid() {
  grid.innerHTML = '';
  CAMS.forEach(i => {
    grid.insertAdjacentHTML('beforeend', `
      <div class="cam">
        <h2>Caméra /dev/video${i}</h2>
        <img id="img${i}" alt="Caméra ${i}">
        <div class="ts" id="ts${i}"></div>
        <div class="presence" id="presence${i}">0 détections depuis ${BOOT_DATE};
dernière détection à 00:00:00, durée 0 s</div>
        <button onclick="refreshOne(${i}, true)" style="margin-top:6px">Capture</button>
      </div>`);
  });
  pollPresence();
}

function pollPresence() {
  fetch('/presence')
    .then(r => r.json())
    .then(presence => {
      CAMS.forEach(i => {
        const el = document.getElementById('presence' + i);
        if (el) {
          const details = presence[i] || {};
          const count = details.count || 0;
          const time = details.time || '00:00:00';
          const duration = details.duration || 0;
          el.textContent = count + ' détection(s) depuis ' + BOOT_DATE + ';\\n' +
            'dernière détection à ' + time + ', durée ' + duration + ' s';
        }
      });
    })
    .catch(() => {});
}

function refreshOne(i, force) {
  const img = document.getElementById('img' + i);
  const ts = document.getElementById('ts' + i);
  if (!img) return;
  img.src = '/snap?cam=' + i + (force ? '&force=1' : '') + '&t=' + Date.now();
  img.onload = () => {
    const d = new Date();
    const date = d.toLocaleDateString('fr-FR', { weekday:'long', day:'numeric', month:'long', year:'numeric' });
    const heure = d.toLocaleTimeString('fr-FR');
    ts.textContent = date.charAt(0).toUpperCase() + date.slice(1) + ', ' + heure;
  };
  img.onerror = () => { ts.textContent = 'Erreur de capture'; };
}

function rebootMachine() {
  if (confirm('Êtes-vous sûr de vouloir redémarrer la machine ?')) {
    fetch('/reboot', { method: 'POST' })
      .then(() => alert('Redémarrage en cours...')
)
      .catch(() => alert('Erreur lors du reboot'));
  }
}

let remaining = PERIOD_S;

function refreshAll(force) {
  CAMS.forEach(i => refreshOne(i, force));
  remaining = PERIOD_S;
  tick();
}

function tick() {
  statusEl.textContent = 'nouvelle capture dans ' + remaining + 's';
}

// Scrutation du parc côté serveur : reconstruit la grille si changement
function pollCams() {
  fetch('/cams')
    .then(r => r.json())
    .then(cams => {
      const same = cams.length === CAMS.length && cams.every((v, i) => v === CAMS[i]);
      if (!same) {
        CAMS = cams;
        buildGrid();
        refreshAll(false);   // nouveau parc : rafraîchissement général
      }
    })
    .catch(() => {});
}

setInterval(() => {
  remaining--;
  if (remaining <= 0) refreshAll(false); else tick();
}, 1000);

// Santé du Pi : température, fréquence, tension, bridage
function pollHealth() {
  const THROTTLE_FLAGS = [
    { mask: 0x1,     label: 'baisse de tension en cours',                                active: true },
    { mask: 0x2,     label: 'fréquence limitée en cours',                                active: true },
    { mask: 0x4,     label: 'bridage CPU actif',                                         active: true },
    { mask: 0x8,     label: 'limite température en cours',                               active: true },
    { mask: 0x10000, label: 'au moins une baisse de tension depuis le démarrage',        active: false },
    { mask: 0x20000, label: 'depuis le démarrage, au moins une limitation de fréquence', active: false },
    { mask: 0x40000, label: 'depuis le démarrage, au moins un bridage CPU',              active: false },
    { mask: 0x80000, label: 'depuis le démarrage, au moins une température > 80°C',      active: false }
  ];

  fetch('/health')
    .then(r => r.json())
    .then(h => {
      const el = document.getElementById('health');
      if (!h.temp) { 
        el.textContent = 'Santé du Pi : indisponible'; 
        return; 
      }

      const raw = h.throttled || '0x0';
      const val = parseInt(raw, 16) || 0;
      const alerts = THROTTLE_FLAGS.filter(f => (val & f.mask) !== 0);
      const hasActiveAlert = alerts.some(f => f.active);

      let statusText = 'fonctionnement nominal';
      if (alerts.length > 0) {
        statusText = alerts.map(f => f.label).join(', ');
      }

      el.textContent = 'santé CPU : ' + h.temp + '°C'
        + (h.freq ? ', ' + h.freq + ' MHz' : '')
        + (h.volt ? ', ' + h.volt : '')
        + ', ' + statusText + ' [ ' + raw + ' ]';

      // Gris si OK, orange vif si alerte en cours, jaune/ambre si alerte uniquement passée
      if (alerts.length === 0) {
        el.style.color = '#888';
      } else if (hasActiveAlert) {
        el.style.color = '#e07a3f';
      } else {
        el.style.color = '#d4a017';
      }
    })
    .catch(() => {});
}

function pollHealthOld() {
  fetch('/health')
    .then(r => r.json())
    .then(h => {
      const el = document.getElementById('health');
      if (!h.temp) { el.textContent = 'Santé du Pi : indisponible'; return; }
      const ok = !h.throttled || h.throttled === '0x0';
      el.textContent = 'CPU : ' + h.temp + '°C'
        + (h.freq ? ', ' + h.freq + ' MHz' : '')
        + (h.volt ? ', ' + h.volt : '')
        + ',' + (ok ? ' non bridé  [ ' : ' bridé  [ ') + (h.throttled || '?') + ' ]';
      el.style.color = ok ? '#888' : '#e07a3f';
    })
    .catch(() => {});
}

setInterval(pollHealth, SCAN_S * 1000);
pollHealth();

setInterval(pollPresence, 1000);
setInterval(pollCams, SCAN_S * 1000);

fetch('/cams')
  .then(r => r.json())
  .then(cams => { CAMS = cams; buildGrid(); refreshAll(false); });
</script>
<span style="font-size:10px; font-style:italic; color:#FFFF00;">design conception Jean-François Pastor, codage tests Karl Mistral, janvier 2027</span>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/":
            page = PAGE  # la liste des caméras est désormais dynamique (/cams)
            # Remplace DATE et HEURE par la date/heure du prochain reboot
            next_reboot = get_next_reboot()
            date_str = format_french_datetime(next_reboot)
            boot_date_str = format_french_datetime(get_boot_time(), include_time=True)
            heure_str = next_reboot.strftime("%H:%M")
            seconds = max(0, int((next_reboot - datetime.now()).total_seconds()))
            seconds_str = str(seconds)
            countdown_str = "%02dh %02dmn %02ds" % (
                seconds // 3600, (seconds % 3600) // 60, seconds % 60
            )
            page = page.replace("__DATE__", date_str).replace("__HEURE__", heure_str)
            page = page.replace("__BOOT_DATE__", boot_date_str)
            page = page.replace("__REBOOT_SECONDS__", seconds_str)
            page = page.replace("__REBOOT_COUNTDOWN__", countdown_str)
            self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
        elif url.path == "/cams":
            # Liste courante du parc, pour la scrutation côté page
            body = ("[" + ", ".join(str(c) for c in get_cameras()) + "]").encode()
            self._send(200, body, "application/json")
        elif url.path == "/presence":
            body = json.dumps(presence_by_camera()).encode("utf-8")
            self._send(200, body, "application/json")
        elif url.path == "/snap":
            qs = parse_qs(url.query)
            try:
                cam = int(qs.get("cam", ["0"])[0])
            except ValueError:
                cam = 0
            if cam not in get_cameras():
                self._send(404, b"camera inconnue", "text/plain")
                return
            try:
                force = qs.get("force", ["0"])[0] == "1"
                jpeg = capture(cam, force)
                self._send(200, jpeg, "image/jpeg")
            except Exception as e:
                self._send(500, str(e).encode(), "text/plain")
        elif url.path == "/health":
            # Santé du Pi, affichée dans la barre de statut de la page
            self._send(200, json.dumps(get_health()).encode(), "application/json")
        elif url.path == "/status":
            body = ",".join("cam%d:ok" % c for c in get_cameras())
            self._send(200, body.encode(), "text/plain")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):
        url = urlparse(self.path)
        if url.path == "/reboot":
            try:
                subprocess.Popen(
                    ["sudo", "systemctl", "reboot"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
                self._send(200, b"Reboot initiated", "text/plain")
            except Exception as e:
                self._send(500, str(e).encode(), "text/plain")
        else:
            self._send(404, b"not found", "text/plain")

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    # Démarrage non bloquant : pas de détection synchrone, le watcher remplit
    # le parc dès son premier cycle (10 s) ; le port répond immédiatement.
    watcher = threading.Thread(target=camera_watcher, daemon=True)
    watcher.start()

    audio = threading.Thread(target=audio_watcher, daemon=True)
    audio.start()

    # Démarre le scheduler de reboot automatique
    scheduler = threading.Thread(target=reboot_scheduler, daemon=True)
    scheduler.start()

    print("Surveillance : http://localhost:%d  (cameras: detection en cours, voir /cams)" % PORT)
    print("Prochain reboot automatique : %s" % get_next_reboot().strftime("%Y-%m-%d %H:%M"))
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
