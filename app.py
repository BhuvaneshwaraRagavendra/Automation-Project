"""
Contact Automation Flask Application
Web interface for the contact automation system using modular components.
"""

import os
import sys
import io
import csv
import glob
import json
import time
import shutil
import tempfile
import threading
import queue
import logging
from logging.handlers import RotatingFileHandler
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any

from flask import Flask, request, jsonify, render_template, send_from_directory
from flask_cors import CORS, cross_origin
from flask_socketio import SocketIO
from werkzeug.utils import secure_filename

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from contact_page_helper.main import ContactAutomationManager

# ──────────────────────────────────────────────────────────────────────────────
# Flask / SocketIO setup
# ──────────────────────────────────────────────────────────────────────────────
app = Flask(__name__, static_folder='static', template_folder='templates')
app.config['SECRET_KEY'] = 'contact-automation-secret-key'
app.config['UPLOAD_FOLDER'] = 'uploads'
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024   # 16 MB

CORS(app, origins='*', supports_credentials=True)
socketio = SocketIO(app, cors_allowed_origins='*', async_mode='threading')

os.makedirs('uploads',  exist_ok=True)
os.makedirs('results',  exist_ok=True)
os.makedirs('static',   exist_ok=True)
os.makedirs('templates', exist_ok=True)


# ──────────────────────────────────────────────────────────────────────────────
# Chrome temp-profile cleanup
# ──────────────────────────────────────────────────────────────────────────────
def _cleanup_stale_chrome_profiles(max_age_secs: int = 3600):
    """
    Remove Chrome user-data-dir temp folders created by previous runs.

    Each driver creation calls tempfile.mkdtemp(prefix='chrome_w<id>_') in
    main.py.  When a driver is force-killed (timeout, process crash, etc.)
    the OS holds file locks and shutil.rmtree silently fails — leaving orphaned
    directories in %TEMP%.  After thousands of URLs these fill the disk.

    We delete any chrome_w* directory that is older than `max_age_secs`
    (default 1 hour) — old enough that no live driver can still be using it.
    Called once at startup and periodically by the automation worker.
    """
    temp_root = tempfile.gettempdir()
    pattern   = os.path.join(temp_root, 'chrome_w*')
    removed   = 0
    now       = time.time()
    for d in glob.glob(pattern):
        try:
            if os.path.isdir(d) and (now - os.path.getmtime(d)) > max_age_secs:
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
        except Exception:
            pass
    if removed:
        print(f'[startup] Cleaned {removed} stale Chrome temp profile(s) from {temp_root}')


def _kill_orphan_chrome_processes():
    """
    Kill Chrome processes that belong to our automation but have no active driver.
    Called periodically during long runs (20K+ URLs) to prevent memory exhaustion.
    On Windows, uses taskkill to find chrome.exe processes with our user-data-dir pattern.
    """
    try:
        import subprocess
        # Find chrome.exe processes whose command line contains our temp dir prefix
        # This is safer than killing ALL chrome.exe — only targets our automation instances
        result = subprocess.run(
            ['wmic', 'process', 'where',
             "name='chrome.exe' and commandline like '%chrome_w%'",
             'get', 'processid'],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            pids = []
            for line in result.stdout.strip().split('\n'):
                line = line.strip()
                if line.isdigit():
                    pids.append(line)
            if len(pids) > 20:  # only clean up if there are many orphans
                # Keep the most recent 6 (2 per worker × 3 workers)
                # Kill the rest — they're orphans from timed-out/crashed drivers
                orphans = pids[:-6]
                for pid in orphans:
                    try:
                        subprocess.call(
                            ['taskkill', '/F', '/PID', pid],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=3,
                        )
                    except Exception:
                        pass
                if orphans:
                    logger.info(f'Killed {len(orphans)} orphan Chrome processes')
    except Exception:
        pass  # WMIC not available or other OS — skip silently


# Run at import time — clear debris from any previous crashed run
_cleanup_stale_chrome_profiles()


# ──────────────────────────────────────────────────────────────────────────────
# Shared state
# ──────────────────────────────────────────────────────────────────────────────
automation_status: Dict[str, Any] = {
    'status':         'idle',
    'progress':       0,
    'processed':      0,
    'total':          0,
    'success':        0,
    'failed':         0,
    'current_url':    None,
    'current_action': '',
}

processing_threads: List[threading.Thread] = []
stop_requested    = False
current_stop_flag: threading.Event = threading.Event()
user_data:         Dict[str, Any]  = {}
uploaded_csv_path: str             = ''
processing_lock    = threading.Lock()
website_queue      = queue.Queue()
active_workers     = 0

# Per-URL status dict — O(1) updates, capped at 100 for WebSocket payload size
_ws_status:         Dict[str, Any] = {}

# Per-run CSV paths (set by start_automation)
_progress_csv_path: str = ''
_failed_csv_path:   str = ''
_success_csv_path:  str = ''

# ──────────────────────────────────────────────────────────────────────────────
# Logging
# ──────────────────────────────────────────────────────────────────────────────
_log_handler = RotatingFileHandler(
    'contact_automation_app.log',
    maxBytes=10 * 1024 * 1024,
    backupCount=5,
    encoding='utf-8',
)
_log_handler.setFormatter(logging.Formatter(
    '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
))
# Build a UTF-8–safe StreamHandler so Windows cp1252 consoles don't choke
# on Unicode characters (emoji, non-Latin scripts) in log messages.
try:
    _utf8_stream = io.TextIOWrapper(
        sys.stdout.buffer, encoding='utf-8', errors='replace', line_buffering=True
    )
    _stream_handler = logging.StreamHandler(_utf8_stream)
except AttributeError:
    # stdout has no .buffer (e.g. inside some GUI runners) — fall back gracefully
    _stream_handler = logging.StreamHandler(sys.stdout)

_stream_handler.setFormatter(logging.Formatter(
    '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
))

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[_log_handler, _stream_handler],
)
logger = logging.getLogger(__name__)

