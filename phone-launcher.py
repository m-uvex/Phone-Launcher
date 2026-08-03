#!/usr/bin/env python3
"""Phone Launcher — launch Android phone apps on your PC via scrcpy.

GTK4/libadwaita app with a clean grid dashboard.
Connects to your phone over USB or wireless ADB, shows all launcher apps,
lets you launch them on a virtual scrcpy display.
"""

import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
gi.require_version('GdkPixbuf', '2.0')
from gi.repository import Gtk, Gdk, GLib, Gio, Adw, GdkPixbuf

import subprocess
import threading
import os
import sys
import re
import json
import time
from pathlib import Path

# ── Paths ──────────────────────────────────────────────────────────────

ICON_CACHE = Path.home() / '.cache' / 'phone-launcher' / 'icons'
STATE_FILE = Path.home() / '.config' / 'phone-launcher' / 'state.json'
MENU_DIR   = Path.home() / '.local' / 'share' / 'applications'
LOG_FILE   = Path.home() / '.config' / 'phone-launcher' / 'debug.log'

ICON_CACHE.mkdir(parents=True, exist_ok=True)
STATE_FILE.parent.mkdir(parents=True, exist_ok=True)


# ── Logging ───────────────────────────────────────────────────────────

def _log(msg: str) -> None:
    try:
        with open(LOG_FILE, 'a') as f:
            f.write(f'{time.strftime("%H:%M:%S")} {msg}\n')
    except OSError:
        pass


# ── State ─────────────────────────────────────────────────────────────

class AppState:
    """Thread-safe persistent state."""

    def __init__(self):
        self._lock = threading.Lock()
        self.pinned: set[str] = set()
        self.hidden: set[str] = set()
        self.last_serial: str = ''
        self.last_ip: str = ''
        self._load()

    def _load(self) -> None:
        try:
            s = json.loads(STATE_FILE.read_text())
            with self._lock:
                self.pinned = set(s.get('pinned', []))
                self.hidden = set(s.get('hidden', []))
                self.last_serial = s.get('last_serial', '')
                self.last_ip = s.get('last_ip', '')
        except (FileNotFoundError, json.JSONDecodeError):
            pass

    def save(self) -> None:
        with self._lock:
            data = {
                'pinned': list(self.pinned),
                'hidden': list(self.hidden),
                'last_serial': self.last_serial,
                'last_ip': self.last_ip,
            }
        try:
            STATE_FILE.write_text(json.dumps(data, indent=2))
        except OSError:
            pass

    def pin(self, pkg: str) -> None:
        with self._lock:
            self.pinned.add(pkg)
            self.hidden.discard(pkg)

    def unpin(self, pkg: str) -> None:
        with self._lock:
            self.pinned.discard(pkg)

    def hide(self, pkg: str) -> None:
        with self._lock:
            self.hidden.add(pkg)
            self.pinned.discard(pkg)

    def unhide(self, pkg: str) -> None:
        with self._lock:
            self.hidden.discard(pkg)

    def is_pinned(self, pkg: str) -> bool:
        with self._lock:
            return pkg in self.pinned

    def is_hidden(self, pkg: str) -> bool:
        with self._lock:
            return pkg in self.hidden

    def get_visible(self, apps: list) -> tuple[list, list]:
        """Return (pinned, normal) app lists sorted by name."""
        with self._lock:
            pinned_set = self.pinned.copy()
            hidden_set = self.hidden.copy()
        pinned = []
        normal = []
        for name, pkg in apps:
            if pkg in hidden_set:
                continue
            if pkg in pinned_set:
                pinned.append((name, pkg))
            else:
                normal.append((name, pkg))
        pinned.sort(key=lambda x: x[0].lower())
        normal.sort(key=lambda x: x[0].lower())
        return pinned, normal


state = AppState()


# ── ADB helpers ──────────────────────────────────────────────────────

def _adb(args: list[str], timeout: int = 15) -> tuple[str, str, int]:
    try:
        r = subprocess.run(['adb'] + args, capture_output=True,
                           text=True, timeout=timeout)
        return r.stdout.strip(), r.stderr.strip(), r.returncode
    except subprocess.TimeoutExpired:
        return '', 'Timeout', -1
    except FileNotFoundError:
        return '', 'adb not found', -1
    except Exception as e:
        return '', str(e), -1


def _devices() -> list[tuple[str, str, str]]:
    """Return list of (serial, state, model) for connected devices."""
    out, _, _ = _adb(['devices', '-l'])
    res = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        serial = parts[0]
        dev_state = parts[1]
        if dev_state not in ('device', 'unauthorized', 'offline'):
            continue
        model = ''
        for p in parts[2:]:
            if p.startswith('model:'):
                model = p.split(':', 1)[1]
        res.append((serial, dev_state, model))
    return res


def _device_prop(serial: str, prop: str) -> str:
    out, _, _ = _adb(['-s', serial, 'shell', 'getprop', prop])
    return out.strip()


def _phone_ip(serial: str) -> str:
    out, _, _ = _adb(['-s', serial, 'shell', 'ip', '-4', 'addr', 'show', 'wlan0'])
    m = re.search(r'inet\s+(\d+\.\d+\.\d+\.\d+)', out)
    return m.group(1) if m else ''


def _battery(serial: str) -> tuple[str, str, str]:
    out, _, _ = _adb(['-s', serial, 'shell', 'dumpsys', 'battery'])
    level = ''
    temp_s = ''
    status_s = ''
    for line in out.splitlines():
        ls = line.strip()
        if ls.startswith('level:'):
            level = ls.split()[-1]
        elif ls.startswith('temperature:'):
            try:
                temp_c = int(ls.split()[-1]) / 10
                temp_s = f'{temp_c:.0f}°C'
            except ValueError:
                pass
        elif ls.startswith('status:'):
            s = ls.split()[-1]
            labels = {'1': 'Unknown', '2': 'Charging', '3': 'Discharging',
                      '4': 'Not charging', '5': 'Full'}
            status_s = labels.get(s, s)
    return level, temp_s, status_s


