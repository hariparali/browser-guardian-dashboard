"""
Browser Guardian — System Tray App
Monitors browser usage time and captures browsing history.

Timer rules:
- Timer only ticks while the browser is actually running.
- If the browser is closed manually → timer pauses.
- If the browser is reopened and time remains → timer resumes.
- If the browser is reopened with 0 time → password dialog shown immediately.
- Timer NEVER auto-restarts; only resets when the parent enters the correct password.
"""
import os
import sys

# ── Dialog-subprocess mode ─────────────────────────────────────────────────────
# BrowserGuardian.exe --dialog <subject> <countdown_secs>
# Runs as a child process to show the lock dialog without conflicting with the
# pystray message loop in the parent process (Tkinter is not safe in threads).
# Exit code: 0 = correct password, 1 = timeout / cancelled.
if len(sys.argv) >= 4 and sys.argv[1] == '--dialog':
    if getattr(sys, 'frozen', False):
        _dlg_base = os.path.dirname(sys.executable)
        sys.path.insert(0, _dlg_base)
    from config import load_config as _load_cfg
    from password_dialog import PasswordDialog as _PwdDlg
    _dlg_cfg    = _load_cfg()
    _dlg_result = [1]

    def _dlg_correct():
        _dlg_result[0] = 0

    _PwdDlg(
        countdown_secs=int(sys.argv[3]),
        on_correct=_dlg_correct,
        on_timeout=lambda: None,
        get_password=lambda: _dlg_cfg['password'],
        subject=sys.argv[2],
    ).show()
    sys.exit(_dlg_result[0])

# ── Hosts-install subprocess mode ───────────────────────────────────────────────
# BrowserGuardian.exe --install-hosts <blocklist.txt>
# Lets setup scripts apply hosts-file SafeSearch/blocklist entries without
# needing a separate system Python install — hosts_manager is already bundled
# in this EXE, so a fresh PC needs nothing else to run this step.
if len(sys.argv) >= 3 and sys.argv[1] == '--install-hosts':
    if getattr(sys, 'frozen', False):
        sys.path.insert(0, os.path.dirname(sys.executable))
    from hosts_manager import install as _install_hosts
    try:
        _install_hosts(sys.argv[2])
        print('Hosts file updated successfully.')
        sys.exit(0)
    except Exception as e:
        print(f'Hosts install failed: {e}')
        sys.exit(1)

# ── Warning-popup subprocess mode ─────────────────────────────────────────────
# BrowserGuardian.exe --warn <subject> <seconds>
# Shows a non-dismissible "save your progress" countdown, then exits. The parent
# process does the actual force-close once this returns. Runs in its own process
# so Tkinter never fights the pystray message loop.
if len(sys.argv) >= 4 and sys.argv[1] == '--warn':
    if getattr(sys, 'frozen', False):
        sys.path.insert(0, os.path.dirname(sys.executable))
    from warning_dialog import WarningDialog as _WarnDlg
    try:
        _WarnDlg(subject=sys.argv[2], countdown_secs=int(sys.argv[3])).show()
    except Exception:
        pass
    sys.exit(0)

# ── Blocked-launch subprocess mode ────────────────────────────────────────────
# Invoked by Windows via the IFEO "Debugger" hook when a LOCKED Roblox exe is
# launched — Windows runs this instead of Roblox, so Roblox never starts. We
# just tell the child it's locked and exit; the real exe path is passed as
# argv[2] but we deliberately do NOT run it.
if len(sys.argv) >= 2 and sys.argv[1] == '--blocked-launch':
    try:
        import tkinter as _tk
        from tkinter import messagebox as _mb
        _r = _tk.Tk()
        _r.withdraw()
        _r.attributes('-topmost', True)
        _mb.showinfo(
            'Roblox Locked',
            'Roblox time is over for today.\n\n'
            'A parent can unlock it from the Browser Guardian tray icon,\n'
            'or it will unlock automatically tomorrow.',
        )
        _r.destroy()
    except Exception:
        pass
    sys.exit(0)

# ── Normal app imports (skipped when running as dialog subprocess) ─────────────
import threading
import time
import json
import queue
import socket
import winreg
import logging
import traceback
import subprocess
import requests
import ctypes
from datetime import datetime, timedelta

# ── Single-instance guard ───────────────────────────────────────────────────
# A double-click plus the startup Run-key entry firing (or two double-clicks)
# can launch two independent tray processes, each with its own timer state —
# they fight over kill_browsers()/kill_roblox() and give inconsistent results.
# A named mutex ensures only one instance ever runs per Windows session.
_SINGLE_INSTANCE_MUTEX_NAME = 'Local\\BrowserGuardianSingleInstance'
_single_instance_mutex = ctypes.windll.kernel32.CreateMutexW(
    None, False, _SINGLE_INSTANCE_MUTEX_NAME
)
if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
    sys.exit(0)

_DEVICE = socket.gethostname()

import pystray
from PIL import Image, ImageDraw

# ── Logging setup ─────────────────────────────────────────────────────────────
if getattr(sys, 'frozen', False):
    _BASE = os.path.dirname(sys.executable)
else:
    _BASE = os.path.dirname(os.path.abspath(__file__))

logging.basicConfig(
    filename=os.path.join(_BASE, 'browser_guardian.log'),
    level=logging.INFO,
    format=f'%(asctime)s [{_DEVICE}] [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
)
# Also mirror to stdout when running from terminal
logging.getLogger().addHandler(logging.StreamHandler(sys.stdout))
log = logging.getLogger(__name__)


def _log_exception(exc_type, exc_value, exc_tb):
    """Log unhandled exceptions to file before the process dies."""
    log.critical('UNHANDLED EXCEPTION:\n%s',
                 ''.join(traceback.format_exception(exc_type, exc_value, exc_tb)))


sys.excepthook = _log_exception
threading.excepthook = lambda args: log.critical(
    'UNHANDLED THREAD EXCEPTION (thread=%s):\n%s',
    args.thread.name if args.thread else '?',
    ''.join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)),
)

from config import load_config, save_config
from db_manager import init_db, insert_urls, get_unsynced, mark_synced, update_classification, get_unclassified
from history_reader import get_new_history
from browser_monitor import (is_browser_running, kill_browsers, is_roblox_running,
                             kill_roblox, force_kill_roblox, get_roblox_procs,
                             roblox_proc_names, _ROBLOX_NAMES)