# Errors that should NOT trigger a retry (permanent / structural failures)
_PERMANENT_ERRORS = (
    'no contact page found',
    'mailto-only contact',
    'non-navigable url',
    'form bot detected',
    'no form',
    'no fields',
    'parked',
    'expired domain',
    'ip-blocked',
    'sgcaptcha',
    'dns resolution failed',
    'domain unreachable',
    'cloudflare',
    'bot-protection',
    'http error page',
    'contact finder timeout',
    'marketplace',
    'suspended',
    'fill failed',
    'submit failed',
    'captcha detected',
)

# ──────────────────────────────────────────────────────────────────────────────
# Routes
# ──────────────────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    """Serve the main interface."""
    return render_template('index.html')


@app.route('/static/<path:filename>')
def serve_static(filename):
    """Serve static files."""
    return send_from_directory('static', filename)


@app.route('/api/status', methods=['GET'])
@cross_origin(supports_credentials=True)
def get_status():
    """Get current automation status."""
    return jsonify(automation_status)


@app.route('/api/business-info', methods=['GET', 'POST', 'OPTIONS'])
@cross_origin(supports_credentials=True)
def set_business_info():
    global user_data   # must be first — Python requires global before any use of the name
    if request.method == 'OPTIONS':
        return '', 200
    if request.method == 'GET':
        return jsonify(user_data)
    data = request.json
    if not data:
        return jsonify({'success': False, 'error': 'No data provided'}), 400

    try:
        cleaned = {}
        for k, v in data.items():
            cleaned[k] = str(v).replace('\r', '').strip() if v else ''

        # Validate required fields
        for field in ('email', 'message'):
            if not cleaned.get(field):
                return jsonify({'success': False, 'error': f'Missing field: {field}'}), 400

        # Ensure phone has a sane fallback
        if not cleaned.get('phone'):
            cleaned['phone'] = '+1234567890'

        # Build fullName from first + last if not provided directly
        if not cleaned.get('fullName'):
            first = cleaned.get('firstName', '')
            last  = cleaned.get('lastName', '')
            cleaned['fullName'] = f"{first} {last}".strip() or cleaned.get('fullName', '')

        # Strip app_password from non-email fields (security)
        for key in ('app_password', 'app_password_clean'):
            cleaned.pop(key, None)

        user_data = cleaned
        return jsonify({'success': True, 'message': 'Information saved accurately'})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400


@app.route('/api/upload-csv', methods=['POST', 'OPTIONS'])
@cross_origin(supports_credentials=True)
def upload_csv():
    """Upload CSV file with website URLs."""
    global uploaded_csv_path

    if request.method == 'OPTIONS':
        return '', 200

    try:
        if 'file' not in request.files:
            return jsonify({'success': False, 'error': 'No file uploaded'}), 400

        f = request.files['file']
        if not f.filename:
            return jsonify({'success': False, 'error': 'No file selected'}), 400
        if not f.filename.endswith('.csv'):
            return jsonify({'success': False, 'error': 'File must be a CSV'}), 400

        filename    = secure_filename(f.filename)
        filepath    = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        uploaded_csv_path = filepath
        f.save(filepath)

        websites = read_websites_from_csv(filepath)
        if not websites:
            return jsonify({'success': False, 'error': 'No valid URLs found in CSV'}), 400

        logger.info(f'CSV uploaded: {len(websites)} websites found')
        return jsonify({
            'success': True,
            'message': f'CSV uploaded successfully. Found {len(websites)} websites.',
            'count':   len(websites),
        })
    except Exception as e:
        logger.error(f'Error uploading CSV: {e}')
        return jsonify({'success': False, 'error': str(e)}), 500


def read_websites_from_csv(filepath: str) -> List[str]:
    """Read URLs from CSV file, deduplicate while preserving order."""
    websites = []
    seen     = set()
    total    = 0
    try:
        with open(filepath, 'r', encoding='utf-8') as fh:
            reader = csv.reader(fh)
            for row in reader:
                if not row:
                    continue
                url = row[0].strip()
                if not url or url.startswith('#'):
                    continue
                total += 1
                if url not in seen:
                    seen.add(url)
                    websites.append(url)
        dupes = total - len(websites)
        logger.info(f'CSV: {len(websites)} unique URLs ({dupes} duplicates removed)')
    except Exception as e:
        logger.error(f'Error reading CSV: {e}')
    return websites


# ──────────────────────────────────────────────────────────────────────────────
# Driver helpers
# ──────────────────────────────────────────────────────────────────────────────