def _app_labels(serial: str) -> dict[str, str]:
    """Get real app labels from device package manager.

    Uses device-side grep for speed, then falls back to full dumpsys
    parsing for Android 15+ multi-line app-info format.
    """
    labels: dict[str, str] = {}

    # ── Method A: device-side grep (fast, handles most formats) ─────────
    # Grep for Package headers and application-label lines on the device
    # This reduces output from megabytes to kilobytes
    cmd = (
        "dumpsys package 2>/dev/null | grep -E "
        "'^  Package \\[|application-label|^        label='"
    )
    out, _, rc = _adb(['-s', serial, 'shell', cmd], timeout=30)

    if out:
        pkg_name = None
        for line in out.splitlines():
            pm = re.match(r'\s+Package\s+\[(.+?)\]', line)
            if pm:
                pkg_name = pm.group(1)
                continue
            if not pkg_name:
                continue
            # application-label-en:'App Name' or application-label:'App Name'
            m = re.search(r"application-label(?:-en)?:\s*'(.+?)'", line)
            if m:
                labels[pkg_name] = m.group(1)
                pkg_name = None
                continue
            # Android 15+: "^        label=App Name" within app-info block
            m = re.match(r'\s+label=(.+)', line)
            if m:
                val = m.group(1).strip()
                if val and len(val) > 1 and '=' not in val:
                    labels[pkg_name] = val
                    pkg_name = None

    # ── Method B: full dumpsys (fallback for complex formats) ───────────
    # Only runs if Method A found nothing (no application-label lines)
    if len(labels) < 2:
        _log('_app_labels: Method A found few labels, trying full dumpsys...')
        out2, _, _ = _adb(['-s', serial, 'shell', 'dumpsys', 'package'],
                          timeout=60)
        if out2:
            pkg_name = None
            in_app_info = False
            for line in out2.splitlines():
                pm = re.match(r'\s+Package\s+\[(.+?)\]', line)
                if pm:
                    pkg_name = pm.group(1)
                    in_app_info = False
                    continue
                if not pkg_name:
                    continue

                # Format 1: application-label-en:'App Name'
                m = re.search(r"application-label(?:-en)?:\s*'(.+?)'", line)
                if m:
                    labels[pkg_name] = m.group(1)
                    pkg_name = None
                    continue

                # Format 2: applicationInfo=ApplicationInfo{... label=App Name ...}
                m = re.search(r'applicationInfo=.*?\blabel=([^}]+?)(?=\s+\w+=|\s*\})', line)
                if m:
                    lbl = m.group(1).strip()
                    if lbl and len(lbl) > 1:
                        labels[pkg_name] = lbl
                        pkg_name = None
                        continue

                # Format 3: application-info: block (Android 15+)
                if re.search(r'application-info\s*:', line):
                    in_app_info = True
                    continue
                if in_app_info:
                    m = re.match(r'\s+label=(.+)', line)
                    if m:
                        lbl = m.group(1).strip()
                        if lbl:
                            labels[pkg_name] = lbl
                            pkg_name = None
                            in_app_info = False
                            continue
                    if line.strip() and not line.startswith((' ', '\t')):
                        in_app_info = False

    _log(f'_app_labels: found labels for {len(labels)} packages')
    return labels


def _launcher_apps(serial: str) -> list[tuple[str, str]]:
    """Return list of (friendly_name, package_name)."""
    out, err, rc = _adb(['-s', serial, 'shell',
                         'pm', 'query-activities', '--brief',
                         '-a', 'android.intent.action.MAIN',
                         '-c', 'android.intent.category.LAUNCHER'])
    if rc != 0 or not out:
        return []

    pkgs: set[str] = set()
    for line in out.splitlines():
        ls = line.strip()
        if '/' in ls and not ls.startswith('Activity'):
            pkgs.add(ls.split('/')[0])

    # Fetch real app labels from device (one dumpsys call)
    labels = _app_labels(serial)

    _KNOWN = {
        # Messaging & Social
        'com.whatsapp': 'WhatsApp',
        'com.whatsapp.w4b': 'WhatsApp Business',
        'com.discord': 'Discord',
        'com.instagram.android': 'Instagram',
        'com.twitter.android': 'X',
        'com.snapchat.android': 'Snapchat',
        'com.facebook.katana': 'Facebook',
        'com.facebook.orca': 'Messenger',
        'com.facebook.lite': 'Facebook Lite',
        'com.zhiliaoapp.musically': 'TikTok',
        'com.reddit.frontpage': 'Reddit',
        'com.linkedin.android': 'LinkedIn',
        'com.pinterest': 'Pinterest',
        'org.telegram.messenger': 'Telegram',
        'com.signal': 'Signal',
        'com.google.android.apps.messaging': 'Messages',
        'com.google.android.talk': 'Google Hangouts',
        'com.google.android.apps.meetings': 'Google Meet',
        'com.google.android.apps.classroom': 'Google Classroom',
        # Google
        'com.google.android.youtube': 'YouTube',
        'com.google.android.apps.youtube.music': 'YouTube Music',
        'com.google.android.apps.maps': 'Maps',
        'com.google.android.gm': 'Gmail',
        'com.google.android.apps.docs': 'Drive',
        'com.google.android.apps.photos': 'Photos',
        'com.google.android.calendar': 'Calendar',
        'com.google.android.deskclock': 'Clock',
        'com.google.android.apps.docs.editors.sheets': 'Sheets',
        'com.google.android.apps.docs.editors.slides': 'Slides',
        'com.google.android.keep': 'Keep Notes',
        'com.google.android.apps.translate': 'Translate',
        'com.google.android.apps.navi': 'Waze',
        'com.google.android.apps.subscriptions.red': 'Google News',
        'com.google.android.apps.authenticator2': 'Authenticator',
        'com.google.android.apps.walletnfcrel': 'Google Wallet',
        'com.google.android.gms': 'Google Play Services',
        'com.android.vending': 'Play Store',
        'com.google.android.play.games': 'Play Games',
        # AI
        'com.anthropic.claude': 'Claude',
        'com.openai.chatgpt': 'ChatGPT',
        'com.perplexity.ai': 'Perplexity',
        # Browsers
        'com.android.chrome': 'Chrome',
        'org.mozilla.firefox': 'Firefox',
        'com.microsoft.emmx': 'Edge',
        'com.brave.browser': 'Brave',
        'com.opera.browser': 'Opera',
        'com.opera.mini.native': 'Opera Mini',
        # Media & Streaming
        'com.netflix.mediaclient': 'Netflix',
        'com.spotify.music': 'Spotify',
        'com.spotify.lite': 'Spotify Lite',
        'com.amazon.avod.thirdparty': 'Prime Video',
        'com.disney.disneyplus': 'Disney+',
        'com.hbo.hbonow': 'Max',
        'com.hulu.plus': 'Hulu',
        'com.crunchyroll.crunchyroid': 'Crunchyroll',
        'com.apple.android.music': 'Apple Music',
        'com.soundcloud.android': 'SoundCloud',
        'com.shazam.android': 'Shazam',
        'com.stremio.one': 'Stremio',
        'app.morphe.android.youtube': 'ReVanced YouTube',
        # Productivity
        'com.infraware.polarisoffice5': 'Polaris Office',
        'com.microsoft.office.word': 'Word',
        'com.microsoft.office.excel': 'Excel',
        'com.microsoft.office.powerpoint': 'PowerPoint',
        'com.microsoft.office.outlook': 'Outlook',
        'com.microsoft.teams': 'Teams',
        'com.microsoft.onenote': 'OneNote',
        'com.microsoft.onedrive': 'OneDrive',
        'com.microsoft.skype.rover': 'Skype',
        'md.obsidian': 'Obsidian',
        'com.notion.so': 'Notion',
        'com.evernote': 'Evernote',
        'com.todoist': 'Todoist',
        'com.ticktick.task': 'TickTick',
        # Music Production
        'com.image-line.flipaclip': 'Flipaclip',
        'com.imo.android.imoim': 'Imo',
        'com.termux': 'Termux',
        'com.termux.api': 'Termux:API',
        'com.termux.boot': 'Termux:Boot',
        'com.termux.widget': 'Termux:Widget',
        'com.termux.styling': 'Termux:Styling',
        'com.termux.float': 'Termux:Float',
        'com.termux.tasker': 'Termux:Tasker',
        # Games
        'com.robtop.geometryjump': 'Geometry Dash',
        'com.robtop.geometryjumpworlds': 'Geometry Dash World',
        'com.robtop.geometryjumpmeltdown': 'Geometry Dash Meltdown',
        'com.robtop.geometryjumpsubzero': 'Geometry Dash SubZero',
        'com.valvesoftware.android.steam.community': 'Steam',
        'com.microsoft.xboxone.smartglass': 'Xbox',
        'com.king.candycrushsaga': 'Candy Crush Saga',
        'com.innersloth.amongus': 'Among Us',
        'com.dts.freefireth': 'Free Fire',
        'com.tencent.ig': 'PUBG Mobile',
        'com.mojang.minecraftpe': 'Minecraft',
        'com.supercell.clashofclans': 'Clash of Clans',
        'com.supercell.clashroyale': 'Clash Royale',
        'com.supercell.brawlstars': 'Brawl Stars',
        'com.epicgames.portal': 'Epic Games',
        'com.epicgames.fortnite': 'Fortnite',
        'com.gameloft.android.ANMP.GloftA9HM': 'Asphalt 9',
        'com.gameloft.android.ANMP.GloftA8HM': 'Asphalt 8',
        'com.kiloo.subwaysurf': 'Subway Surfers',
        # Nothing
        'com.nothing.camera': 'Camera',
        'com.nothing.gallery': 'Gallery',
        'com.nothing.soundrecorder': 'Recorder',
        'com.nothing.weather': 'Weather',
        'com.nothing.glyph': 'Glyph Composer',
        # Shopping & Finance
        'com.amazon.mShop.android.shopping': 'Amazon',
        'com.ebay.mobile': 'eBay',
        'com.etsy.android': 'Etsy',
        'com.alibaba.aliexpresshd': 'AliExpress',
        'com.temu': 'TEMU',
        'com.getir': 'Getir',
        'com.trendyol.go': 'Trendyol',
        'com.sahibinden': 'Sahibinden',
        'com.hepsiburada': 'Hepsiburada',
        'com.paypal.android.p2pmobile': 'PayPal',
        'com.binance.dev': 'Binance',
        'com.coinbase.android': 'Coinbase',
        'com.venmo': 'Venmo',
        'com.cryptocom.exchange': 'Crypto.com',
        'com.robinhood.android': 'Robinhood',
        # Utilities
        'com.duolingo': 'Duolingo',
        'com.aurora.store': 'Aurora Store',
        'org.fdroid.fdroid': 'F-Droid',
        'com.github.android': 'GitHub',
        'com.fiverr.fiverr': 'Fiverr',
        'com.android.settings': 'Settings',
        'com.android.contacts': 'Contacts',
        'com.android.phone': 'Phone',
        'com.android.mms': 'Messages',
        'com.android.systemui': 'System UI',
        'com.android.documentsui': 'Files',
        'com.android.deskclock': 'Clock',
        'com.android.calculator2': 'Calculator',
        'com.android.calendar': 'Calendar',
        'com.android.camera2': 'Camera',
        'com.android.gallery3d': 'Gallery',
        'com.android.soundrecorder': 'Recorder',
        'com.android.notes': 'Notes',
        'com.android.quicksearchbox': 'Google Search',
        'com.android.dreams.basic': 'Screen Saver',
        'com.android.printspooler': 'Print Spooler',
        # Design & Creative
        'com.canva.editor': 'Canva',
        'com.adobe.lrmobile': 'Lightroom',
        'com.adobe.premium': 'Adobe Express',
        'com.adobe.psmobile': 'Photoshop Express',
        'com.ibis.mobilepainting': 'Ibis Paint',
        'com.medibang.android.paint.tablet': 'MediBang Paint',
        'com.alfasoftware.sketchbook': 'Sketchbook',
        # VPN & Security
        'com.tailscale.ipn': 'Tailscale',
        'com.wireguard.android': 'WireGuard',
        'org.mozilla.fenix': 'Firefox Preview',
        'com.duckduckgo.mobile.android': 'DuckDuckGo',
        'com.nordvpn.android': 'NordVPN',
        'com.cloudflare.onedotonedotonedotone': '1.1.1.1',
    }

    _SKIP = {'com', 'org', 'io', 'app', 'me', 'net', 'co', 'uk', 'de',
             'android', 'mobile', 'apps', 'studio', 'inc', 'corp', 'google',
             'v1', 'v2', 'v3', 'v4', 'v5'}

    def _friendly(pkg: str) -> str:
        # 1. Real label from device package manager (most reliable)
        if pkg in labels:
            return labels[pkg]
        # 2. Known apps with clean names
        if pkg in _KNOWN:
            return _KNOWN[pkg]
        # 3. Heuristic: concatenate ALL meaningful parts
        parts = [part.replace('_', ' ').replace('-', ' ').title()
                 for part in pkg.split('.')
                 if part not in _SKIP and not re.fullmatch(r'v?\d+', part)]
        if parts:
            return ' '.join(parts)
        return pkg.split('.')[-1]

    apps = [(_friendly(p), p) for p in pkgs]
    apps.sort(key=lambda x: x[0].lower())
    return apps