import roblox_lock
import app_tracker
from app_tracker import UsageTracker, force_close_by_name, PROTECTED as APP_PROTECTED
import youtube_guard
from timer_manager import TimerManager, TimerState
from password_dialog import PasswordDialog
from settings_dialog import SettingsDialog
from cloud_sync import CloudSync
from classifier import classify
from url_watcher import UrlWatcher
from supabase_sync import SupabaseSync
from message_dialog import MessageDialog
from screenshot_manager import capture as take_screenshot
from hosts_manager import is_installed as hosts_is_installed

# ── State ─────────────────────────────────────────────────────────────────────
config = load_config()
if config.get('gemini_api_key'):
    os.environ['GEMINI_API_KEY'] = config['gemini_api_key']


# ── Cloud log mirror ────────────────────────────────────────────────────────
# Mirrors log records to the `device_logs` Supabase table every ~10s, so logs
# can be checked remotely without RDP/physical access to this PC. The local
# file handler set up above remains the fallback source of record.
class CloudLogHandler(logging.Handler):

    def __init__(self, get_config, device_id):
        super().__init__()
        self._get_config = get_config
        self._device_id  = device_id
        self._queue      = queue.Queue()
        threading.Thread(target=self._flush_loop, daemon=True).start()

    def emit(self, record):
        try:
            self._queue.put_nowait({
                'device_id': self._device_id,
                'ts':        datetime.utcnow().isoformat(),
                'level':     record.levelname,
                'message':   self.format(record)[:2000],
            })
        except Exception:
            pass

    def _flush_loop(self):
        while True:
            time.sleep(10)
            self._flush()

    def _flush(self):
        batch = []
        while len(batch) < 200:
            try:
                batch.append(self._queue.get_nowait())
            except queue.Empty:
                break
        if not batch:
            return
        cfg = self._get_config()
        url = cfg.get('supabase_url', '').rstrip('/')
        key = cfg.get('supabase_key', '')
        if not url or not key:
            return
        try:
            requests.post(
                url + '/rest/v1/device_logs', json=batch,
                headers={
                    'apikey': key, 'Authorization': f'Bearer {key}',
                    'Content-Type': 'application/json', 'Prefer': 'return=minimal',
                },
                timeout=5,
            )
        except Exception:
            pass  # Drop silently; local file log is the fallback of record


_cloud_log_handler = CloudLogHandler(lambda: config, _DEVICE)
_cloud_log_handler.setFormatter(logging.Formatter(f'%(asctime)s [{_DEVICE}] [%(levelname)s] %(message)s'))
logging.getLogger().addHandler(_cloud_log_handler)

cloud_sync = CloudSync(lambda: config)
last_history_check = None
tray_icon = None
_dialog_open = False
_dialog_lock = threading.Lock()
# True while the 60s "save your progress" warning is on screen, so the watch
# loop won't force-close Roblox early if it briefly drops out of detection.
_roblox_warning_active = False

_STARTUP_REG_KEY  = r'Software\Microsoft\Windows\CurrentVersion\Run'
_STARTUP_APP_NAME = 'BrowserGuardian'


# ── Icon helpers ──────────────────────────────────────────────────────────────
def _make_icon(color):
    img = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    fill = {
        'green':  (30, 180, 30),
        'orange': (220, 140, 0),
        'red':    (200, 40, 40),
    }.get(color, (30, 180, 30))
    d.ellipse([4, 4, 60, 60], fill=fill)
    d.line([32, 32, 32, 16], fill='white', width=3)
    d.line([32, 32, 44, 38], fill='white', width=3)
    return img


def _set_icon(color):
    try:
        tray_icon.icon = _make_icon(color)
    except Exception:
        pass


# ── Startup registration helpers ──────────────────────────────────────────────
def _get_startup_cmd():
    """Return the command used to launch this script silently (no terminal window)."""
    if getattr(sys, 'frozen', False):
        exe_dir = os.path.dirname(sys.executable)
        # Prefer the VBScript launcher so BrowserGuardian auto-restarts on crash
        launcher = os.path.join(exe_dir, 'launcher.vbs')
        if os.path.exists(launcher):
            return f'"C:\\Windows\\System32\\wscript.exe" "{launcher}"'
        return f'"{sys.executable}"'
    # Running from source — prefer the compiled EXE if it exists
    _src_dir = os.path.dirname(os.path.abspath(__file__))
    _exe = os.path.join(_src_dir, 'dist', 'BrowserGuardian', 'BrowserGuardian.exe')
    if os.path.exists(_exe):
        return f'"{_exe}"'
    pythonw = os.path.join(os.path.dirname(sys.executable), 'pythonw.exe')
    if not os.path.exists(pythonw):
        pythonw = sys.executable
    return f'"{pythonw}" "{os.path.abspath(__file__)}"'


def is_registered_at_startup():
    # Startup can be either the HKCU Run key (non-elevated PCs) or the elevated
    # scheduled task (admin PCs) — treat either as "registered".
    if _elevated_task_exists():
        return True
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _STARTUP_REG_KEY, 0,
                             winreg.KEY_READ)
        winreg.QueryValueEx(key, _STARTUP_APP_NAME)
        winreg.CloseKey(key)
        return True
    except FileNotFoundError:
        return False


def register_startup():
    """Add app to Windows startup via registry (HKCU — no admin needed)."""
    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _STARTUP_REG_KEY, 0,
                         winreg.KEY_SET_VALUE)
    winreg.SetValueEx(key, _STARTUP_APP_NAME, 0, winreg.REG_SZ,
                      _get_startup_cmd())
    winreg.CloseKey(key)


_ELEVATED_TASK_NAME = 'BrowserGuardianElevated'


def _elevated_task_exists():
    """True if the elevated ONLOGON scheduled task is registered."""
    try:
        r = subprocess.run(
            ['schtasks', '/query', '/tn', _ELEVATED_TASK_NAME],
            capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return r.returncode == 0
    except Exception:
        return False


def remove_run_key():
    """Remove ONLY the HKCU Run-key entry. Leaves the scheduled task alone.

    Kept separate from remove_startup() on purpose. Startup used to call a
    combined helper that also deleted the elevated task — so the task launched
    the app and the app immediately deleted the task, meaning nothing started it
    at the NEXT boot. That is the "task not found" problem; never delete the task
    from a normal startup path.
    """
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _STARTUP_REG_KEY, 0,
                             winreg.KEY_SET_VALUE)
        winreg.DeleteValue(key, _STARTUP_APP_NAME)
        winreg.CloseKey(key)
    except FileNotFoundError:
        pass  # Already removed