def _reset_driver_state(driver):
    """
    Prepare driver for the NEXT site:
      1. Close any stray tabs/windows the previous site opened.
      2. Stop any still-loading resources.
      3. Clear localStorage/sessionStorage to avoid cross-site leakage.
      4. Delete cookies.

    Entire operation is wrapped in a 5s thread timeout — if any Selenium call
    hangs (e.g. switching to a dead tab), we bail out and let the caller
    recreate the driver rather than freezing the worker forever.
    """
    _done = threading.Event()
    def _do_reset():
        try:
            handles = driver.window_handles
            if len(handles) > 1:
                main = handles[0]
                for h in handles[1:]:
                    try:
                        driver.switch_to.window(h)
                        driver.close()
                    except Exception:
                        pass
                driver.switch_to.window(main)
        except Exception:
            pass
        try:
            driver.execute_script('window.stop();')
        except Exception:
            pass
        try:
            driver.execute_script(
                'try{window.localStorage.clear();}catch(e){}'
                'try{window.sessionStorage.clear();}catch(e){}'
            )
        except Exception:
            pass
        try:
            driver.delete_all_cookies()
        except Exception:
            pass
        _done.set()

    t = threading.Thread(target=_do_reset, daemon=True)
    t.start()
    t.join(timeout=5)
    if not _done.is_set():
        logger.warning('_reset_driver_state timed out after 5s — driver may need recreation')


def _close_stray_tabs(driver):
    """
    Close any tabs/windows opened by the site, keep only the first handle.
    Wrapped in 3s timeout — a dead tab can hang switch_to.window() forever.
    """
    _done = threading.Event()
    def _do_close():
        try:
            handles = driver.window_handles
            if len(handles) > 1:
                main = handles[0]
                for h in handles[1:]:
                    try:
                        driver.switch_to.window(h)
                        driver.close()
                    except Exception:
                        pass
                driver.switch_to.window(main)
        except Exception:
            pass
        _done.set()

    t = threading.Thread(target=_do_close, daemon=True)
    t.start()
    t.join(timeout=3)
    if not _done.is_set():
        logger.warning('_close_stray_tabs timed out after 3s')


# ──────────────────────────────────────────────────────────────────────────────
# CSV helpers
# ──────────────────────────────────────────────────────────────────────────────

def _csv_append(filepath: str, row: Dict[str, Any]):
    """Append a single row to a CSV, writing the header if the file is new."""
    try:
        p        = Path(filepath)
        is_new   = not p.exists()
        with open(filepath, 'a', newline='', encoding='utf-8') as fh:
            writer = csv.DictWriter(fh, fieldnames=row.keys())
            if is_new:
                writer.writeheader()
            writer.writerow(row)
    except Exception as e:
        logger.error(f'CSV write error ({filepath}): {e}')


def _append_progress(result: Dict[str, Any]):
    """Write every result (success + failed) to the all-results CSV."""
    _csv_append(_progress_csv_path, {
        'url':         result.get('url', ''),
        'success':     result.get('success', False),
        'error':       result.get('error', ''),
        'contact_url': result.get('contact_url', ''),
        'timestamp':   datetime.now().isoformat(),
    })


def _append_failed(result: Dict[str, Any]):
    """Append a failed URL to the failed-only CSV (can be re-uploaded for retry)."""
    _csv_append(_failed_csv_path, {
        'url':         result.get('url', ''),
        'error':       result.get('error', 'unknown'),
        'contact_url': result.get('contact_url', ''),
        'timestamp':   datetime.now().isoformat(),
    })


def _append_success(result: Dict[str, Any]):
    """Append a successful URL to the success-only CSV."""
    _csv_append(_success_csv_path, {
        'url':         result.get('url', ''),
        'contact_url': result.get('contact_url', ''),
        'timestamp':   datetime.now().isoformat(),
    })


# ──────────────────────────────────────────────────────────────────────────────
# WebSocket status emit
# ──────────────────────────────────────────────────────────────────────────────

def _update_ws_status(url: str, entry: dict):
    """
    Update a URL's WebSocket status entry and move it to the END of _ws_status so
    that the most recently updated entries always appear last.  This means the
    [-100:] slice in _emit_status() returns the 100 most recently active URLs
    rather than an arbitrary 100 from the CSV tail.
    Must be called inside processing_lock.

    Memory cap: prune completed entries beyond 500 to prevent O(20K) memory usage.
    Active/processing entries are never pruned.
    """
    _ws_status.pop(url, None)   # remove from current position (any insertion order)
    _ws_status[url] = entry     # re-insert at end → becomes most-recent

    # Prune old completed entries to cap memory at ~500 entries
    if len(_ws_status) > 500:
        # Remove the oldest 200 completed entries (keep processing ones)
        to_remove = []
        for _url, _entry in list(_ws_status.items()):
            if len(to_remove) >= 200:
                break
            status = _entry.get('status', '')
            if status in ('completed', 'failed'):
                to_remove.append(_url)
        for _url in to_remove:
            _ws_status.pop(_url, None)


def _emit_status():
    """Emit automation_status with only the 100 most recently active entries.
    Keeps WebSocket payload small for 20k+ URL runs."""
    try:
        # _ws_status is dict[url → status_dict] kept in recency order via
        # _update_ws_status().  list(.items())[-100:] gives the 100 most recently
        # updated URLs as (url, status_dict) pairs which dict() can reconstruct.
        recent = dict(list(_ws_status.items())[-100:])
        socketio.emit('status_update', {
            **automation_status,
            'website_statuses': recent,
        })
    except Exception:
        pass


# ──────────────────────────────────────────────────────────────────────────────
# Worker thread
# ──────────────────────────────────────────────────────────────────────────────

def _driver_is_alive(driver) -> bool:
    """
    Quick health-check: return True if the driver process is still responsive.
    Uses a thread with 5-second timeout so a hung driver doesn't block the worker
    indefinitely (execute_script has no built-in timeout and can block forever
    on a driver that's stuck in a syscall but hasn't crashed).
    """
    if driver is None:
        return False
    _alive = [False]
    def _check(_d=driver, _box=_alive):
        try:
            _d.execute_script("return 1;")
            _box[0] = True
        except Exception:
            pass
    t = threading.Thread(target=_check, daemon=True)
    t.start()
    t.join(timeout=5)
    return _alive[0]