def _extract_icon(serial: str, pkg: str) -> bytes | None:
    """Extract app icon from device, return PNG bytes or None."""
    try:
        out, _, _ = _adb(['-s', serial, 'shell', 'pm', 'path', pkg])
        if not out.startswith('package:'):
            return None
        apk = out[8:].strip()

        for pattern in [
            'res/mipmap-*/ic_launcher.png',
            'res/mipmap-*/ic_launcher_round.png',
            'res/*/ic_launcher.png',
            'res/*/icon.png',
        ]:
            try:
                r = subprocess.run(
                    ['adb', '-s', serial, 'exec-out',
                     'unzip', '-p', apk, pattern],
                    capture_output=True, timeout=10)
                if r.returncode == 0 and len(r.stdout) > 100:
                    return r.stdout
            except Exception:
                continue
    except Exception:
        pass
    return None


# ── Helper: load a PNG from disk as a GdkTexture ────────────────────

def _pixbuf_to_texture(path: str, size: int = 56) -> Gdk.Texture | None:
    try:
        pix = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, size, size, True)
        return Gdk.Texture.new_for_pixbuf(pix)
    except Exception:
        return None


# ─── CSS ─────────────────────────────────────────────────────────────

_CSS = """
/* App card */
.app-card {
    border-radius: 10px;
    background: alpha(currentColor, 0.02);
    border: 1px solid alpha(currentColor, 0.06);
    transition: background 120ms ease, border-color 120ms ease;
}
.app-card:hover {
    background: alpha(@accent_bg_color, 0.06);
    border-color: alpha(@accent_bg_color, 0.10);
}
.app-card:active {
    background: alpha(@accent_bg_color, 0.10);
}
.app-card.pinned {
    background: alpha(@accent_bg_color, 0.05);
    border-color: alpha(@accent_bg_color, 0.14);
}
.app-card.pinned:hover {
    background: alpha(@accent_bg_color, 0.09);
    border-color: alpha(@accent_bg_color, 0.20);
}
.app-name {
    font-size: 10px;
    font-weight: 500;
    color: alpha(currentColor, 0.68);
    padding: 0 2px 2px 2px;
}
.card-menu {
    min-width: 20px;
    min-height: 20px;
    padding: 1px;
    border-radius: 4px;
}
.card-menu:hover {
    background: alpha(currentColor, 0.08);
}
.section-header {
    font-weight: 700;
    font-size: 12px;
    letter-spacing: 0.03em;
    text-transform: uppercase;
    color: alpha(currentColor, 0.35);
    padding: 16px 4px 4px 4px;
}
.dashboard-card {
    background: alpha(@accent_bg_color, 0.06);
    border: 1px solid alpha(@accent_bg_color, 0.10);
    border-radius: 14px;
    padding: 16px 20px;
}
.dashboard-name {
    font-weight: 700;
    font-size: 16px;
}
.dashboard-sub {
    font-size: 11.5px;
    color: alpha(currentColor, 0.50);
}
.pill {
    background: alpha(@accent_bg_color, 0.08);
    border-radius: 16px;
    padding: 3px 12px;
    font-weight: 600;
    font-size: 11px;
}
.pill.charging {
    background: alpha(#30d158, 0.12);
    color: #30d158;
}
.device-row {
    border-radius: 10px;
    padding: 8px 12px;
    margin: 2px 0;
}
.device-row:hover {
    background: alpha(@accent_bg_color, 0.06);
}
"""