def remove_elevated_task():
    """Delete the elevated ONLOGON task. ONLY for the kill switch."""
    try:
        subprocess.run(['schtasks', '/delete', '/tn', _ELEVATED_TASK_NAME, '/f'],
                       capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception:
        pass


def remove_startup():
    """Full uninstall of auto-start: Run key AND the elevated task."""
    remove_run_key()
    remove_elevated_task()


def _ensure_elevated_task():
    """Recreate the elevated ONLOGON task if it has gone missing.

    Self-healing: the task has vanished twice in the wild. Our own startup bug
    was the main cause, but AVG on this PC is also known to interfere (it reverts
    the hosts file and stalls WMI), so verify on every start rather than assume.
    Requires elevation; a non-elevated process cannot register /RL HIGHEST.
    """
    if _elevated_task_exists():
        return True
    if not roblox_lock.is_elevated():
        log.warning('[startup] elevated task missing and we are NOT elevated — '
                    'cannot recreate it; run setup as admin to restore auto-start')
        return False
    launcher = os.path.join(_BASE, 'launcher.vbs')
    if not os.path.exists(launcher):
        log.warning('[startup] cannot recreate task: launcher.vbs not found at %s', launcher)
        return False
    user = os.environ.get('USERNAME') or ''
    sysroot = os.environ.get('SystemRoot') or 'C:\\Windows'
    wscript = os.path.join(sysroot, 'System32', 'wscript.exe')
    action  = '"{}" "{}"'.format(wscript, launcher)
    try:
        r = subprocess.run(
            ['schtasks', '/create', '/f', '/tn', _ELEVATED_TASK_NAME,
             '/rl', 'HIGHEST', '/sc', 'ONLOGON', '/ru', user,
             '/tr', action],
            capture_output=True, text=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if r.returncode == 0:
            log.info('[startup] elevated ONLOGON task was MISSING — recreated for %s', user)
            return True
        log.warning('[startup] could not recreate elevated task (rc=%s): %s',
                    r.returncode, (r.stderr or r.stdout or '').strip()[:200])
    except Exception as e:
        log.warning('[startup] recreate elevated task failed: %s', e)
    return False


# ── Password dialog helpers ───────────────────────────────────────────────────
def _show_password_dialog(subject='Browser', on_correct=None, on_timeout=None):
    """Show the lock dialog in a subprocess to avoid Tkinter/pystray thread conflict."""
    global _dialog_open
    with _dialog_lock:
        if _dialog_open:
            return
        _dialog_open = True

    def run():
        global _dialog_open
        try:
            exe = sys.executable  # BrowserGuardian.exe when frozen, python when dev
            result = subprocess.run(
                [exe, '--dialog', subject, str(config['auto_close_seconds'])],
                timeout=config['auto_close_seconds'] + 60,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if result.returncode == 0:
                if on_correct:
                    try:
                        on_correct()
                    except Exception:
                        pass
            else:
                if on_timeout:
                    try:
                        on_timeout()
                    except Exception:
                        pass
        except subprocess.TimeoutExpired:
            log.warning('[password_dialog] subprocess timed out')
            if on_timeout:
                try:
                    on_timeout()
                except Exception:
                    pass
        except Exception as e:
            log.error('[password_dialog] subprocess error: %s', e)
        finally:
            with _dialog_lock:
                _dialog_open = False

    threading.Thread(target=run, daemon=True).start()


# ── Timer / browser event callbacks ──────────────────────────────────────────
def _on_timer_expired():
    log.info('[timer] browser timer expired — killing browser immediately')
    kill_browsers()  # Kill immediately; don't wait for dialog countdown
    _set_icon('red')
    _show_password_dialog(
        subject='Browser',
        on_correct=_on_password_correct,
        on_timeout=lambda: None,  # Browser already killed; nothing more to do
    )


def _on_password_correct():
    log.info('[timer] parent password accepted — starting new browser session')
    timer_mgr.start_new_session()
    _set_icon('green')


def _on_password_timeout():
    # Browser is already killed by _on_timer_expired; this is now a no-op
    _set_icon('red')


# ── Roblox timer callbacks ────────────────────────────────────────────────────
def _run_warning(subject, secs):
    """Block until the countdown warning popup (a subprocess) finishes."""
    try:
        subprocess.run(
            [sys.executable, '--warn', subject, str(secs)],
            timeout=secs + 30,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except Exception as e:
        log.error('[warning_dialog] %s', e)


def _lock_roblox_now():
    """Abruptly force-close Roblox (no dialog) AND block it from relaunching."""
    # Engage the launch-block FIRST. Roblox can relaunch itself the instant it's
    # killed; if we blocked only afterwards, that respawn (started in the gap)
    # would slip through — which is exactly what happened on 2026-09-13. Blocking
    # first means any respawn is stopped at launch. Needs elevation; degrades to
    # kill-on-sight (enforcement loop) if not elevated.
    roblox_lock.engage_lock(set(_ROBLOX_NAMES))
    _killed, names = force_kill_roblox()
    # If the running exe had a name we didn't know statically, block it too.
    extra = set(n.lower() for n in names if n) - set(_ROBLOX_NAMES)
    if extra:
        roblox_lock.engage_lock(set(_ROBLOX_NAMES) | extra)


def _on_roblox_timer_expired():
    warn = int(config.get('roblox_warning_seconds', 60))
    log.info('[timer] roblox timer expired — %ss save warning before force-close', warn)

    def warn_then_lock():
        global _roblox_warning_active
        try:
            if warn > 0:
                _roblox_warning_active = True
                _run_warning('Roblox', warn)
        finally:
            _roblox_warning_active = False
        log.info('[timer] warning elapsed — force-closing roblox + engaging launch-block')
        _lock_roblox_now()

    threading.Thread(target=warn_then_lock, daemon=True).start()


def _on_roblox_password_correct():
    log.info('[timer] parent password accepted — unlocking + starting new roblox session')
    roblox_lock.release_lock()
    roblox_timer_mgr.start_new_session()


# ── Browser state watcher ─────────────────────────────────────────────────────
def _browser_watch_loop():
    was_running = False
    while True:
        try:
            now_running = is_browser_running()
            if now_running and not was_running:
                if timer_mgr.state == TimerState.IDLE:
                    # Very first launch — start fresh session
                    log.info('[browser_watch] browser opened — starting new session (%dm)', config.get('timer_minutes', 30))
                    timer_mgr.start_new_session()
                    _set_icon('green')
                elif timer_mgr.state == TimerState.PAUSED and timer_mgr.get_remaining() > 0:
                    log.info('[browser_watch] browser reopened — resuming (%ds remaining)', timer_mgr.get_remaining())
                    timer_mgr.resume()
                    _set_icon('green')
                elif timer_mgr.is_expired():
                    log.info('[browser_watch] browser reopened after expiry — showing lock dialog')
                    _set_icon('red')
                    kill_browsers()  # Kill immediately if reopened after expiry
                    _show_password_dialog(
                        subject='Browser',
                        on_correct=_on_password_correct,
                        on_timeout=lambda: None,
                    )
            elif not now_running and was_running:
                if timer_mgr.state == TimerState.RUNNING:
                    timer_mgr.pause()
                    _set_icon('orange')
            was_running = now_running
        except Exception as e:
            log.error('[browser_watch] %s', e)
        time.sleep(2)


# ── Roblox state watcher ─────────────────────────────────────────────────────
def _roblox_watch_loop():
    was_running = False
    while True:
        try:
            procs = get_roblox_procs()
            now_running = bool(procs)
            if now_running and not was_running:
                log.info('[roblox_watch] roblox detected: %s (timer state=%s)',
                         roblox_proc_names(procs), roblox_timer_mgr.state)
                if roblox_timer_mgr.state == TimerState.IDLE:
                    roblox_timer_mgr.start_new_session()
                elif roblox_timer_mgr.state == TimerState.PAUSED and roblox_timer_mgr.get_remaining() > 0:
                    roblox_timer_mgr.resume()
                elif roblox_timer_mgr.is_expired():
                    if _roblox_warning_active:
                        # Save-progress warning is on screen — leave Roblox
                        # running until the countdown finishes.
                        pass
                    else:
                        # Already expired + warned. No second warning, no kid
                        # password prompt — just abruptly close and (re)assert
                        # the launch-block. Parent unlocks via tray/dashboard.
                        log.info('[roblox_watch] roblox launched while locked — force-closing')
                        _lock_roblox_now()
            elif not now_running and was_running:
                if roblox_timer_mgr.state == TimerState.RUNNING:
                    roblox_timer_mgr.pause()
            was_running = now_running
        except Exception as e:
            log.error('[roblox_watch] %s', e)
        time.sleep(2)


# ── Enforcement safety-net poll ───────────────────────────────────────────────
def _enforcement_loop():
    """State-based safety net (independent of the edge-triggered watch loops).

    Every `enforcement_interval_secs`, if a timer is EXPIRED but its app is still
    running, force it closed. Catches anything the 2s edge loops miss — a partial
    kill, a process that never fully died, or a kill that raced a fast reopen.
    """
    interval = max(10, int(config.get('enforcement_interval_secs', 30)))
    log.info('[enforce] safety-net poll started (every %ds)', interval)
    while True:
        try:
            if timer_mgr.is_expired() and is_browser_running():
                log.info('[enforce] browser running while time is up — killing')
                kill_browsers()
            # Skip Roblox while the save-progress warning is on screen.
            if (roblox_timer_mgr.is_expired() and not _roblox_warning_active
                    and is_roblox_running()):
                log.info('[enforce] roblox running while time is up — force-closing + lock')
                _lock_roblox_now()
        except Exception as e:
            log.error('[enforce] %s', e)
        time.sleep(interval)


# ── Per-app tracking + limits ─────────────────────────────────────────────────
# Games other than Roblox (Minecraft Education etc.) are handled generically:
# the dashboard lists whatever he actually runs and sets a limit per app, so a
# new game never needs a code change. Roblox keeps its own dedicated timer and
# is excluded in app_tracker, so the two systems cannot fight each other.
def _app_engage_block(exe_name: str):
    """Stop an app relaunching via IFEO. Needs elevation; no-op if we lack it."""
    if exe_name in APP_PROTECTED:
        log.warning('[app_limit] refusing to block protected process %s', exe_name)
        return
    roblox_lock.engage_lock({exe_name})


def _app_release_block(exe_name: str):
    if exe_name in APP_PROTECTED:
        return
    roblox_lock.release_lock({exe_name})


app_usage_tracker = UsageTracker(
    _BASE, lambda: config, _DEVICE,
    run_warning   = _run_warning,          # reuses the Roblox save-warning popup
    force_close   = force_close_by_name,
    engage_block  = _app_engage_block,
    release_block = _app_release_block,
)


def _app_sample_loop():
    """Credit time to every visible app and apply its rule."""
    log.info('[app_limit] usage sampling started (every %ds)', app_tracker.POLL_SECS)
    # First run on a PC: record what is already open without emailing about it,
    # so the parent is not flooded with alerts on day one.
    try:
        first_run = not app_usage_tracker.snapshot()
        if first_run:
            seen = list(app_tracker.visible_apps().keys())
            if seen:
                app_usage_tracker.seed_known(seen)
                log.info('[app_limit] first run — seeded %d existing app(s) silently', len(seen))
    except Exception as e:
        log.warning('[app_limit] seeding failed: %s', e)

    while True:
        try:
            app_usage_tracker.sample_once()
            app_usage_tracker.save_state()
        except Exception as e:
            log.error('[app_limit] sample error: %s', e)
        time.sleep(app_tracker.POLL_SECS)


def _app_sweep_loop():
    """Safety net: catch a restricted app that is running without a visible
    window this cycle (same idea as the Roblox enforcement poll)."""
    interval = max(15, int(config.get('enforcement_interval_secs', 30)))
    while True:
        time.sleep(interval)
        try:
            app_usage_tracker.enforce_sweep()
        except Exception as e:
            log.error('[app_limit] sweep error: %s', e)


def _remote_extend_app(exe_name: str, secs: int):
    app_usage_tracker.grant_extra(exe_name, secs)


def _remote_block_app(exe_name: str):
    """Dashboard "Block": close it AND stop it relaunching."""
    app_usage_tracker.block_now(exe_name)


def _remote_close_app(exe_name: str):
    """Dashboard "Close": close it only, no launch-block. Kept separate so a
    one-off close can never leave a persistent block behind."""
    app_usage_tracker.close_only(exe_name)


def _remote_unblock_app(exe_name: str):
    app_usage_tracker.unblock(exe_name)


def _remote_unblock_all():
    """Panic button: lift every app launch-block this device has applied.

    Matters because a block lives in the registry and is only removed by the
    guardian. If the guardian ever stops starting (it happened on 2026-09-17
    when the scheduled task vanished), this lets the parent clear everything
    from the dashboard without touching the PC.
    """
    released = app_usage_tracker.release_all_blocks()
    log.info('[app_limit] unblock-all released: %s', released or '(nothing blocked)')


# ── UI Automation URL watcher ─────────────────────────────────────────────────
def _block_adult_url(url: str, domain: str, reason: str):
    """Kill the browser and log the blocked attempt."""
    log.warning('[adult_block] %s — %s', domain, reason)
    kill_browsers()
    threading.Thread(
        target=lambda: supabase_sync.push_blocked_attempt(domain, url, reason),
        daemon=True,
    ).start()


def _check_and_block_if_adult(url: str, title: str, domain: str, visited_at: str):
    """Background thread: run Gemini classification; block if adult.

    Blocking happens BEFORE the history write. The write used to come first, so
    a locked history file silently skipped the block (2026-11-27).
    """
    try:
        result = classify(url, title, domain, gemini=True)
    except Exception as e:
        log.error('[adult_check_bg] classify failed: %s', e)
        return
    if result.get('is_flagged') and result.get('category') == 'adult':
        _block_adult_url(url, domain, result.get('reason', 'Adult content (Gemini)'))
    try:
        update_classification(
            url, visited_at,
            1 if result.get('is_flagged') else 0,
            result.get('category', 'unclassified'),
            result.get('reason', ''),
            result.get('severity', 'low'),
        )
    except Exception as e:
        log.error('[adult_check_bg] history update failed (block unaffected): %s', e)


# ── YouTube restrictions ──────────────────────────────────────────────────────
def _block_youtube(url: str, kind: str, reason: str):
    """Close the browser for a YouTube rule hit.

    Shorts are a policy block, not an adult judgement, so they are only logged:
    reporting them to blocked_attempts would email the parent "adult site
    blocked" for every Lego Short. Title and channel hits ARE reported.
    """
    log.warning('[youtube] %s — %s', reason, url[:120])
    kill_browsers()
    if kind in ('title', 'channel'):
        threading.Thread(
            target=lambda: supabase_sync.push_blocked_attempt('youtube.com', url, reason),
            daemon=True,
        ).start()


def _youtube_deep_check(url: str):
    """Background: look up the video's REAL title and channel via oEmbed (the
    window title can still be the previous page's) and block if restricted."""
    try:
        hit = youtube_guard.deep_check(url, config)
        if hit:
            _block_youtube(url, hit[0], hit[1])
    except Exception as e:
        log.error('[youtube] deep check failed: %s', e)


def _on_url_from_watcher(url: str, title: str, domain: str, visited_at: str, is_incognito: bool = False):
    try:
        if is_incognito:
            threading.Thread(
                target=lambda: take_screenshot('incognito'),
                daemon=True,
            ).start()

        # ── Safety checks FIRST. None of these may depend on the history file:
        #    the old order (save, then check) meant a locked DB skipped the
        #    adult check entirely — 118 pages in one afternoon.
        yt_hit = None
        if youtube_guard.is_youtube(url):
            yt_hit = youtube_guard.quick_check(url, title, config)
            if yt_hit:
                _block_youtube(url, yt_hit[0], yt_hit[1])
            elif youtube_guard.video_id(url):
                threading.Thread(target=_youtube_deep_check, args=(url,),
                                 daemon=True).start()

        # Fast classification (no Gemini — instant)
        fast_result = classify(url, title, domain, gemini=False)

        # If fast path already flagged as adult → block now, no need for Gemini
        adult_now = fast_result.get('is_flagged') and fast_result.get('category') == 'adult'
        if adult_now and not yt_hit:
            _block_adult_url(url, domain, fast_result.get('reason', 'Adult content'))

        # For unknown domains, run Gemini check in background
        if not adult_now and fast_result.get('category') == 'unclassified':
            threading.Thread(
                target=_check_and_block_if_adult,
                args=(url, title, domain, visited_at),
                daemon=True,
            ).start()

        # ── History record LAST, and its failure is non-fatal.
        try:
            insert_urls([(
                url, title, domain, visited_at,
                1 if fast_result.get('is_flagged') else 0,
                fast_result.get('category', 'unclassified'),
                fast_result.get('reason', ''),
                fast_result.get('severity', 'low'),
            )])
        except Exception as e:
            log.error('[url_watcher_cb] history insert failed (checks unaffected): %s', e)
    except Exception as e:
        log.error('[url_watcher_cb] %s', e)


url_watcher = UrlWatcher(_on_url_from_watcher)

# ── Supabase remote sync ──────────────────────────────────────────────────────
def _browser_state():
    return timer_mgr.state, timer_mgr.get_remaining()

def _roblox_state():
    return roblox_timer_mgr.state, roblox_timer_mgr.get_remaining()

def _remote_block_browser():
    kill_browsers()
    timer_mgr.force_block()

def _remote_block_roblox():
    roblox_timer_mgr.force_block()
    _lock_roblox_now()  # abrupt close + launch-block

def _extend_browser(secs):
    timer_mgr.add_time(secs)
    # add_time on an EXPIRED timer leaves it PAUSED; the watch loop only resumes
    # on a fresh open. If the app is already running (never closed), resume now
    # so the new time actually starts counting down (and will expire → close).
    if is_browser_running():
        timer_mgr.resume()

def _extend_roblox(secs):
    roblox_lock.release_lock()  # grant time → allow launching again
    roblox_timer_mgr.add_time(secs)
    if is_roblox_running():
        roblox_timer_mgr.resume()

def _remote_show_message(message):
    threading.Thread(target=lambda: MessageDialog(message).show(), daemon=True).start()

supabase_sync = SupabaseSync(lambda: config, _browser_state, _roblox_state)
supabase_sync.set_extend_callbacks(
    extend_browser=_extend_browser,
    extend_roblox=_extend_roblox,
)
supabase_sync.set_action_callbacks(
    block_browser=_remote_block_browser,
    block_roblox=_remote_block_roblox,
    show_message=_remote_show_message,
)
supabase_sync.set_app_callbacks(
    extend_app=_remote_extend_app,
    block_app=_remote_block_app,
    close_app=_remote_close_app,
    unblock_app=_remote_unblock_app,
    unblock_all=_remote_unblock_all,
)
supabase_sync.set_app_tracker(app_usage_tracker)


# ── Background history sync ───────────────────────────────────────────────────
def _history_sync_loop():
    """
    Fast path: insert new URLs immediately with rule-based classification.
    Unknown domains go in as 'unclassified' right away so they appear in
    the dashboard without waiting for Gemini.
    """
    global last_history_check
    while True:
        try:
            raw_entries = get_new_history(last_history_check)
            if raw_entries:
                fast_classified = []
                for url, title, domain, visited_at in raw_entries:
                    result = classify(url, title, domain, gemini=False)
                    fast_classified.append((
                        url, title, domain, visited_at,
                        1 if result.get('is_flagged') else 0,
                        result.get('category', 'unclassified'),
                        result.get('reason', ''),
                        result.get('severity', 'low'),
                    ))
                insert_urls(fast_classified)
                from datetime import datetime
                last_history_check = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')

            unsynced = get_unsynced()
            if unsynced:
                ok, msg = cloud_sync.sync(unsynced)
                if ok:
                    mark_synced([r[0] for r in unsynced])
                else:
                    log.warning('[sync] Upload failed: %s', msg)
        except Exception as e:
            log.error('[history_sync] %s', e)
        time.sleep(30)


def _gemini_classify_loop():
    """
    Slow path: runs in its own thread, picks up unclassified rows and
    upgrades them with Gemini results (rate-limited). Syncs updated rows.
    """
    while True:
        try:
            rows = get_unclassified(limit=50)
            for url, title, domain, visited_at in rows:
                result = classify(url, title, domain, gemini=True)
                if result and result.get('category', 'unclassified') != 'unclassified':
                    update_classification(
                        url, visited_at,
                        1 if result.get('is_flagged') else 0,
                        result.get('category', 'unclassified'),
                        result.get('reason', ''),
                        result.get('severity', 'low'),
                    )
            # Push any newly classified rows to Supabase
            unsynced = get_unsynced()
            if unsynced:
                ok, msg = cloud_sync.sync(unsynced)
                if ok:
                    mark_synced([r[0] for r in unsynced])
        except Exception as e:
            log.error('[gemini_classify] %s', e)
        time.sleep(60)


# ── Timer persistence (survive reboots) ──────────────────────────────────────
# Without this, a reboot reconstructs both timers as IDLE/full — so a child
# could reboot to get a fresh allowance. We snapshot remaining time + date and
# restore today's leftover on startup instead of granting a new session.
_TIMER_STATE_FILE = os.path.join(_BASE, 'timer_state.json')


def _save_timer_state():
    try:
        data = {
            'date':              datetime.now().date().isoformat(),
            'browser_state':     timer_mgr.state,
            'browser_remaining': timer_mgr.get_remaining(),
            'roblox_state':      roblox_timer_mgr.state,
            'roblox_remaining':  roblox_timer_mgr.get_remaining(),
        }
        with open(_TIMER_STATE_FILE, 'w') as f:
            json.dump(data, f)
    except Exception as e:
        log.debug('[persist] save failed: %s', e)


def _load_timer_state():
    """Restore today's leftover time on startup. Only applies if the saved
    snapshot is from today; a new day falls through to the normal fresh/nightly
    allowance."""
    try:
        with open(_TIMER_STATE_FILE) as f:
            data = json.load(f)
    except Exception:
        return
    if data.get('date') != datetime.now().date().isoformat():
        return  # Stale (previous day) — let nightly/catch-up grant full time
    timer_mgr.restore_state(data.get('browser_state', 'idle'),
                            int(data.get('browser_remaining', 0)))
    roblox_timer_mgr.restore_state(data.get('roblox_state', 'idle'),
                                   int(data.get('roblox_remaining', 0)))
    log.info('[persist] restored today\'s timers — browser=%ss%s roblox=%ss%s',
             timer_mgr.get_remaining(), ' (expired)' if timer_mgr.is_expired() else '',
             roblox_timer_mgr.get_remaining(), ' (expired)' if roblox_timer_mgr.is_expired() else '')


def _timer_persist_loop():
    while True:
        time.sleep(15)
        _save_timer_state()


# ── Nightly reset ────────────────────────────────────────────────────────────
_RESET_FILE = os.path.join(_BASE, 'last_reset.txt')

def _midnight_reset_loop():
    """
    Reset both timers to daily allowance at midnight.
    On startup, if the last recorded reset was before today (laptop was off
    at midnight), do a catch-up reset immediately so each day starts fresh.
    """
    def _do_reset():
        timer_mgr.reset_to_idle()
        roblox_timer_mgr.reset_to_idle()
        roblox_lock.release_lock()  # new day → Roblox is allowed to launch again
        try:
            # New day: zero per-app usage and lift every app block we applied.
            app_usage_tracker.reset_for_new_day()
        except Exception as e:
            log.warning('[midnight_reset] app tracker reset failed: %s', e)
        today_str = datetime.now().date().isoformat()
        try:
            with open(_RESET_FILE, 'w') as f:
                f.write(today_str)
        except Exception:
            pass
        log.info('[midnight_reset] timers reset (%s)', today_str)
        _save_timer_state()  # capture the fresh full-allowance snapshot for today
        threading.Thread(target=supabase_sync.cleanup_old_logs, daemon=True).start()

    # ── Catch-up: did we miss midnight while the laptop was off? ──────────
    today = datetime.now().date()
    last_reset = None
    try:
        with open(_RESET_FILE) as f:
            last_reset = datetime.strptime(f.read().strip(), '%Y-%m-%d').date()
    except Exception:
        pass

    if last_reset is None or last_reset < today:
        log.info('[midnight_reset] catch-up reset (last=%s, today=%s)', last_reset, today)
        _do_reset()

    # ── Then sleep until each midnight ────────────────────────────────────
    while True:
        now = datetime.now()
        midnight = (now + timedelta(days=1)).replace(
            hour=0, minute=0, second=5, microsecond=0
        )
        sleep_secs = (midnight - now).total_seconds()
        log.info('[midnight_reset] next midnight reset in %.0f seconds', sleep_secs)
        time.sleep(sleep_secs)
        _do_reset()


# ── Kill switch ───────────────────────────────────────────────────────────────
def _do_kill_switch(remove_from_startup: bool):
    """
    Stops all monitoring, optionally removes from Windows startup, then exits.
    Called only after password has been verified.
    """
    import tkinter as tk
    from tkinter import messagebox

    # 1. Stop all background activity
    timer_mgr.stop()
    url_watcher.stop()
    supabase_sync.stop()
    roblox_lock.release_lock()  # don't leave Roblox blocked after we exit
    try:
        # Never leave an app blocked by a guardian that is no longer running —
        # otherwise that game stays unlaunchable with nothing to unblock it.
        for _exe in app_usage_tracker.rules():
            _app_release_block(_exe)
    except Exception as e:
        log.warning('[kill_switch] releasing app blocks failed: %s', e)

    # 2. Remove from Windows startup registry if requested
    if remove_from_startup:
        remove_startup()

    # 3. Hide the tray icon
    try:
        tray_icon.stop()
    except Exception:
        pass

    # 4. Show confirmation then exit
    root = tk.Tk()
    root.withdraw()
    msg = 'Browser Guardian has been stopped.'
    if remove_from_startup:
        msg += '\nIt will NOT restart on next login.'
    else:
        msg += '\nIt will restart automatically on next login.'
    messagebox.showinfo('Browser Guardian — Stopped', msg)
    root.destroy()

    os._exit(0)


def action_kill_switch(icon, item):
    """Tray menu: Kill Switch — asks for password, then shows options."""
    import tkinter as tk
    from tkinter import ttk, messagebox

    def run():
        root = tk.Tk()
        root.title('Browser Guardian — Kill Switch')
        root.geometry('400x260')
        root.resizable(False, False)
        root.attributes('-topmost', True)
        root.eval('tk::PlaceWindow . center')

        frame = ttk.Frame(root, padding=24)
        frame.pack(fill='both', expand=True)

        ttk.Label(frame, text='Kill Switch', font=('Segoe UI', 13, 'bold'),
                  foreground='#c62828').pack(anchor='w')
        ttk.Label(frame,
                  text='Enter the parent password to stop all monitoring.',
                  font=('Segoe UI', 9), wraplength=340).pack(anchor='w', pady=(4, 12))

        pwd_var = tk.StringVar()
        entry = ttk.Entry(frame, textvariable=pwd_var, show='*',
                          font=('Segoe UI', 12), width=26)
        entry.pack(pady=(0, 8))
        entry.focus_set()

        remove_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            frame,
            text='Also remove from Windows startup\n(app will not restart on next login)',
            variable=remove_var,
        ).pack(anchor='w', pady=(0, 12))

        status_var = tk.StringVar()
        ttk.Label(frame, textvariable=status_var,
                  foreground='red', font=('Segoe UI', 9)).pack()

        def confirm():
            if pwd_var.get() == config['password']:
                root.destroy()
                _do_kill_switch(remove_from_startup=remove_var.get())
            else:
                status_var.set('Incorrect password.')
                pwd_var.set('')

        entry.bind('<Return>', lambda _: confirm())
        btn_frame = tk.Frame(frame)
        btn_frame.pack(pady=10)
        ttk.Button(btn_frame, text='Stop Browser Guardian', command=confirm).pack(side='left', padx=6)
        ttk.Button(btn_frame, text='Cancel', command=root.destroy).pack(side='left', padx=6)
        root.protocol('WM_DELETE_WINDOW', root.destroy)
        root.after(100, root.focus_force)
        root.mainloop()

    threading.Thread(target=run, daemon=True).start()


# ── Other tray menu actions ───────────────────────────────────────────────────
def action_status(icon, item):
    def run():
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        startup = 'Yes' if is_registered_at_startup() else 'No'
        # Top apps used today, so the parent can sanity-check tracking on the
        # machine itself without opening the dashboard.
        try:
            apps = app_usage_tracker.snapshot()[:6]
            if apps:
                lines = []
                for a in apps:
                    exe = a['exe_name']
                    lim = app_usage_tracker.limit_secs(exe)
                    used_m = a['seconds_used'] // 60
                    if lim:
                        lines.append(f"{a['display_name']}: {used_m}m / {lim // 60}m")
                    else:
                        lines.append(f"{a['display_name']}: {used_m}m")
                apps_txt = '\n'.join(lines)
            else:
                apps_txt = '(nothing tracked yet)'
        except Exception as e:
            apps_txt = f'(error: {e})'
        messagebox.showinfo(
            'Browser Guardian',
            f'--- Browser ---\n'
            f'State:     {timer_mgr.state}\n'
            f'Remaining: {timer_mgr.get_remaining_str()}\n\n'
            f'--- Roblox ---\n'
            f'State:     {roblox_timer_mgr.state}\n'
            f'Remaining: {roblox_timer_mgr.get_remaining_str()}\n\n'
            f'--- Apps today ---\n'
            f'{apps_txt}\n\n'
            f'Run at startup: {startup}'
        )
        root.destroy()
    threading.Thread(target=run, daemon=True).start()


def action_toggle_startup(icon, item):
    def do_toggle():
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        if is_registered_at_startup():
            remove_startup()
            messagebox.showinfo('Startup', 'Removed from Windows startup.')
        else:
            register_startup()
            messagebox.showinfo('Startup', 'Added to Windows startup.')
        root.destroy()

    # Password-gated: otherwise the child could disable auto-start.
    _gate_with_password(
        'Startup (Parent)',
        'Enter the parent password to change the startup setting.',
        lambda: threading.Thread(target=do_toggle, daemon=True).start(),
    )


def _gate_with_password(title, subtitle, on_ok):
    """Show a password prompt; run on_ok() only if the parent password matches.

    Used to protect tray actions a child must not reach (Settings, Startup).
    """
    def run():
        import tkinter as tk
        from tkinter import ttk
        root = tk.Tk()
        root.title(title)
        root.geometry('380x185')
        root.resizable(False, False)
        root.attributes('-topmost', True)
        root.eval('tk::PlaceWindow . center')

        frame = ttk.Frame(root, padding=24)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text=title, font=('Segoe UI', 13, 'bold')).pack(anchor='w')
        ttk.Label(frame, text=subtitle, font=('Segoe UI', 9),
                  wraplength=320).pack(anchor='w', pady=(4, 12))

        pwd_var = tk.StringVar()
        entry = ttk.Entry(frame, textvariable=pwd_var, show='*',
                          font=('Segoe UI', 12), width=26)
        entry.pack(pady=(0, 8))
        entry.focus_set()
        status_var = tk.StringVar()
        ttk.Label(frame, textvariable=status_var, foreground='red',
                  font=('Segoe UI', 9)).pack()

        def confirm():
            if pwd_var.get() == config['password']:
                root.destroy()
                try:
                    on_ok()
                except Exception as e:
                    log.error('[password_gate] on_ok failed: %s', e)
            else:
                status_var.set('Incorrect password.')
                pwd_var.set('')

        entry.bind('<Return>', lambda _: confirm())
        btns = tk.Frame(frame)
        btns.pack(pady=10)
        ttk.Button(btns, text='OK', command=confirm).pack(side='left', padx=6)
        ttk.Button(btns, text='Cancel', command=root.destroy).pack(side='left', padx=6)
        root.protocol('WM_DELETE_WINDOW', root.destroy)
        root.after(100, root.focus_force)
        root.mainloop()

    threading.Thread(target=run, daemon=True).start()


def action_unlock_roblox(icon, item):
    """Tray menu: parent enters password → release launch-block + fresh session."""
    def run():
        import tkinter as tk
        from tkinter import ttk
        root = tk.Tk()
        root.title('Unlock Roblox')
        root.geometry('380x200')
        root.resizable(False, False)
        root.attributes('-topmost', True)
        root.eval('tk::PlaceWindow . center')

        frame = ttk.Frame(root, padding=24)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='Unlock Roblox', font=('Segoe UI', 13, 'bold')).pack(anchor='w')
        ttk.Label(frame, text='Enter the parent password to allow Roblox again '
                  'and start a fresh session.', font=('Segoe UI', 9),
                  wraplength=320).pack(anchor='w', pady=(4, 12))

        pwd_var = tk.StringVar()
        entry = ttk.Entry(frame, textvariable=pwd_var, show='*',
                          font=('Segoe UI', 12), width=26)
        entry.pack(pady=(0, 8))
        entry.focus_set()
        status_var = tk.StringVar()
        ttk.Label(frame, textvariable=status_var, foreground='red',
                  font=('Segoe UI', 9)).pack()

        def confirm():
            if pwd_var.get() == config['password']:
                root.destroy()
                log.info('[unlock_roblox] parent unlocked Roblox from tray')
                roblox_lock.release_lock()
                roblox_timer_mgr.start_new_session()
            else:
                status_var.set('Incorrect password.')
                pwd_var.set('')

        entry.bind('<Return>', lambda _: confirm())
        btns = tk.Frame(frame)
        btns.pack(pady=10)
        ttk.Button(btns, text='Unlock', command=confirm).pack(side='left', padx=6)
        ttk.Button(btns, text='Cancel', command=root.destroy).pack(side='left', padx=6)
        root.protocol('WM_DELETE_WINDOW', root.destroy)
        root.after(100, root.focus_force)
        root.mainloop()

    threading.Thread(target=run, daemon=True).start()


def action_settings(icon, item):
    def open_settings():
        def on_save(new_cfg):
            global config
            config.update(new_cfg)
            save_config(config)
        dialog = SettingsDialog(config, on_save)
        threading.Thread(target=dialog.show, daemon=True).start()

    # Password-gated: otherwise the child could raise their own time limit.
    _gate_with_password(
        'Settings (Parent)',
        'Enter the parent password to open Settings.',
        open_settings,
    )


# ── Tray setup ────────────────────────────────────────────────────────────────
def on_tray_ready(icon):
    icon.visible = True
    try:
        init_db()
    except Exception as e:
        # History is a record, not a safety control: never let it stop startup.
        log.error('[startup] history database init failed: %s', e)
    log.info('[startup] elevated=%s roblox_locked=%s',
             roblox_lock.is_elevated(), roblox_lock.is_locked())
    # YouTube Strict Restricted Mode + Shorts URL block, re-applied on every
    # start so it holds even if setup never ran these steps on this PC.
    try:
        applied = youtube_guard.apply_browser_policies(config)
        log.info('[startup] YouTube policies applied for %s (restricted=%s, block_shorts=%s)',
                 applied or 'none', config.get('youtube_restricted_mode', True),
                 config.get('youtube_block_shorts', True))
    except Exception as e:
        log.warning('[startup] YouTube policies failed: %s', e)
    # Restore today's leftover time BEFORE the watch loops start, so a reboot
    # can't hand out a fresh allowance.
    _load_timer_state()
    # Startup registration:
    #   - If the elevated ONLOGON scheduled task exists, it already launches us
    #     as admin at login. Also having the HKCU Run-key entry would start a
    #     SECOND, non-elevated instance that could win the single-instance mutex
    #     first and leave us un-elevated. So drop the Run key in that case.
    #   - Otherwise keep the Run-key entry (points to launcher.vbs for crash
    #     auto-restart) as before.
    try:
        # Make sure the elevated task still exists (recreating it if something
        # removed it) BEFORE deciding what to do with the Run key — otherwise a
        # missing task plus a dropped Run key leaves nothing to start us.
        have_task = _ensure_elevated_task()
        if have_task:
            # Drop ONLY the redundant Run key. Deleting the task here is what
            # used to break auto-start at the next boot.
            remove_run_key()
            log.info('[startup] elevated task present — HKCU Run-key disabled')
        else:
            register_startup()
            log.warning('[startup] no elevated task — falling back to Run key '
                        '(NOT elevated: Roblox kill + launch-block will not work)')
    except Exception as e:
        log.warning('[startup] could not update startup registration: %s', e)
    if not hosts_is_installed():
        log.warning('[startup] hosts file blocking NOT installed — run install.bat as admin')
    else:
        log.info('[startup] hosts file blocking active')
    threading.Thread(target=_browser_watch_loop,    daemon=True).start()
    threading.Thread(target=_roblox_watch_loop,     daemon=True).start()
    threading.Thread(target=_enforcement_loop,      daemon=True).start()
    threading.Thread(target=_history_sync_loop,     daemon=True).start()
    threading.Thread(target=_gemini_classify_loop,  daemon=True).start()
    threading.Thread(target=_midnight_reset_loop,   daemon=True).start()
    threading.Thread(target=_timer_persist_loop,    daemon=True).start()
    threading.Thread(target=_app_sample_loop,       daemon=True).start()
    threading.Thread(target=_app_sweep_loop,        daemon=True).start()
    url_watcher.start()
    supabase_sync.start()


# ── Boot ──────────────────────────────────────────────────────────────────────
timer_mgr        = TimerManager(_on_timer_expired,        lambda: config, timer_key='timer_minutes')
roblox_timer_mgr = TimerManager(_on_roblox_timer_expired, lambda: config, timer_key='roblox_timer_minutes')

menu = pystray.Menu(
    pystray.MenuItem('Status / Time Remaining', action_status),
    pystray.MenuItem('Unlock Roblox (Parent)',  action_unlock_roblox),
    pystray.MenuItem('Settings',                action_settings),
    pystray.MenuItem(
        lambda item: 'Disable Startup' if is_registered_at_startup() else 'Enable Startup',
        action_toggle_startup,
    ),
    pystray.Menu.SEPARATOR,
    pystray.MenuItem('Kill Switch (Stop Everything)', action_kill_switch),
)

tray_icon = pystray.Icon(
    name='BrowserGuardian',
    icon=_make_icon('green'),
    title='Browser Guardian',
    menu=menu,
)

tray_icon.run(on_tray_ready)