def _safe_quit_driver(driver):
    """
    Quit driver and clean up its temp profile directory (non-fatal).
    Force-kills the Chrome process if driver.quit() fails or hangs.
    Without this, zombie Chrome processes accumulate over 20K+ URL runs
    and exhaust system memory.
    """
    if driver is None:
        return

    # Capture the Chrome PID before quitting (needed for force-kill fallback)
    chrome_pid = None
    try:
        svc = getattr(driver, 'service', None)
        if svc:
            chrome_pid = getattr(svc, 'process', None)
            if chrome_pid:
                chrome_pid = chrome_pid.pid
    except Exception:
        pass

    # Try graceful quit with a 5s timeout — if it hangs, force-kill
    _quit_done = threading.Event()
    def _do_quit():
        try:
            driver.quit()
        except Exception:
            pass
        finally:
            _quit_done.set()

    qt = threading.Thread(target=_do_quit, daemon=True)
    qt.start()
    qt.join(timeout=5)

    if not _quit_done.is_set() and chrome_pid:
        # driver.quit() is hung — force-kill the Chrome process
        try:
            import subprocess
            subprocess.call(
                ['taskkill', '/F', '/T', '/PID', str(chrome_pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=5,
            )
            logger.debug(f'Force-killed Chrome PID {chrome_pid}')
        except Exception:
            pass

    # Clean up temp profile directory
    try:
        temp_dir = getattr(driver, '_temp_user_data_dir', None)
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
    except Exception:
        pass


def _dismiss_alerts(driver):
    """
    Dismiss any pending JS alert/confirm/prompt so Selenium doesn't hang.
    Wrapped in a 2s timeout — alert.dismiss() can itself hang on a dead driver.
    """
    if driver is None:
        return
    def _do():
        try:
            from selenium.webdriver.common.alert import Alert
            Alert(driver).dismiss()
        except Exception:
            pass
    t = threading.Thread(target=_do, daemon=True)
    t.start()
    t.join(timeout=2)


def _recreate_driver(manager: ContactAutomationManager, worker_id: int,
                     old_driver=None, reason: str = '') -> object:
    """
    Safely quit the old driver and create a fresh one.
    Returns the new driver, or None if creation fails after 2 attempts.
    """
    _safe_quit_driver(old_driver)
    if reason:
        logger.info(f'Worker {worker_id}: Recreating driver — {reason}')
    for attempt in range(2):
        try:
            new_driver = manager.create_driver(worker_id=worker_id)
            logger.info(f'Worker {worker_id}: Driver ready (attempt {attempt + 1})')
            return new_driver
        except Exception as e:
            logger.warning(f'Worker {worker_id}: Driver creation attempt {attempt + 1} failed: {e}')
            time.sleep(3)
    logger.error(f'Worker {worker_id}: All driver creation attempts failed')
    return None


def worker_thread(worker_id: int, websites_queue: queue.Queue,
                  manager: ContactAutomationManager,
                  stop_flag: threading.Event):
    """
    Production-hardened worker for 20k+ URL runs.

    Guarantees:
    - NEVER gets permanently stuck: every site has a 40s hard timeout.
    - Driver auto-recovery: dead/crashed drivers are recreated transparently,
      so the worker keeps processing without human intervention.
    - Periodic driver restart every 12 sites to prevent Chrome memory bloat.
    - JS alert auto-dismiss before and after each site load (prevents hangs).
    - Stray tab cleanup after every site.
    - Minimum 4 workers stay alive: even if a driver creation fails, the worker
      waits 10s and retries rather than permanently exiting.
    - Single automatic retry on transient failures (navigation errors, etc.).
    - task_done() called exactly once per URL regardless of outcome.
    """
    global active_workers

    # ── Initial driver creation with retry ───────────────────────────────────
    # For 20K+ URL runs, a worker must NEVER permanently die — it keeps retrying
    # with exponential backoff until the queue is empty or stop is requested.
    driver = None
    _init_backoff = 5
    for _init_attempt in range(10):   # 10 attempts before giving up
        if stop_flag.is_set():
            with processing_lock:
                active_workers -= 1
            return
        try:
            driver = manager.create_driver(worker_id=worker_id)
            break
        except Exception as e:
            logger.warning(f'Worker {worker_id}: Driver creation attempt {_init_attempt+1} failed: {e}')
            time.sleep(min(_init_backoff, 30))
            _init_backoff = min(_init_backoff * 1.5, 30)

    if driver is None:
        logger.error(f'Worker {worker_id}: Could not create driver after 10 attempts — worker exiting')
        with processing_lock:
            active_workers -= 1
        return

    logger.info(f'Worker {worker_id}: Driver created — entering processing loop')

    # Restart driver every N sites to prevent Chrome memory leaks on long runs
    _SITES_PER_DRIVER = 12
    sites_this_driver = 0
    # Track how many sites since we last purged stale temp profiles
    _sites_since_cleanup = 0

    while not stop_flag.is_set():
        # ── Periodic cleanup (every 50 sites per worker) ────────────────────
        # Prevents disk exhaustion (temp profiles) and memory exhaustion (zombie
        # Chrome processes) during multi-hour 20K+ URL runs.
        _sites_since_cleanup += 1
        if _sites_since_cleanup >= 50:
            _cleanup_stale_chrome_profiles()
            _kill_orphan_chrome_processes()
            _sites_since_cleanup = 0

        # ── Periodic driver restart to reclaim Chrome memory ─────────────────
        if sites_this_driver >= _SITES_PER_DRIVER:
            logger.info(f'Worker {worker_id}: Periodic driver restart ({sites_this_driver} sites done)')
            driver = _recreate_driver(manager, worker_id, driver, reason='periodic restart')
            sites_this_driver = 0
            if driver is None:
                # Don't exit — keep retrying until we get a driver or stop is requested
                for _recovery_attempt in range(5):
                    if stop_flag.is_set():
                        break
                    logger.warning(f'Worker {worker_id}: Recovery attempt {_recovery_attempt+1}...')
                    time.sleep(10)
                    _kill_orphan_chrome_processes()  # free memory from zombies
                    driver = _recreate_driver(manager, worker_id, reason='recovery')
                    if driver is not None:
                        break
                if driver is None:
                    logger.error(f'Worker {worker_id}: Cannot recover driver after 5 attempts — worker exiting')
                    break

        # ── Get next URL ──────────────────────────────────────────────────────
        try:
            website = websites_queue.get(block=True, timeout=5)
        except queue.Empty:
            logger.info(f'Worker {worker_id}: Queue empty — worker done')
            break

        if stop_flag.is_set():
            websites_queue.task_done()
            break

        task_done_called = False

        # ── Driver health check — recreate if crashed ─────────────────────────
        if not _driver_is_alive(driver):
            logger.warning(f'Worker {worker_id}: Driver unresponsive before {website} — recreating')
            driver = _recreate_driver(manager, worker_id, driver, reason='driver dead')
            sites_this_driver = 0
            if driver is None:
                # Can't get a driver — put URL back and retry creation
                logger.error(f'Worker {worker_id}: No driver for {website} — requeueing & retrying')
                try:
                    websites_queue.put(website)
                except Exception:
                    pass
                websites_queue.task_done()
                task_done_called = True
                _kill_orphan_chrome_processes()  # free memory
                time.sleep(10)
                driver = _recreate_driver(manager, worker_id, reason='post-dead recovery')
                if driver is None:
                    # One more try after longer wait
                    time.sleep(15)
                    driver = _recreate_driver(manager, worker_id, reason='last-resort recovery')
                if driver is None and not stop_flag.is_set():
                    logger.error(f'Worker {worker_id}: Driver unrecoverable — worker exiting')
                    break
                continue

        # ── Mark as processing ────────────────────────────────────────────────
        with processing_lock:
            _update_ws_status(website, {
                'url':      website,
                'status':   'processing',
                'progress': 10,
                'success':  False,
                'message':  f'Worker {worker_id}: Finding contact page',
            })
            automation_status['current_url']    = website
            automation_status['current_action'] = f'Worker {worker_id}: Processing'

        _emit_status()

        result  = {'url': website, 'success': False, 'error': 'Unknown task failure'}
        success = False

        try:
            # ── Dismiss stray alerts from previous site ───────────────────────
            _dismiss_alerts(driver)

            # ── Reset browser state for a clean run ───────────────────────────
            try:
                _reset_driver_state(driver)
            except Exception:
                pass

            # ── First attempt — 60s hard wall-clock timeout ───────────────────
            # Budget: DNS (3s) + finder (15s) + nav (15s) + fill+submit (15s) +
            #         success detection (6s) + margins = ~54s. 60s covers edge cases.
            result_box = []

            def _run_site(_driver=driver, _url=website, _box=result_box):
                try:
                    res = manager.process_single_website(_url, _driver)
                    _box.append(res)
                except Exception as e:
                    _box.append({'url': _url, 'success': False, 'error': str(e)})

            site_thread = threading.Thread(target=_run_site, daemon=True)
            site_thread.start()
            site_thread.join(timeout=60)

            if site_thread.is_alive():
                logger.warning(f'Worker {worker_id}: {website} exceeded 60s — moving on')
                # If the URL already emitted a success stage, preserve success in the
                # dashboard/result instead of overwriting it with a timeout failure.
                prior_success = False
                try:
                    with processing_lock:
                        prior = _ws_status.get(website, {})
                        prior_success = bool(
                            prior.get('success') or prior.get('stage') == 'success'
                        )
                except Exception:
                    prior_success = False

                if prior_success:
                    result = {
                        'url': website,
                        'success': True,
                        'error': '',
                        'details': {'success_reason': 'Submission acknowledged before timeout'},
                    }
                else:
                    result = {'url': website, 'success': False, 'error': 'Timeout — site took too long'}
                # Driver may be stuck in a network call — recreate it
                driver = _recreate_driver(manager, worker_id, driver,
                                          reason=f'timeout on {website}')
                sites_this_driver = 0
            elif result_box:
                result = result_box[0]

            # ── Dismiss any alert that appeared during processing ─────────────
            if _driver_is_alive(driver):
                _dismiss_alerts(driver)

            # ── Retry once on transient errors ────────────────────────────────
            err_lower = (result.get('error') or '').lower()
            is_perm   = any(t in err_lower for t in _PERMANENT_ERRORS)
            # Also skip retry when site timed out (it's unlikely to succeed faster)
            is_timeout = 'timeout' in err_lower

            if not result.get('success') and not is_perm and not is_timeout:
                logger.info(
                    f'Worker {worker_id}: Retrying {website} '
                    f'(error: {result.get("error", "unknown")})'
                )
                # Recreate driver for a clean retry (clears cookies, sessions, state)
                driver = _recreate_driver(manager, worker_id, driver,
                                          reason=f'retry for {website}')
                sites_this_driver = 0

                if driver is not None:
                    result_box2 = []

                    def _retry_site(_driver=driver, _url=website, _box=result_box2):
                        try:
                            res = manager.process_single_website(_url, _driver)
                            _box.append(res)
                        except Exception as e:
                            _box.append({'url': _url, 'success': False, 'error': str(e)})

                    retry_thread = threading.Thread(target=_retry_site, daemon=True)
                    retry_thread.start()
                    retry_thread.join(timeout=60)

                    if retry_thread.is_alive():
                        logger.warning(f'Worker {worker_id}: Retry for {website} also timed out')
                        prior_success = False
                        try:
                            with processing_lock:
                                prior = _ws_status.get(website, {})
                                prior_success = bool(
                                    prior.get('success') or prior.get('stage') == 'success'
                                )
                        except Exception:
                            prior_success = False

                        if prior_success:
                            result = {
                                'url': website,
                                'success': True,
                                'error': '',
                                'details': {'success_reason': 'Submission acknowledged before retry-timeout'},
                            }
                        else:
                            result = {'url': website, 'success': False, 'error': 'Timeout on retry'}
                        # Recreate driver again — it might be stuck
                        driver = _recreate_driver(manager, worker_id, driver,
                                                  reason='retry timeout')
                        sites_this_driver = 0
                    elif result_box2:
                        result = result_box2[0]

                    if _driver_is_alive(driver):
                        _dismiss_alerts(driver)

            # ── Ensure we still have a live driver for next iteration ─────────
            if not _driver_is_alive(driver):
                driver = _recreate_driver(manager, worker_id, driver,
                                          reason='post-site health check')
                sites_this_driver = 0

            success = bool(result.get('success'))
            sites_this_driver += 1

            # ── Close stray tabs ──────────────────────────────────────────────
            if driver is not None:
                _close_stray_tabs(driver)

        except Exception as e:
            logger.error(f'Worker {worker_id} site-level error for {website}: {e}', exc_info=True)
            result  = {'url': website, 'success': False, 'error': str(e)}
            success = False
            # If an unexpected exception hit, health-check and possibly recreate
            if not _driver_is_alive(driver):
                driver = _recreate_driver(manager, worker_id, driver,
                                          reason='exception recovery')
                sites_this_driver = 0

        # ── Stop check ────────────────────────────────────────────────────────
        if stop_flag.is_set():
            if not task_done_called:
                websites_queue.task_done()
            break

        # ── Write CSV results ─────────────────────────────────────────────────
        try:
            _append_progress(result)
            if success:
                _append_success(result)
            else:
                _append_failed(result)
        except Exception as csv_err:
            logger.warning(f'Worker {worker_id}: CSV append error: {csv_err}')

        # ── Update shared counters and WebSocket ──────────────────────────────
        with processing_lock:
            automation_status['processed'] = (automation_status.get('processed') or 0) + 1
            total = max(automation_status.get('total') or 1, 1)
            automation_status['progress']  = int(
                automation_status['processed'] / total * 100
            )
            if success:
                automation_status['success'] = (automation_status.get('success') or 0) + 1
            else:
                automation_status['failed']  = (automation_status.get('failed')  or 0) + 1

            # Build a human-readable error/success message for the dashboard.
            # Prefer the specific error from processing, then the details dict,
            # then a generic fallback.
            if success:
                _display_msg = '✅ Form submitted successfully'
            else:
                _raw_err = (
                    result.get('error')
                    or (result.get('details') or {}).get('success_reason')
                    or ''
                )
                # Truncate excessively long error strings (stack traces, HTML, etc.)
                _raw_err = _raw_err[:120] if _raw_err else 'No form or success signal'
                _display_msg = f'❌ {_raw_err}'

            _update_ws_status(website, {
                'url':      website,
                'status':   'completed' if success else 'failed',
                'progress': 100,
                'success':  success,
                'message':  _display_msg,
                'error':    result.get('error', ''),
                'contact_url': result.get('contact_url', ''),
            })

            if automation_status.get('current_url') == website:
                automation_status['current_url']    = None
                automation_status['current_action'] = f'Worker {worker_id}: Completed'

        _emit_status()
        logger.info(f'Worker {worker_id}: {"[OK]" if success else "[FAIL]"} {website}')

        # ── task_done — exactly once per URL ──────────────────────────────────
        if not task_done_called:
            try:
                websites_queue.task_done()
                task_done_called = True
            except ValueError:
                pass

        # ── Inter-site delay ──────────────────────────────────────────────────
        if not stop_flag.is_set():
            delay = getattr(manager, 'delay_between_sites', 2) or 2
            try:
                time.sleep(float(delay))
            except Exception:
                time.sleep(2)

    # ── End of while loop — close driver ─────────────────────────────────────
    _safe_quit_driver(driver)
    logger.info(f'Worker {worker_id}: Shut down cleanly')

    with processing_lock:
        active_workers -= 1
        logger.info(f'Worker {worker_id} finished. Active workers: {active_workers}')


# ──────────────────────────────────────────────────────────────────────────────
# Automation start / stop
# ──────────────────────────────────────────────────────────────────────────────

@app.route('/api/start-automation', methods=['POST', 'OPTIONS'])
@cross_origin(supports_credentials=True)
def start_automation():
    """Start the automation process."""
    global stop_requested, processing_threads, website_queue
    global _ws_status, _progress_csv_path, _failed_csv_path, _success_csv_path
    global automation_status, current_stop_flag, active_workers

    if request.method == 'OPTIONS':
        return '', 200

    stop_requested     = False
    processing_threads = []

    if not uploaded_csv_path:
        return jsonify({'success': False, 'error': 'No CSV file uploaded'}), 400
    if not user_data:
        return jsonify({'success': False, 'error': 'No business information provided'}), 400

    websites = read_websites_from_csv(uploaded_csv_path)
    if not websites:
        return jsonify({'success': False, 'error': 'No valid URLs found in CSV'}), 400

    config   = request.json or {}

    # ── Validated config values (never None) ──────────────────────────────────
    # Default 3 workers — Chrome 109 on Windows 8 is unstable with 5+ concurrent
    # browser instances competing for GPU/memory.  Users can override via config.
    workers  = max(1, min(int(config.get('workers') or 3), len(websites)))
    headless = bool(config.get('headless', True))
    delay    = max(0, int(config.get('delay') or 2))    # 0 = no inter-site delay

    # ── Per-run CSV paths ─────────────────────────────────────────────────────
    ts                  = datetime.now().strftime('%Y%m%d_%H%M%S')
    _progress_csv_path  = str(Path('results') / f'progress_{ts}.csv')
    _failed_csv_path    = str(Path('results') / f'failed_{ts}.csv')
    _success_csv_path   = str(Path('results') / f'success_{ts}.csv')

    # ── Per-URL status dict (fresh per run, populated lazily as workers touch URLs) ──
    # DO NOT pre-populate with all 20k pending entries — that wastes memory and the
    # [-100:] slice would show only the last 100 CSV rows (pending) instead of the
    # most recently processed ones.  Workers call _update_ws_status() to add entries.
    _ws_status = {}

    # ── Shared state reset ────────────────────────────────────────────────────
    with processing_lock:
        automation_status.update({
            'status':         'running',
            'progress':       0,
            'processed':      0,
            'total':          len(websites),
            'success':        0,
            'failed':         0,
            'current_url':    None,
            'current_action': f'Starting {workers} workers',
        })
        active_workers = workers

    # ── Queue ─────────────────────────────────────────────────────────────────
    website_queue = queue.Queue()
    for url in websites:
        website_queue.put(url)

    # ── Manager ───────────────────────────────────────────────────────────────
    current_stop_flag = threading.Event()

    def _stage_callback(url: str, stage: str, message: str):
        """Real-time per-step status update pushed to the frontend via WebSocket."""
        # Map stage name to a progress percentage for the progress bar
        _STAGE_PROGRESS = {
            'dns_check':  5,
            'finding':    20,
            'navigating': 40,
            'filling':    60,
            'submitting': 80,
            'detecting':  90,
            'success':    100,
            'failed':     100,
            'skipped':    100,
        }
        with processing_lock:
            existing = _ws_status.get(url, {})
            # Do not allow late/stale failure events to overwrite a URL already
            # marked successful (common when a timed-out background thread emits
            # delayed callbacks after the worker has moved on).
            if existing.get('success') and stage in ('failed', 'skipped'):
                return
            updated = {
                'url':      url,
                'stage':    stage,          # keep stage so frontend can detect success/fail
                'status':   ('completed' if stage == 'success'
                             else 'failed' if stage in ('failed', 'skipped')
                             else existing.get('status', 'processing')),
                'progress': _STAGE_PROGRESS.get(stage, existing.get('progress', 10)),
                'success':  stage == 'success',
                'message':  message,
            }
            _update_ws_status(url, updated)  # moves entry to end for recency ordering

        # Emit granular event so the frontend can update individual rows
        # and bump success/failed counters without waiting for the full status_update
        try:
            socketio.emit('site_activity', updated)
        except Exception:
            pass

        _emit_status()

    # captcha_api_key: accept from start-automation payload OR from saved user_data
    captcha_key = (
        config.get('captcha_api_key', '')
        or user_data.get('captcha_api_key', '')
        or user_data.get('captchaApiKey', '')
    ).strip()

    manager = ContactAutomationManager(
        data                = user_data,
        headless            = headless,
        delay_between_sites = delay,     # ← always an int
        workers             = workers,
        captcha_api_key     = captcha_key,
        stage_callback      = _stage_callback,
    )

    # ── Launch workers ────────────────────────────────────────────────────────
    def _all_workers_done():
        """Called once all workers have finished — marks run as complete."""
        with processing_lock:
            if automation_status.get('status') == 'running':
                automation_status['status']         = 'completed'
                automation_status['current_url']    = None
                automation_status['current_action'] = 'All done'
                automation_status['progress']       = 100
        _emit_status()
        logger.info('All workers finished.')

    def _worker_wrapper(wid):
        worker_thread(wid, website_queue, manager, current_stop_flag)
        # When the LAST worker exits, mark the run as complete
        with processing_lock:
            remaining = sum(1 for t in processing_threads if t.is_alive())
        if remaining == 0:
            _all_workers_done()

    for i in range(workers):
        t = threading.Thread(target=_worker_wrapper, args=(i,), daemon=True)
        t.start()
        processing_threads.append(t)
        logger.info(f'Started worker thread {i}')

    logger.info(f'Automation started with {len(websites)} websites and {workers} workers')
    return jsonify({
        'success': True,
        'message': f'Automation started',
        'workers': workers,
        'websites': len(websites),
    })


@app.route('/api/stop-automation', methods=['POST', 'OPTIONS'])
@cross_origin(supports_credentials=True)
def stop_automation():
    """Stop the automation process."""
    global stop_requested
    if request.method == 'OPTIONS':
        return '', 200

    stop_requested = True
    current_stop_flag.set()

    with processing_lock:
        automation_status['status']         = 'stopping'
        automation_status['current_action'] = 'Stop requested — finishing current sites'

    _emit_status()
    return jsonify({'success': True, 'message': 'Stop signal sent'})


@app.route('/api/clear-status', methods=['POST', 'OPTIONS'])
@cross_origin(supports_credentials=True)
def clear_status():
    """Clear all status information."""
    global _ws_status
    if request.method == 'OPTIONS':
        return '', 200

    with processing_lock:
        _ws_status = {}
        automation_status.update({
            'status':         'idle',
            'progress':       0,
            'processed':      0,
            'total':          0,
            'success':        0,
            'failed':         0,
            'current_url':    None,
            'current_action': '',
        })

    _emit_status()
    return jsonify({'success': True})


# ──────────────────────────────────────────────────────────────────────────────
# Results API
# ──────────────────────────────────────────────────────────────────────────────

@app.route('/api/results', methods=['GET'])
@cross_origin(supports_credentials=True)
def get_results():
    """Return the most recent run's CSV paths and counts."""
    return jsonify({
        'success':      True,
        'progress_csv': _progress_csv_path,
        'failed_csv':   _failed_csv_path,
        'success_csv':  _success_csv_path,
        'stats':        {k: automation_status.get(k, 0)
                         for k in ('processed', 'total', 'success', 'failed')},
    })


@app.route('/api/results/download', methods=['GET'])
@cross_origin(supports_credentials=True)
def download_results():
    """Download the progress CSV for the current run."""
    if _progress_csv_path and Path(_progress_csv_path).exists():
        return send_from_directory(
            str(Path(_progress_csv_path).parent),
            Path(_progress_csv_path).name,
            as_attachment=True,
        )
    return jsonify({'success': False, 'error': 'No results file available'}), 404


@app.route('/api/report', methods=['GET'])
@cross_origin(supports_credentials=True)
def get_report():
    """Return a summary report of the last run."""
    total     = automation_status.get('total',     0) or 0
    processed = automation_status.get('processed', 0) or 0
    success   = automation_status.get('success',   0) or 0
    failed    = automation_status.get('failed',    0) or 0
    rate      = round(success / processed * 100, 1) if processed > 0 else 0
    return jsonify({
        'total':     total,
        'processed': processed,
        'success':   success,
        'failed':    failed,
        'rate':      rate,
    })


@app.route('/api/report/download/<category>', methods=['GET'])
@cross_origin(supports_credentials=True)
def download_report_csv(category: str):
    """Download success or failed CSV."""
    path_map = {
        'success': _success_csv_path,
        'failed':  _failed_csv_path,
        'all':     _progress_csv_path,
    }
    path = path_map.get(category)
    if path and Path(path).exists():
        return send_from_directory(
            str(Path(path).parent),
            Path(path).name,
            as_attachment=True,
        )
    return jsonify({'success': False, 'error': f'No {category} CSV available'}), 404


@app.route('/api/retry-failed', methods=['POST', 'OPTIONS'])
@cross_origin(supports_credentials=True)
def retry_failed():
    """Re-upload the failed CSV as the new input and restart automation."""
    global uploaded_csv_path
    if request.method == 'OPTIONS':
        return '', 200

    if _failed_csv_path and Path(_failed_csv_path).exists():
        uploaded_csv_path = _failed_csv_path
        return jsonify({'success': True, 'message': 'Failed URLs loaded — click Start to retry'})
    return jsonify({'success': False, 'error': 'No failed CSV from the last run'}), 404


@app.route('/api/test-website', methods=['POST', 'OPTIONS'])
@cross_origin(supports_credentials=True)
def test_website():
    """Test a single website URL (blocking — for debugging)."""
    if request.method == 'OPTIONS':
        return '', 200

    data = request.json or {}
    url  = (data.get('url') or '').strip()
    if not url:
        return jsonify({'success': False, 'error': 'No URL provided'}), 400
    if not user_data:
        return jsonify({'success': False, 'error': 'No business info configured'}), 400

    try:
        mgr    = ContactAutomationManager(
            data                = user_data,
            headless            = False,
            delay_between_sites = 1,
            workers             = 1,
        )
        drv    = mgr.create_driver(worker_id=99)
        result = mgr.process_single_website(url, drv)
        try:
            drv.quit()
        except Exception:
            pass
        return jsonify({'success': True, 'result': result})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/validate-business-info', methods=['POST', 'OPTIONS'])
@cross_origin(supports_credentials=True)
def validate_business_info():
    """Validate business info fields without saving."""
    if request.method == 'OPTIONS':
        return '', 200
    data = request.json or {}
    errors = []
    for field in ('email', 'message'):
        if not (data.get(field) or '').strip():
            errors.append(f'{field} is required')
    if errors:
        return jsonify({'success': False, 'errors': errors}), 400
    return jsonify({'success': True})


# ──────────────────────────────────────────────────────────────────────────────
# WebSocket events
# ──────────────────────────────────────────────────────────────────────────────

@socketio.on('connect')
def handle_connect():
    logger.info(f'Client connected: {request.sid}')
    _emit_status()


@socketio.on('disconnect')
def handle_disconnect():
    logger.info(f'Client disconnected: {request.sid}')


# ──────────────────────────────────────────────────────────────────────────────
# Error handlers
# ──────────────────────────────────────────────────────────────────────────────

@app.errorhandler(404)
def not_found(e):
    return jsonify({'error': 'Not found'}), 404


@app.errorhandler(500)
def internal_error(e):
    return jsonify({'error': 'Internal server error', 'details': str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    logger.info('Starting Contact Automation Flask App...')
    socketio.run(
        app,
        host='0.0.0.0',
        port=5000,
        debug=True,
        use_reloader=False,
        allow_unsafe_werkzeug=True,
    )