# ═══════════════════════════════════════════════════════════════════════
#  Main Window
# ═══════════════════════════════════════════════════════════════════════

class PhoneWindow(Adw.ApplicationWindow):
    ICON_SIZE = 48
    GRID_COLS = 7

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

        self.set_default_size(900, 720)
        self.set_title('Phone Launcher')
        self.add_css_class('phone-launcher')
        self._serial: str | None = None
        self._device_name = ''
        self._device_ip = ''
        self._batt_level = ''
        self._batt_temp = ''
        self._batt_status = ''
        self._app_count = 0
        self._all_apps: list[tuple[str, str]] = []
        self._search_text = ''
        self._poll_timer_id = 0
        self._launching: set[str] = set()
        self._icon_queue: set[str] = set()
        self._search_debounce_id = 0

        # ── Build UI ──────────────────────────────────────────────
        toaster = Adw.ToastOverlay()
        self.set_content(toaster)
        self.toaster = toaster

        tv = Adw.ToolbarView()
        toaster.set_child(tv)

        self._build_header(tv)
        self._build_pages()
        tv.set_content(self._stack)

        self._apply_css()
        self._show_disconnected()
        GLib.idle_add(self._try_auto_connect)

    # ── Header ────────────────────────────────────────────────────

    def _build_header(self, tv: Adw.ToolbarView) -> None:
        header = Adw.HeaderBar()

        # Left: connection badge
        badge = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        badge.set_margin_start(4)

        self._dot = Gtk.DrawingArea()
        self._dot.set_size_request(10, 10)
        self._dot.set_draw_func(self._draw_dot, '#888')
        badge.append(self._dot)

        self._conn_label = Gtk.Label(label='Not connected')
        self._conn_label.add_css_class('heading')
        badge.append(self._conn_label)

        self._conn_btn = Gtk.Button(label='Connect Phone')
        self._conn_btn.add_css_class('suggested-action')
        self._conn_btn.connect('clicked', self._show_connect)
        badge.append(self._conn_btn)

        self._disc_btn = Gtk.Button(label='Disconnect')
        self._disc_btn.add_css_class('flat')
        self._disc_btn.set_visible(False)
        self._disc_btn.connect('clicked', self._disconnect)
        badge.append(self._disc_btn)

        header.pack_start(badge)

        # Right: refresh
        ref_btn = Gtk.Button(icon_name='view-refresh-symbolic')
        ref_btn.set_tooltip_text('Refresh apps')
        ref_btn.set_valign(Gtk.Align.CENTER)
        ref_btn.connect('clicked', self._on_refresh)
        header.pack_end(ref_btn)

        tv.add_top_bar(header)

    # ── Pages ─────────────────────────────────────────────────────

    def _build_pages(self) -> None:
        self._stack = Gtk.Stack()
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._stack.set_transition_duration(200)

        self._build_disconnected()
        self._build_connected()

        self._stack.add_named(self._disconnected_page, 'disconnected')
        self._stack.add_named(self._connected_page, 'connected')

    def _build_disconnected(self) -> None:
        page = Adw.StatusPage(
            icon_name='phone-symbolic',
            title='Phone Launcher',
            description='Connect your phone to browse and launch its apps from your PC.',
        )
        btn = Gtk.Button(label='Connect Phone')
        btn.add_css_class('suggested-action')
        btn.set_halign(Gtk.Align.CENTER)
        btn.set_valign(Gtk.Align.START)
        btn.set_margin_top(20)
        btn.connect('clicked', self._show_connect)
        page.set_child(btn)
        self._disconnected_page = page

    def _build_connected(self) -> None:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        outer.set_margin_start(20)
        outer.set_margin_end(20)
        outer.set_margin_top(8)
        outer.set_margin_bottom(16)

        # ── Dashboard card ──
        dash = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        dash.add_css_class('dashboard-card')
        self._dash = dash

        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)

        self._dash_avatar = Adw.Avatar.new(42, 'Phone', True)
        self._dash_avatar.set_size_request(42, 42)
        self._dash_avatar.set_show_initials(True)
        top_row.append(self._dash_avatar)

        info_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._dash_name = Gtk.Label(label='Phone', xalign=0)
        self._dash_name.add_css_class('dashboard-name')
        info_box.append(self._dash_name)

        self._dash_sub = Gtk.Label(label='', xalign=0)
        self._dash_sub.add_css_class('dashboard-sub')
        info_box.append(self._dash_sub)

        self._dash_detail = Gtk.Label(label='', xalign=0)
        self._dash_detail.add_css_class('dashboard-sub')
        info_box.append(self._dash_detail)

        top_row.append(info_box)

        # Status pills (right-aligned)
        self._pills_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._pills_box.set_halign(Gtk.Align.END)
        self._pills_box.set_hexpand(True)
        top_row.append(self._pills_box)

        dash.append(top_row)
        outer.append(dash)

        # ── Search ──
        self._search_entry = Gtk.SearchEntry()
        self._search_entry.set_placeholder_text('Search apps\u2026')
        self._search_entry.set_hexpand(True)
        self._search_entry.set_margin_top(14)
        self._search_entry.set_margin_bottom(6)
        self._search_entry.connect('search-changed',
                                   lambda e: self._on_search(e.get_text().lower()))
        outer.append(self._search_entry)

        # ── App list (scrollable) ──
        self._app_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_child(self._app_list)

        outer.append(scrolled)
        self._connected_page = outer

    # ── CSS ────────────────────────────────────────────────────────

    def _apply_css(self) -> None:
        prov = Gtk.CssProvider()
        prov.load_from_string(_CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), prov,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    # ── Drawing ────────────────────────────────────────────────────

    def _draw_dot(self, area: Gtk.DrawingArea, ctx, w: int, h: int, color: str) -> None:
        ctx.arc(w / 2, h / 2, min(w, h) / 2 - 1, 0, 2 * 3.14159)
        rgba = Gdk.RGBA()
        rgba.parse(color)
        ctx.set_source_rgba(rgba.red, rgba.green, rgba.blue, 1.0)
        ctx.fill()

    def _set_dot(self, color: str) -> None:
        self._dot.set_draw_func(self._draw_dot, color)
        self._dot.queue_draw()

    # ── Toast ──────────────────────────────────────────────────────

    def _toast(self, msg: str, timeout: int = 3) -> None:
        t = Adw.Toast.new(msg)
        t.set_timeout(timeout)
        self.toaster.add_toast(t)

    # ── Search ─────────────────────────────────────────────────────

    def _on_search(self, text: str) -> None:
        self._search_text = text
        # Debounce: wait 100ms after last keystroke before rebuilding
        if self._search_debounce_id:
            GLib.source_remove(self._search_debounce_id)
        self._search_debounce_id = GLib.timeout_add(100, self._rebuild_apps)

    # ── Connection state ───────────────────────────────────────────

    def _show_disconnected(self) -> None:
        self._serial = None
        self._set_dot('#888')
        self._conn_label.set_label('Not connected')
        self._conn_btn.set_visible(True)
        self._disc_btn.set_visible(False)
        self._stack.set_visible_child_name('disconnected')

    def _show_connecting(self) -> None:
        self._set_dot('#f5a623')
        self._conn_label.set_label('Connecting\u2026')
        self._conn_btn.set_visible(False)
        self._disc_btn.set_visible(False)

    def _show_connected(self) -> None:
        self._set_dot('#30d158')
        name = self._device_name or self._serial or 'Phone'
        self._conn_label.set_label(name)
        self._conn_btn.set_visible(False)
        self._disc_btn.set_visible(True)
        self._update_dashboard()
        self._stack.set_visible_child_name('connected')

    def _update_dashboard(self) -> None:
        name = self._device_name or self._serial or 'Phone'
        self._dash_name.set_label(name)
        self._dash_avatar.set_text(name)

        parts = []
        if self._batt_level:
            parts.append(f'Battery {self._batt_level}%')
        if self._device_ip:
            parts.append(self._device_ip)
        if self._app_count:
            parts.append(f'{self._app_count} apps')
        self._dash_sub.set_label(' \u00b7 '.join(parts))

        detail = []
        if self._batt_status:
            detail.append(f'Status: {self._batt_status}')
        if self._batt_temp:
            detail.append(f'Temperature: {self._batt_temp}')
        self._dash_detail.set_label(' \u00b7 '.join(detail))
        self._dash_detail.set_visible(bool(detail))

        # Pills
        for child in list(self._pills_box):
            self._pills_box.remove(child)

        if self._batt_level:
            p = Gtk.Label(label=f'{self._batt_level}%')
            p.add_css_class('pill')
            if self._batt_status == 'Charging':
                p.add_css_class('charging')
            self._pills_box.append(p)

        if self._device_ip:
            p = Gtk.Label(label=self._device_ip)
            p.add_css_class('pill')
            self._pills_box.append(p)

        if self._app_count:
            p = Gtk.Label(label=f'{self._app_count} apps')
            p.add_css_class('pill')
            self._pills_box.append(p)

    # ── Connection logic ───────────────────────────────────────────

    def _try_auto_connect(self) -> None:
        """Try to auto-connect on startup. USB first, then wireless reconnect."""
        _log('auto_connect: starting')
        # 1. Check USB devices
        devs = _devices()
        usb_ready = [(s, st, m) for s, st, m in devs if st == 'device' and ':' not in s]
        if len(usb_ready) > 1:
            self._show_device_picker(usb_ready)
            return
        if usb_ready:
            serial, _, model = usb_ready[0]
            _log(f'auto_connect: USB device {serial}')
            self._connect_to(serial, model)
            return
        # Check for unauthorized USB
        if any(d[1] == 'unauthorized' and ':' not in d[0] for d in devs):
            self._toast('Phone found. Accept the USB debugging prompt on your phone.')
            return

        # 2. Try wireless reconnect to last device
        if state.last_serial and ':' in state.last_serial:
            _log(f'auto_connect: trying wireless reconnect to {state.last_serial}')
            out, err, rc = _adb(['connect', state.last_serial])
            if rc == 0 and 'connected' in out.lower():
                _log(f'auto_connect: wireless reconnect succeeded')
                self._connect_to(state.last_serial, '')
                return
            _log(f'auto_connect: wireless reconnect failed: {err or out}')

    def _show_connect(self, *_args) -> None:
        _log('_show_connect: creating dialog')
        try:
            dlg = ConnectDialog(self)
            _log('_show_connect: dialog created, presenting')
            dlg.present(self)
        except Exception as e:
            _log(f'_show_connect ERROR: {e}')
            import traceback
            _log(traceback.format_exc())
            self._toast(f'Error: {e}')

    def _show_device_picker(self, devices: list[tuple[str, str, str]]) -> None:
        dlg = DevicePickerDialog(self, devices)
        dlg.present(self)

    def _connect_to(self, serial: str, model: str) -> None:
        _log(f'connect_to: {serial} model={model}')
        self._serial = serial
        self._device_name = model or serial
        self._show_connecting()

        def gather() -> None:
            try:
                name = _device_prop(serial, 'ro.product.model') or model or serial
                ip = _phone_ip(serial)
                batt_level, batt_temp, batt_status = _battery(serial)
                apps = _launcher_apps(serial)
                count = len(apps)
            except Exception as e:
                _log(f'gather ERROR: {e}')
                GLib.idle_add(lambda: self._toast(f'Failed: {e}'))
                GLib.idle_add(self._show_disconnected)
                return

            def finalize() -> None:
                self._device_name = name
                self._device_ip = ip
                self._batt_level = batt_level
                self._batt_temp = batt_temp
                self._batt_status = batt_status
                self._app_count = count
                self._all_apps = apps
                self._show_connected()
                self._rebuild_apps()
                self._start_polling()
                state.last_serial = serial
                state.last_ip = ip
                state.save()

            GLib.idle_add(finalize)

        threading.Thread(target=gather, daemon=True).start()

    def _disconnect(self, *_args) -> None:
        if self._serial and ':' in self._serial:
            _adb(['disconnect', self._serial])
        self._stop_polling()
        self._show_disconnected()
        self._toast('Disconnected')
        state.last_ip = ''
        state.save()

    # ── Polling ────────────────────────────────────────────────────

    def _start_polling(self) -> None:
        self._stop_polling()
        self._poll_timer_id = GLib.timeout_add_seconds(30, self._poll)

    def _stop_polling(self) -> None:
        if self._poll_timer_id:
            GLib.source_remove(self._poll_timer_id)
            self._poll_timer_id = 0

    def _poll(self) -> bool:
        if not self._serial:
            self._poll_timer_id = 0
            return False
        devs = _devices()
        ok = any(d[0] == self._serial and d[1] == 'device' for d in devs)
        if not ok:
            GLib.idle_add(self._disconnect)
            GLib.idle_add(lambda: self._toast('Phone disconnected'))
            return False
        batt_level, batt_temp, batt_status = _battery(self._serial)
        self._batt_level = batt_level
        self._batt_temp = batt_temp
        self._batt_status = batt_status
        GLib.idle_add(self._update_dashboard)
        return True

    # ── Apps ──────────────────────────────────────────────────────

    def _on_refresh(self, *_args) -> None:
        if not self._serial:
            self._toast('No phone connected')
            return
        self._toast('Refreshing apps\u2026')

        def fetch() -> None:
            apps = _launcher_apps(self._serial)
            GLib.idle_add(lambda: setattr(self, '_all_apps', apps))
            GLib.idle_add(self._rebuild_apps)

        threading.Thread(target=fetch, daemon=True).start()

    def _rebuild_apps(self) -> None:
        self._search_debounce_id = 0
        # Clear
        for child in list(self._app_list):
            self._app_list.remove(child)

        if not self._all_apps:
            return

        text = self._search_text
        pinned, normal = state.get_visible(self._all_apps)

        # Filter by search
        if text:
            pinned = [(n, p) for n, p in pinned
                      if text in n.lower() or text in p.lower()]
            normal = [(n, p) for n, p in normal
                      if text in n.lower() or text in p.lower()]

        total = len(pinned) + len(normal)

        if total == 0 and text:
            # Empty state
            es = Adw.StatusPage(
                icon_name='system-search-symbolic',
                title='No Results',
                description=f'No apps matching "{text}"',
            )
            es.set_vexpand(True)
            self._app_list.append(es)
            return

        # Pinned section
        if pinned:
            h = Gtk.Label(label='Pinned')
            h.add_css_class('section-header')
            h.set_halign(Gtk.Align.START)
            self._app_list.append(h)

            fb = Gtk.FlowBox()
            fb.set_max_children_per_line(self.GRID_COLS)
            fb.set_min_children_per_line(2)
            fb.set_row_spacing(6)
            fb.set_column_spacing(6)
            fb.set_selection_mode(Gtk.SelectionMode.NONE)
            fb.set_homogeneous(False)
            fb.set_activate_on_single_click(False)
            for name, pkg in pinned:
                fb.append(self._make_card(name, pkg, pinned=True))
            self._app_list.append(fb)

        # All Apps section
        label = 'Search Results' if text else 'All Apps'
        h = Gtk.Label(label=label)
        h.add_css_class('section-header')
        h.set_halign(Gtk.Align.START)
        self._app_list.append(h)

        fb = Gtk.FlowBox()
        fb.set_max_children_per_line(self.GRID_COLS)
        fb.set_min_children_per_line(2)
        fb.set_row_spacing(6)
        fb.set_column_spacing(6)
        fb.set_selection_mode(Gtk.SelectionMode.NONE)
        fb.set_homogeneous(False)
        fb.set_activate_on_single_click(False)
        for name, pkg in normal:
            fb.append(self._make_card(name, pkg))
        self._app_list.append(fb)

    # ── App card ──────────────────────────────────────────────────

    def _make_card(self, name: str, pkg: str, pinned: bool = False) -> Gtk.Widget:
        # Card content: icon + name
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        content.set_margin_top(4)
        content.set_margin_bottom(4)
        content.set_margin_start(4)
        content.set_margin_end(4)

        # Icon
        icon_stack = Gtk.Stack()
        icon_stack.set_halign(Gtk.Align.CENTER)
        icon_stack.set_size_request(self.ICON_SIZE, self.ICON_SIZE)
        icon_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        icon_stack.set_transition_duration(200)

        avatar = Adw.Avatar.new(self.ICON_SIZE, name, True)
        avatar.set_show_initials(True)
        avatar.set_size_request(self.ICON_SIZE, self.ICON_SIZE)
        icon_stack.add_named(avatar, 'avatar')

        icon_path = str(ICON_CACHE / f'{pkg}.png')
        if os.path.exists(icon_path):
            tex = _pixbuf_to_texture(icon_path, self.ICON_SIZE)
            if tex:
                pic = Gtk.Picture.new_for_paintable(tex)
                pic.set_size_request(self.ICON_SIZE, self.ICON_SIZE)
                pic.set_content_fit(Gtk.ContentFit.CONTAIN)
                icon_stack.add_named(pic, 'icon')
                icon_stack.set_visible_child_name('icon')
        else:
            self._queue_icon_extract(pkg, icon_stack, avatar)

        content.append(icon_stack)

        # Name
        lbl = Gtk.Label(label=name)
        lbl.add_css_class('app-name')
        lbl.set_halign(Gtk.Align.CENTER)
        lbl.set_ellipsize(3)
        lbl.set_lines(2)
        lbl.set_wrap(True)
        lbl.set_max_width_chars(12)
        content.append(lbl)

        # Click to launch
        gesture = Gtk.GestureClick()
        gesture.connect('pressed', lambda g, n, x, y: self._launch(pkg, name))
        content.add_controller(gesture)

        # Right-click for menu
        menu_g = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        menu_g.connect('pressed', lambda g, n, x, y: self._show_card_menu(overlay, pkg, name))
        content.add_controller(menu_g)

        # Wrap in overlay for menu button in top-right
        overlay = Gtk.Overlay()
        overlay.add_css_class('app-card')
        if pinned:
            overlay.add_css_class('pinned')
        overlay.set_child(content)

        # Menu button (≡) in top-right corner
        menu_btn = Gtk.MenuButton(icon_name='open-menu-symbolic')
        menu_btn.set_halign(Gtk.Align.END)
        menu_btn.set_valign(Gtk.Align.START)
        menu_btn.set_margin_end(1)
        menu_btn.set_margin_top(1)
        menu_btn.add_css_class('flat')
        menu_btn.add_css_class('card-menu')
        menu_btn.set_tooltip_text('Options')

        popover = Gtk.Popover()
        pop_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        def mk_item(label: str, cb) -> Gtk.Button:
            b = Gtk.Button(label=label)
            b.add_css_class('flat')
            b.set_halign(Gtk.Align.FILL)
            b.connect('clicked', lambda _: (cb(), popover.popdown()))
            return b

        pop_box.append(mk_item(
            'Unpin' if state.is_pinned(pkg) else 'Pin to Top',
            lambda: (state.unpin(pkg) if state.is_pinned(pkg) else state.pin(pkg),
                     state.save(), self._rebuild_apps())))
        pop_box.append(mk_item(
            'Show Again' if state.is_hidden(pkg) else 'Hide from List',
            lambda: (state.unhide(pkg) if state.is_hidden(pkg) else state.hide(pkg),
                     state.save(), self._rebuild_apps())))
        pop_box.append(mk_item('Add to App Menu',
            lambda: self._add_to_menu(pkg, name)))

        popover.set_child(pop_box)
        menu_btn.set_popover(popover)
        overlay.add_overlay(menu_btn)

        return overlay

    def _queue_icon_extract(self, pkg: str, icon_stack: Gtk.Stack,
                            avatar: Adw.Avatar) -> None:
        if pkg in self._icon_queue or not self._serial:
            return
        self._icon_queue.add(pkg)

        def extract() -> None:
            data = _extract_icon(self._serial, pkg)
            if not data:
                self._icon_queue.discard(pkg)
                return
            path = str(ICON_CACHE / f'{pkg}.png')
            try:
                with open(path, 'wb') as f:
                    f.write(data)
            except OSError:
                self._icon_queue.discard(pkg)
                return
            tex = _pixbuf_to_texture(path, self.ICON_SIZE)
            if not tex:
                self._icon_queue.discard(pkg)
                return

            def swap() -> None:
                pic = Gtk.Picture.new_for_paintable(tex)
                pic.set_size_request(self.ICON_SIZE, self.ICON_SIZE)
                pic.set_content_fit(Gtk.ContentFit.CONTAIN)
                # Remove existing icon child if any
                existing = icon_stack.get_child_by_name('icon')
                if existing:
                    icon_stack.remove(existing)
                icon_stack.add_named(pic, 'icon')
                icon_stack.set_visible_child_name('icon')
                self._icon_queue.discard(pkg)

            GLib.idle_add(swap)

        threading.Thread(target=extract, daemon=True).start()

    def _show_card_menu(self, card: Gtk.Widget, pkg: str, name: str) -> None:
        pop = Gtk.PopoverMenu()
        section = Gio.Menu()

        if state.is_pinned(pkg):
            section.append('Unpin', 'card.unpin')
        else:
            section.append('Pin to Top', 'card.pin')

        if state.is_hidden(pkg):
            section.append('Show Again', 'card.unhide')
        else:
            section.append('Hide from List', 'card.hide')

        section.append('Add to App Menu', 'card.appmenu')

        pop.set_menu_model(section)

        group = Gio.SimpleActionGroup()
        actions = {
            'pin':    lambda: (state.pin(pkg), state.save(),
                               self._rebuild_apps(), self._toast('Pinned')),
            'unpin':  lambda: (state.unpin(pkg), state.save(), self._rebuild_apps()),
            'hide':   lambda: (state.hide(pkg), state.save(),
                               self._rebuild_apps(), self._toast('Hidden')),
            'unhide': lambda: (state.unhide(pkg), state.save(), self._rebuild_apps()),
            'appmenu': lambda: self._add_to_menu(pkg, name),
        }
        for action_name, cb in actions.items():
            act = Gio.SimpleAction.new(action_name, None)
            act.connect('activate', lambda a, p, cb=cb: cb())
            group.add_action(act)
        card.insert_action_group('card', group)

        pop.set_parent(card)
        pop.popup()

    def _add_to_menu(self, pkg: str, name: str) -> None:
        fname = f'phone-{pkg.replace(".", "-")}.desktop'
        path = MENU_DIR / fname
        try:
            path.write_text(
                f'[Desktop Entry]\n'
                f'Version=1.0\n'
                f'Type=Application\n'
                f'Name={name} (Phone)\n'
                f'Exec=/usr/bin/scrcpy --new-display -x '
                f'--mouse=uhid --no-mouse-hover '
                f'--window-title="{name}" --start-app={pkg}\n'
                f'Categories=Utility;\n'
                f'Comment=Launch {name} from your phone\n'
            )
            path.chmod(0o755)
            self._toast('Added to application menu')
        except OSError as e:
            self._toast(f'Failed: {e}')

    def _launch(self, pkg: str, name: str) -> None:
        if pkg in self._launching:
            return
        self._launching.add(pkg)
        _log(f'launch: {name} ({pkg})')

        try:
            proc = subprocess.Popen(
                ['scrcpy', '--new-display', '-x',
                 '--start-app=' + pkg],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True)

            def poll_exit(p=proc, pk=pkg, nm=name) -> bool:
                try:
                    rc = p.wait(timeout=0.1)
                    err = p.stderr.read() or ''
                    _log(f'scrcpy exited rc={rc} for {nm}: {err[:200]}')
                    GLib.idle_add(lambda n=nm: self._toast(f'{n}: exited (rc={rc})'))
                    self._launching.discard(pk)
                    return False
                except subprocess.TimeoutExpired:
                    return True

            GLib.timeout_add(200, poll_exit)
            # Safety cleanup after 10s
            GLib.timeout_add(10000, lambda p=pkg: (
                self._launching.discard(p) or True) and False)

        except Exception as e:
            _log(f'launch error for {name}: {e}')
            self._toast(f'Failed to launch {name}')
            self._launching.discard(pkg)


# ═══════════════════════════════════════════════════════════════════════
#  Connection System — USB + Wireless (Android 11+)
# ═══════════════════════════════════════════════════════════════════════

class ConnectDialog(Adw.Dialog):
    """Two-tab dialog: USB Auto Detect and Wireless Pairing."""

    def __init__(self, parent: PhoneWindow):
        super().__init__()
        _log('ConnectDialog: init start')
        self._parent = parent
        self.set_title('Connect Phone')
        self.set_content_width(520)
        self.set_content_height(560)

        stack = Adw.ViewStack()
        stack.set_vexpand(True)
        _log('ConnectDialog: ViewStack created')

        stack.add_titled_with_icon(
            self._make_usb_page(), 'usb', 'USB', 'phone-symbolic')
        _log('ConnectDialog: USB page added')
        stack.add_titled_with_icon(
            self._make_wireless_page(), 'wireless', 'Wireless', 'wifi-symbolic')
        _log('ConnectDialog: Wireless page added')

        sw = Adw.ViewSwitcher()
        sw.set_stack(stack)
        sw.set_policy(Adw.ViewSwitcherPolicy.WIDE)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        box.append(sw)
        box.append(stack)
        box.set_vexpand(True)
        self.set_child(box)
        _log('ConnectDialog: init complete, starting USB scan')
        self._start_usb_scan()

    # ── USB Auto Detect ──────────────────────────────────────────

    def _make_usb_page(self) -> Gtk.Widget:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        page.set_margin_top(20)
        page.set_margin_bottom(16)
        page.set_margin_start(24)
        page.set_margin_end(24)

        heading = Gtk.Label(label='USB Connected Device')
        heading.add_css_class('title-4')
        heading.set_halign(Gtk.Align.CENTER)
        page.append(heading)

        desc = Gtk.Label(
            label='Enable USB debugging on your phone and accept the RSA prompt.')
        desc.set_wrap(True)
        desc.set_halign(Gtk.Align.CENTER)
        desc.add_css_class('dim-label')
        desc.set_margin_bottom(16)
        page.append(desc)

        self._usb_list = Gtk.ListBox()
        self._usb_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self._usb_list.add_css_class('boxed-list')
        page.append(self._usb_list)

        self._scan_spinner = Gtk.Spinner()
        self._scan_spinner.set_halign(Gtk.Align.CENTER)
        self._scan_spinner.set_margin_top(12)
        self._scan_spinner.set_size_request(16, 16)
        page.append(self._scan_spinner)

        self._scan_status = Gtk.Label(label='Scanning\u2026')
        self._scan_status.set_halign(Gtk.Align.CENTER)
        self._scan_status.add_css_class('dim-label')
        self._scan_status.set_margin_top(4)
        page.append(self._scan_status)

        rescan = Gtk.Button(label='Rescan')
        rescan.set_halign(Gtk.Align.CENTER)
        rescan.set_margin_top(8)
        rescan.add_css_class('flat')
        rescan.connect('clicked', lambda b: self._start_usb_scan())
        page.append(rescan)

        return page

    def _start_usb_scan(self) -> None:
        self._scan_spinner.start()
        self._scan_status.set_label('Scanning\u2026')
        for row in list(self._usb_list):
            self._usb_list.remove(row)

        def scan() -> None:
            for i in range(20):
                devs = _devices()
                for serial, dev_state, model in devs:
                    name = _device_prop(serial, 'ro.product.model') or model or serial
                    GLib.idle_add(self._add_usb_row, serial, name, dev_state)
                if any(d[1] == 'device' for d in devs):
                    GLib.idle_add(lambda: self._scan_status.set_label('Device found'))
                    GLib.idle_add(self._scan_spinner.stop)
                    return
                time.sleep(0.5)
            GLib.idle_add(lambda: self._scan_status.set_label('No devices found'))
            GLib.idle_add(self._scan_spinner.stop)

        threading.Thread(target=scan, daemon=True).start()

    def _add_usb_row(self, serial: str, name: str, dev_state: str) -> None:
        row_b = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row_b.set_margin_top(10)
        row_b.set_margin_bottom(10)
        row_b.set_margin_start(12)
        row_b.set_margin_end(12)
        icon = Gtk.Image.new_from_icon_name('phone-symbolic')
        icon.set_pixel_size(28)
        row_b.append(icon)
        vb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        lbl = Gtk.Label(label=name, xalign=0)
        lbl.add_css_class('body')
        vb.append(lbl)
        state_map = {'device': 'Ready', 'unauthorized': 'Accept prompt on phone'}
        sub = Gtk.Label(label=f'{serial}  \u00b7  {state_map.get(dev_state, dev_state)}', xalign=0)
        sub.add_css_class('caption')
        sub.set_opacity(0.55)
        vb.append(sub)
        row_b.append(vb)
        if dev_state == 'device':
            btn = Gtk.Button(label='Connect')
            btn.add_css_class('suggested-action')
            btn.connect('clicked', lambda b, s=serial: (
                self.close(), self._parent._connect_to(s, '')))
            row_b.append(btn)
        self._usb_list.append(row_b)

    # ── Wireless Pairing (Android 11+) ───────────────────────────

    def _make_wireless_page(self) -> Gtk.Widget:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        page.set_margin_top(20)
        page.set_margin_bottom(16)
        page.set_margin_start(24)
        page.set_margin_end(24)

        heading = Gtk.Label(label='Wireless Debugging')
        heading.add_css_class('title-4')
        heading.set_halign(Gtk.Align.CENTER)
        page.append(heading)

        desc = Gtk.Label(
            label='Phone: Developer options \u2192 Wireless debugging\n'
                  'Two steps: Pair first, then connect.',
            wrap=True, justify=Gtk.Justification.CENTER)
        desc.set_halign(Gtk.Align.CENTER)
        desc.add_css_class('dim-label')
        desc.set_margin_bottom(16)
        page.append(desc)

        # Step 1: Pair
        step1_label = Gtk.Label(label='Step 1: Pair with pairing code')
        step1_label.add_css_class('heading')
        step1_label.set_halign(Gtk.Align.START)
        step1_label.set_margin_bottom(6)
        page.append(step1_label)

        pair_group = Adw.PreferencesGroup()
        self._pair_ip_row = Adw.EntryRow(title='IP Address')
        self._pair_ip_row.set_placeholder_text('192.168.1.42')
        pair_group.add(self._pair_ip_row)
        self._pair_port_row = Adw.EntryRow(title='Pairing Port')
        self._pair_port_row.set_placeholder_text('39673')
        pair_group.add(self._pair_port_row)
        self._pair_code_row = Adw.EntryRow(title='Pairing Code')
        self._pair_code_row.set_placeholder_text('123456')
        pair_group.add(self._pair_code_row)
        page.append(pair_group)

        pair_btn = Gtk.Button(label='Pair')
        pair_btn.add_css_class('suggested-action')
        pair_btn.set_halign(Gtk.Align.CENTER)
        pair_btn.set_margin_top(12)
        pair_btn.connect('clicked', self._on_pair)
        page.append(pair_btn)

        self._pair_status = Gtk.Label(label='')
        self._pair_status.set_halign(Gtk.Align.CENTER)
        self._pair_status.add_css_class('dim-label')
        self._pair_status.set_margin_top(6)
        page.append(self._pair_status)

        # Step 2: Connect
        step2_label = Gtk.Label(label='Step 2: Connect')
        step2_label.add_css_class('heading')
        step2_label.set_halign(Gtk.Align.START)
        step2_label.set_margin_top(20)
        step2_label.set_margin_bottom(6)
        page.append(step2_label)

        conn_group = Adw.PreferencesGroup()
        self._conn_ip_row = Adw.EntryRow(title='IP Address')
        self._conn_ip_row.set_placeholder_text('192.168.1.42')
        conn_group.add(self._conn_ip_row)
        self._conn_port_row = Adw.EntryRow(title='Connect Port')
        self._conn_port_row.set_placeholder_text('44017')
        conn_group.add(self._conn_port_row)
        page.append(conn_group)

        conn_btn = Gtk.Button(label='Connect')
        conn_btn.add_css_class('suggested-action')
        conn_btn.set_halign(Gtk.Align.CENTER)
        conn_btn.set_margin_top(12)
        conn_btn.connect('clicked', self._on_wireless_connect)
        page.append(conn_btn)

        note = Gtk.Label(
            label='The pairing port and connect port are different.\n'
                  'Find them on the Wireless debugging screen.',
            wrap=True, justify=Gtk.Justification.CENTER)
        note.add_css_class('dim-label')
        note.set_halign(Gtk.Align.CENTER)
        note.set_margin_top(12)
        page.append(note)

        return page

    def _on_pair(self, btn: Gtk.Button) -> None:
        ip = self._pair_ip_row.get_text().strip()
        port = self._pair_port_row.get_text().strip()
        code = self._pair_code_row.get_text().strip()
        if not ip or not port or not code:
            self._pair_status.set_label('Fill in IP, port, and code')
            return
        self._pair_status.set_label('Pairing\u2026')
        btn.set_sensitive(False)

        def pair() -> None:
            out, err, rc = _adb(['pair', f'{ip}:{port}', code])
            if rc != 0:
                GLib.idle_add(lambda: self._pair_status.set_label(f'Failed: {err or out}'))
                GLib.idle_add(lambda: btn.set_sensitive(True))
                return
            GLib.idle_add(lambda: self._pair_status.set_label('Paired! Now connect.'))
            GLib.idle_add(lambda: btn.set_sensitive(True))
            # Auto-fill connect IP
            GLib.idle_add(lambda: self._conn_ip_row.set_text(ip))

        threading.Thread(target=pair, daemon=True).start()

    def _on_wireless_connect(self, btn: Gtk.Button) -> None:
        ip = self._conn_ip_row.get_text().strip()
        port = self._conn_port_row.get_text().strip()
        if not ip or not port:
            self._parent._toast('Fill in IP and port')
            return
        self.close()
        self._parent._show_connecting()

        def connect() -> None:
            out, err, rc = _adb(['connect', f'{ip}:{port}'])
            if rc != 0 or 'connected' not in out.lower():
                GLib.idle_add(self._parent._toast, f'Connect failed: {err or out}')
                GLib.idle_add(self._parent._show_disconnected)
                return
            # Find the device
            time.sleep(0.5)
            for s, st, m in _devices():
                if st == 'device' and (s == f'{ip}:{port}' or s == ip):
                    GLib.idle_add(self._parent._connect_to, s, m)
                    return
            GLib.idle_add(self._parent._toast, 'Connected but device not found')
            GLib.idle_add(self._parent._show_disconnected)

        threading.Thread(target=connect, daemon=True).start()


class DevicePickerDialog(Adw.Dialog):
    """Picker for multiple connected devices."""

    def __init__(self, parent: PhoneWindow, devices: list[tuple[str, str, str]]):
        super().__init__()
        self._parent = parent
        self.set_title('Select Device')
        self.set_content_width(420)
        self.set_content_height(400)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        box.set_margin_top(16)
        box.set_margin_bottom(16)
        box.set_margin_start(20)
        box.set_margin_end(20)

        heading = Gtk.Label(label=f'{len(devices)} devices found')
        heading.add_css_class('title-3')
        heading.set_halign(Gtk.Align.CENTER)
        heading.set_margin_bottom(12)
        box.append(heading)

        list_box = Gtk.ListBox()
        list_box.set_selection_mode(Gtk.SelectionMode.NONE)
        list_box.add_css_class('boxed-list')

        for serial, dev_state, model in devices:
            name = _device_prop(serial, 'ro.product.model') or model or serial
            row = self._make_device_row(serial, name, dev_state)
            list_box.append(row)

        box.append(list_box)
        self.set_child(box)

    def _make_device_row(self, serial: str, name: str, dev_state: str) -> Gtk.Widget:
        row_b = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row_b.set_margin_top(10)
        row_b.set_margin_bottom(10)
        row_b.set_margin_start(12)
        row_b.set_margin_end(12)
        icon = Gtk.Image.new_from_icon_name('phone-symbolic')
        icon.set_pixel_size(28)
        row_b.append(icon)
        vb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        lbl = Gtk.Label(label=name, xalign=0)
        lbl.add_css_class('body')
        vb.append(lbl)
        state_map = {'device': 'Ready', 'unauthorized': 'Accept prompt on phone'}
        sub = Gtk.Label(label=f'{serial}  \u00b7  {state_map.get(dev_state, dev_state)}', xalign=0)
        sub.add_css_class('caption')
        sub.set_opacity(0.55)
        vb.append(sub)
        row_b.append(vb)
        if dev_state == 'device':
            btn = Gtk.Button(label='Connect')
            btn.add_css_class('suggested-action')
            btn.connect('clicked', lambda b, s=serial: (
                self.close(), self._parent._connect_to(s, '')))
            row_b.append(btn)
        return row_b


# ═══════════════════════════════════════════════════════════════════════
#  Application
# ═══════════════════════════════════════════════════════════════════════

class PhoneApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id='com.blok.phone-launcher')
        self.connect('activate', self._activate)

    def _activate(self, app: Adw.Application) -> None:
        win = app.get_active_window()
        if not win:
            win = PhoneWindow(application=app)
        win.present()


if __name__ == '__main__':
    app = PhoneApp()
    sys.exit(app.run(sys.argv))
