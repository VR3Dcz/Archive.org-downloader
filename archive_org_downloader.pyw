#!/usr/bin/env python3
"""
Archive.org Downloader GUI
A production-grade graphical interface for downloading items from Archive.org.
Features a Producer-Consumer thread architecture, dynamic global bandwidth 
rate limiting (Token Bucket), Exponential Moving Average (EMA) speed tracking,
accurate ETA calculations, deep directory structure parsing, and session persistence.

Version: 1.3.0
License: MIT
"""

import os
import sys
import json
import uuid
import time
import queue
import hashlib
import logging
import requests
import threading
import subprocess
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from tkinter import font as tkfont
from urllib.parse import urlparse, parse_qs, unquote, quote

__version__ = "1.3.0"

ARCHIVE_API_BASE = "https://archive.org"
CONFIG_FILE = "config.json"
LOG_FILE = "archive_downloader.log"
CHUNK_SIZE = 8192
MAX_PATH_LENGTH = 150


def format_size(bytes_val):
    """
    Utility function to format raw byte counts into human-readable strings.
    Utilizes binary prefixes (1024) which is the standard OS convention.
    """
    for unit in ['B', 'KB', 'MB', 'GB']:
        if bytes_val < 1024.0:
            return f"{bytes_val:.1f} {unit}"
        bytes_val /= 1024.0
    return f"{bytes_val:.1f} TB"


def format_time(seconds):
    """
    Utility function to format an ETA in seconds into a standard mm:ss or hh:mm:ss format.
    """
    if seconds == float('inf') or seconds < 0:
        return "--:--"
    seconds = int(seconds)
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


class ConfigManager:
    """
    Handles persistence of user settings and session state across app restarts.
    Ensures that corrupted or missing configuration files do not crash the application.
    """
    def __init__(self):
        self.config_file = CONFIG_FILE
        self.default_config = {
            "download_folder": os.getcwd(),
            "allowed_extensions": "",
            "parallel_downloads": 3,
            "bandwidth_value": "0",
            "bandwidth_unit": "MB/s",
            "download_description": True,
            "last_urls": "",
            "theme": "system"
        }

    def load(self):
        """Loads configuration from disk, falling back to defaults if necessary."""
        if not os.path.exists(self.config_file):
            return self.default_config.copy()
        try:
            with open(self.config_file, 'r', encoding='utf-8') as f:
                loaded = json.load(f)
                config = self.default_config.copy()
                config.update(loaded)
                return config
        except Exception:
            return self.default_config.copy()

    def save(self, config_dict):
        """Safely writes the current configuration state to disk."""
        try:
            with open(self.config_file, 'w', encoding='utf-8') as f:
                json.dump(config_dict, f, indent=4)
        except Exception:
            pass


class RateLimiter:
    """
    Thread-safe global bandwidth throttler implementing the Token Bucket algorithm.
    Allows multiple worker threads to safely consume bandwidth tokens, ensuring 
    the overall network speed does not exceed the user-defined limit.
    """
    def __init__(self, max_bytes_per_second):
        self.rate = max_bytes_per_second
        self.allowance = max_bytes_per_second
        self.last_check = time.monotonic()
        self.lock = threading.Lock()

    def set_rate(self, new_rate):
        """Dynamically updates the bandwidth limit without stopping active downloads."""
        with self.lock:
            self.rate = new_rate
            self.allowance = new_rate
            self.last_check = time.monotonic()

    def consume(self, amount):
        """
        Consumes bytes from the token bucket. If the bucket is empty, the calling 
        thread is put to sleep until enough tokens are replenished.
        """
        if self.rate <= 0:
            return  # Unlimited bandwidth mode
        
        sleep_time = 0
        with self.lock:
            now = time.monotonic()
            elapsed = now - self.last_check
            self.last_check = now
            
            self.allowance += elapsed * self.rate
            if self.allowance > self.rate:
                self.allowance = self.rate

            if amount > self.allowance:
                sleep_time = (amount - self.allowance) / self.rate
                self.allowance -= amount 
            else:
                self.allowance -= amount
                
        if sleep_time > 0:
            time.sleep(sleep_time)


class DownloadTask:
    """
    Data Transfer Object (DTO) representing a single file download task.
    Maintains independent cancellation states and runtime metrics.
    """
    def __init__(self, url, filepath, expected_size, item_identifier, item_title, md5=None, sha1=None):
        self.task_id = str(uuid.uuid4())
        self.url = url
        self.filepath = filepath
        self.expected_size = expected_size
        self.item_identifier = item_identifier
        self.item_title = item_title
        self.md5 = md5
        self.sha1 = sha1
        
        # Thread-safe event flag for granular cancellation
        self.cancel_event = threading.Event()
        
        # Runtime metrics for calculating speed and ETA
        self.start_time = 0
        self.bytes_since_last_check = 0
        self.current_speed_ema = 0
        self.current_bytes = 0

    def reset(self):
        """Clears cancellation flags and resets dynamic tracking metrics for a fresh start."""
        self.cancel_event.clear()
        self.current_speed_ema = 0
        self.bytes_since_last_check = 0
        self.current_bytes = 0


PALETTES = {
    "light": {
        "bg": "#f3f4f6", "surface": "#ffffff", "field": "#ffffff", "subtle": "#e9ebef",
        "border": "#d8dbe1", "text": "#171a21", "muted": "#5b6270",
        "accent": "#2456d6", "accent_hover": "#1c46b4", "on_accent": "#ffffff",
        "success": "#18703a", "warning": "#8a5a00", "error": "#b3261e",
    },
    "dark": {
        "bg": "#111318", "surface": "#1a1d24", "field": "#12151b", "subtle": "#262a33",
        "border": "#333844", "text": "#e8eaf0", "muted": "#9aa1b0",
        "accent": "#7aa2ff", "accent_hover": "#99b8ff", "on_accent": "#0b1020",
        "success": "#5fce85", "warning": "#e5b567", "error": "#ff8a80",
    },
}


def detect_system_theme():
    """Returns 'dark' or 'light' according to the OS preference ('light' if unknown)."""
    try:
        if sys.platform == "win32":
            import winreg
            path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
                return "light" if winreg.QueryValueEx(key, "AppsUseLightTheme")[0] else "dark"
        if sys.platform == "darwin":
            result = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"],
                                    capture_output=True, text=True, timeout=2)
            return "dark" if "Dark" in result.stdout else "light"
    except Exception:
        pass
    return "light"


def enable_dpi_awareness():
    """Prevents Windows from bitmap-stretching (blurring) the window on scaled displays."""
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass


class ScrollableFrame(ttk.Frame):
    """
    A robust scrollable container using the tk.Canvas widget.
    Necessary for dynamic UI elements like individual download progress bars.
    """
    def __init__(self, container, *args, **kwargs):
        super().__init__(container, *args, **kwargs)
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0, width=1, height=1)
        self.scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.scrollable_frame = ttk.Frame(self.canvas, style="Card.TFrame", borderwidth=0)

        self.scrollable_frame.bind(
            "<Configure>",
            lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        )

        self.canvas_frame = self.canvas.create_window((0, 0), window=self.scrollable_frame, anchor="nw")
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfig(self.canvas_frame, width=e.width))
        self.canvas.configure(yscrollcommand=self._on_scroll)

        self.canvas.pack(side="left", fill="both", expand=True)

        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.bind_all(sequence, self._on_wheel, add="+")

    def _on_scroll(self, first, last):
        """Shows the scrollbar only when the content does not fit."""
        self.scrollbar.set(first, last)
        if float(first) <= 0.0 and float(last) >= 1.0:
            self.scrollbar.pack_forget()
        elif not self.scrollbar.winfo_manager():
            self.scrollbar.pack(side="right", fill="y", before=self.canvas)

    def _on_wheel(self, event):
        """Scrolls the list only when the pointer is over it and there is something to scroll."""
        if not str(event.widget).startswith(str(self)):
            return
        if self.scrollable_frame.winfo_height() <= self.canvas.winfo_height():
            return
        direction = -1 if (event.num == 4 or event.delta > 0) else 1
        self.canvas.yview_scroll(direction * 3, "units")


class ArchiveEngine:
    """
    The core backend engine implementing the Producer-Consumer pattern.
    Manages a thread pool of background workers, a task queue, and HTTP network requests,
    keeping the main GUI thread completely unblocked.
    """
    def __init__(self, message_queue, max_workers, bandwidth_limit=0):
        self.queue = message_queue
        self.task_queue = queue.Queue()
        self.active_tasks = {}
        
        # Lifecycle flags
        self.is_shutdown = False
        self.is_discovery_aborted = False
        
        self._session = requests.Session()
        self.lock = threading.Lock()
        
        # Global networking metrics
        self.rate_limiter = RateLimiter(bandwidth_limit)
        self.global_bytes_counter = 0
        self.global_speed_ema = 0
        
        # Initialize the persistent worker thread pool
        self.workers = []
        for _ in range(max_workers):
            t = threading.Thread(target=self._worker_loop, daemon=True)
            t.start()
            self.workers.append(t)
            
        # Start a daemon thread specifically for calculating global metrics
        threading.Thread(target=self._monitor_global_speed, daemon=True).start()

    def set_bandwidth_limit(self, bytes_per_sec):
        self.rate_limiter.set_rate(bytes_per_sec)

    def _monitor_global_speed(self):
        """Calculates global Exponential Moving Average (EMA) speed and ETA deterministically."""
        while not self.is_shutdown:
            time.sleep(1.0)
            with self.lock:
                recent_bytes = self.global_bytes_counter
                self.global_bytes_counter = 0
                
                # Deterministic calculation based on currently active task sums
                global_total = sum(t.expected_size for t in self.active_tasks.values())
                global_completed = sum(t.current_bytes for t in self.active_tasks.values())
                
            # EMA formula: 70% historical data, 30% recent data (prevents extreme jitter)
            self.global_speed_ema = (self.global_speed_ema * 0.7) + (recent_bytes * 0.3)
            
            if self.active_tasks:
                remaining_bytes = max(0, global_total - global_completed)
                global_eta = remaining_bytes / self.global_speed_ema if self.global_speed_ema > 0 else float('inf')
                
                self.queue.put({
                    'type': 'global_speed_update',
                    'speed_bps': self.global_speed_ema,
                    'eta_seconds': global_eta
                })

    def submit_task(self, task):
        """Pushes a new DownloadTask to the end of the consumer queue."""
        with self.lock:
            self.active_tasks[task.task_id] = task
        self.task_queue.put(task)

    def cancel_task(self, task_id):
        """Flags a specific task for immediate cancellation."""
        with self.lock:
            if task_id in self.active_tasks:
                self.active_tasks[task_id].cancel_event.set()

    def cancel_all(self):
        """Safely drains the pending task queue and cancels currently active network streams."""
        self.is_discovery_aborted = True
        
        # Empty the queue immediately without processing
        while True:
            try:
                task = self.task_queue.get_nowait()
                if task is not None:
                    task.cancel_event.set()
                    self.send_task_status(task.task_id, 'cancelled')
                self.task_queue.task_done()
            except queue.Empty:
                break
                
        # Send cancellation signals to all running threads
        with self.lock:
            for task in self.active_tasks.values():
                task.cancel_event.set()

    def restart_task(self, task_id):
        """Clears error/cancellation flags and pushes the task back to the queue."""
        with self.lock:
            if task_id in self.active_tasks:
                task = self.active_tasks[task_id]
                task.reset()
                self.task_queue.put(task)
                
                filename = os.path.basename(task.filepath)
                self.send_log("INFO", f"[{task.item_identifier}] Restarted download: {filename}")

    def shutdown(self):
        """Dismantles the thread pool. Strictly used during application exit."""
        self.is_shutdown = True
        self.is_discovery_aborted = True
        for _ in self.workers:
            self.task_queue.put(None)

    def send_log(self, level, message):
        """Pushes a log message to the UI event queue."""
        self.queue.put({'type': 'log', 'level': level, 'message': message})

    def send_task_status(self, task_id, status, **kwargs):
        """Pushes a task state update to the UI event queue."""
        payload = {'type': 'task_status', 'task_id': task_id, 'status': status}
        payload.update(kwargs)
        self.queue.put(payload)

    def _worker_loop(self):
        """Daemon worker loop constantly polling the queue for download tasks."""
        while True:
            task = self.task_queue.get()
            
            # Poison pill condition for clean shutdown
            if task is None:
                self.task_queue.task_done()
                break
                
            if self.is_shutdown:
                self.task_queue.task_done()
                continue
                
            try:
                self._execute_download(task)
            except Exception as e:
                self.send_log("ERROR", f"Worker fault on {task.filepath}: {e}")
                self.send_task_status(task.task_id, 'error', error_msg=str(e))
            finally:
                self.task_queue.task_done()

    def parse_url(self, url):
        """
        Parses user input URLs robustly, eliminating stray whitespace and 
        properly aggregating multiple Elasticsearch query arrays (`and[]`).
        """
        try:
            # Absolute whitespace removal to prevent hidden formatting errors
            clean_url = "".join(str(url).split())
            if not clean_url:
                return None
                
            parsed = urlparse(clean_url)
            # /download/<identifier>[/<file or folder>], checked first so that
            # a file or folder named "search" or "details" is not misrouted
            if parsed.path.startswith('/download/'):
                identifier, _, sub_path = parsed.path[len('/download/'):].partition('/')
                if identifier:
                    return {'type': 'download', 'identifier': identifier,
                            'path': unquote(sub_path).strip('/')}

            elif '/search' in parsed.path:
                qs = parse_qs(parsed.query)
                query_parts = []
                
                if 'query' in qs:
                    query_parts.extend(qs['query'])
                if 'and[]' in qs:
                    query_parts.extend(qs['and[]'])
                    
                if not query_parts:
                    return None
                    
                # Reconstruct the precise Elasticsearch query expected by the API
                full_query = " AND ".join(query_parts)
                return {'type': 'search', 'query': full_query}
                
            elif '/details/' in parsed.path:
                path_parts = parsed.path.split('/details/')[-1].split('/')
                identifier = path_parts[0] if path_parts else None
                if identifier:
                    return {'type': 'details', 'identifier': identifier}
        except Exception: 
            pass
        return None

    def search_items(self, query):
        """Uses the advancedsearch API to resolve a query into a list of item identifiers."""
        api_url = f"{ARCHIVE_API_BASE}/advancedsearch.php"
        params = {'q': query, 'fl[]': ['identifier'], 'rows': 10000, 'page': 1, 'output': 'json'}
        try:
            response = self._session.get(api_url, params=params, timeout=30)
            response.raise_for_status()
            return [item['identifier'] for item in response.json().get('response', {}).get('docs', [])]
        except Exception as e:
            self.send_log("ERROR", f"Search failed: {e}")
            return []

    def sanitize_filename(self, filename):
        """Standard filename sanitization for root folders."""
        filename = str(filename)
        for char in '<>:"|?*/\\': 
            filename = filename.replace(char, '_')
        return filename.strip('. ')[:MAX_PATH_LENGTH] or "unnamed"

    def sanitize_relative_path(self, path_string):
        """
        Safely parses relative paths returned by the API.
        Crucial for mitigating Directory Traversal vulnerabilities (e.g., '../../file.exe')
        and managing OS-level illegal characters per sub-directory.
        """
        normalized = str(path_string).replace('\\', '/')
        components = normalized.split('/')
        safe_components = []
        
        for component in components:
            if component in ('', '.', '..'):
                continue
            
            safe_comp = component
            for char in '<>:"|?*': 
                safe_comp = safe_comp.replace(char, '_')
            
            safe_comp = safe_comp.strip('. ')
            
            if safe_comp:
                safe_components.append(safe_comp[:100])
                
        return os.path.join(*safe_components) if safe_components else "unnamed_file"

    def verify_integrity(self, filepath, task):
        """Verifies file against Archive.org MD5/SHA1 metadata to prevent data corruption."""
        if not os.path.exists(filepath): 
            return False
            
        target_hash = task.sha1 or task.md5
        if not target_hash: 
            return True
            
        hasher = hashlib.sha1() if task.sha1 else hashlib.md5()
        try:
            with open(filepath, 'rb') as f:
                for chunk in iter(lambda: f.read(8192), b''):
                    if self.is_shutdown or task.cancel_event.is_set(): 
                        return False
                    hasher.update(chunk)
            return hasher.hexdigest().lower() == target_hash.lower()
        except OSError: 
            return False

    def _execute_download(self, task):
        """
        The core robust download function. Supports HTTP Range Requests (resume capability),
        integrity verification, and real-time cancellation.
        """
        filename = os.path.basename(task.filepath)
        if self.is_shutdown or task.cancel_event.is_set():
            self.send_task_status(task.task_id, 'cancelled')
            return

        self.send_task_status(task.task_id, 'started', filename=filename, total=task.expected_size)

        headers = {}
        resume_size = 0
        mode = 'wb'

        # Pre-download check: Validate existing files to skip or resume
        if os.path.exists(task.filepath):
            actual_size = os.path.getsize(task.filepath)
            if actual_size == task.expected_size:
                if self.verify_integrity(task.filepath, task):
                    task.current_bytes = actual_size
                    self.send_log("SUCCESS", f"[{task.item_identifier}] Verified existing: {filename}")
                    self.send_task_status(task.task_id, 'progress', current=actual_size, speed_bps=0, eta_seconds=0)
                    self.send_task_status(task.task_id, 'done')
                    return
                else: 
                    os.remove(task.filepath)
            elif actual_size < task.expected_size:
                headers['Range'] = f"bytes={actual_size}-"
                resume_size = actual_size
                mode = 'ab'
            else: 
                os.remove(task.filepath)

        try:
            # Tupled timeout (connect, read) prevents deep socket hangs on unstable networks
            with self._session.get(task.url, headers=headers, stream=True, timeout=(10, 30)) as response:
                response.raise_for_status()
                
                # Verify if the server actually accepted the Range request
                if response.status_code != 206 and resume_size > 0:
                    mode = 'wb'
                    resume_size = 0
                
                downloaded_bytes = resume_size
                task.current_bytes = downloaded_bytes
                task.start_time = time.monotonic()
                last_ui_update = task.start_time

                with open(task.filepath, mode) as f:
                    for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                        # Intercept cancellation commands instantly between IO chunks
                        if self.is_shutdown or task.cancel_event.is_set():
                            self.send_log("WARNING", f"[{task.item_identifier}] Cancelled: {filename}")
                            self.send_task_status(task.task_id, 'cancelled')
                            return
                            
                        if chunk:
                            # Apply the central bandwidth limitation logic
                            self.rate_limiter.consume(len(chunk))
                            
                            f.write(chunk)
                            chunk_len = len(chunk)
                            downloaded_bytes += chunk_len
                            task.current_bytes = downloaded_bytes
                            task.bytes_since_last_check += chunk_len
                            
                            with self.lock:
                                self.global_bytes_counter += chunk_len
                            
                            # Periodically update UI (approx every 0.5 seconds) to avoid CPU bottlenecking
                            now = time.monotonic()
                            if now - last_ui_update >= 0.5:
                                elapsed = now - last_ui_update
                                instant_speed = task.bytes_since_last_check / elapsed
                                task.current_speed_ema = (task.current_speed_ema * 0.5) + (instant_speed * 0.5)
                                
                                remaining = max(0, task.expected_size - downloaded_bytes)
                                eta = remaining / task.current_speed_ema if task.current_speed_ema > 0 else float('inf')
                                
                                self.send_task_status(task.task_id, 'progress', 
                                                      current=downloaded_bytes, 
                                                      speed_bps=task.current_speed_ema,
                                                      eta_seconds=eta)
                                
                                task.bytes_since_last_check = 0
                                last_ui_update = now

            # Post-download integrity verification
            if os.path.getsize(task.filepath) != task.expected_size:
                raise ValueError("Size mismatch after download.")
            if not self.verify_integrity(task.filepath, task):
                os.remove(task.filepath)
                raise ValueError("Integrity check failed.")

            self.send_log("SUCCESS", f"[{task.item_identifier}] Completed: {filename}")
            self.send_task_status(task.task_id, 'done')

        except Exception as e:
            if not self.is_shutdown and not task.cancel_event.is_set():
                self.send_log("ERROR", f"[{task.item_identifier}] Failed {filename}: {e}")
                self.send_task_status(task.task_id, 'error', error_msg=str(e))


class DownloaderApp(tk.Tk):
    """
    Main Tkinter GUI Class.
    Follows strict single-threaded UI rules by polling the engine's message queue 
    for updates, avoiding race conditions and application freezes.
    """
    def __init__(self):
        super().__init__()
        self.title("Archive.org Downloader")
        
        self.config_manager = ConfigManager()
        self.app_config = self.config_manager.load()
        
        self._setup_logging()
        
        self.message_queue = queue.Queue()
        self.engine = None
        self.active_tasks_ui = {}
        
        # Ensures statistical parity between engine states and UI rendering
        self.stats = {'total': 0, 'completed': 0, 'success': 0, 'error': 0, 'cancelled': 0}
        self.is_discovering = False
        self.log_error_count = 0
        
        theme = self.app_config.get("theme", "system")
        self.var_theme = tk.StringVar(value=theme if theme in ("system", "light", "dark") else "system")
        self.palette = None
        
        # All pixel dimensions are authored for 96 DPI and scaled from there
        self.ui_scale = max(1.0, self.winfo_fpixels('1i') / 96.0)
        width = min(self._px(1080), self.winfo_screenwidth() - self._px(40))
        height = min(self._px(720), self.winfo_screenheight() - self._px(90))
        self.geometry(f"{width}x{height}")
        self.minsize(min(self._px(920), width), min(self._px(620), height))
        
        self._setup_fonts()
        self.style = ttk.Style(self)
        self.style.theme_use("clam")
        
        self._setup_check_indicator()
        self._build_ui()
        self._apply_theme()
        self._refresh_status()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Control-Return>", self._on_shortcut_start)
        
        # Start the non-blocking polling mechanism
        self.after(100, self._process_queue)
        self.after(2000, self._watch_system_theme)

    def _setup_logging(self):
        """Initializes a thread-safe, external standard file logger."""
        self.file_logger = logging.getLogger("ArchiveDownloaderFileLog")
        self.file_logger.setLevel(logging.INFO)
        
        if not self.file_logger.handlers:
            fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
            formatter = logging.Formatter('[%(asctime)s] [%(levelname)s] %(message)s', datefmt="%Y-%m-%d %H:%M:%S")
            fh.setFormatter(formatter)
            self.file_logger.addHandler(fh)

    # ------------------------------------------------------------------ theming

    def _px(self, value):
        return int(round(value * self.ui_scale))

    def _setup_fonts(self):
        """Derives the type scale from the platform's native UI and monospace fonts."""
        base = tkfont.nametofont("TkDefaultFont")
        family = base.actual("family")
        base.configure(size=10)
        tkfont.nametofont("TkTextFont").configure(family=family, size=10)
        mono = tkfont.nametofont("TkFixedFont").actual("family")
        
        self.font_body = base
        self.font_small = tkfont.Font(family=family, size=9)
        self.font_strong = tkfont.Font(family=family, size=10, weight="bold")
        self.font_heading = tkfont.Font(family=family, size=15, weight="bold")
        self.font_mono = tkfont.Font(family=mono, size=9)

    def _setup_check_indicator(self):
        """Replaces the clam cross with a check mark; the images are repainted per theme."""
        size = self._px(16)
        self.img_unchecked = tk.PhotoImage(width=size, height=size)
        self.img_checked = tk.PhotoImage(width=size, height=size)
        self.style.element_create("Check.indicator", "image", self.img_unchecked,
                                  ("selected", self.img_checked), width=size + self._px(8), sticky="w")
        self.style.layout("TCheckbutton", [("Checkbutton.padding", {"sticky": "nswe", "children": [
            ("Check.indicator", {"side": "left", "sticky": ""}),
            ("Checkbutton.focus", {"side": "left", "sticky": "", "children": [
                ("Checkbutton.label", {"sticky": "nswe"})]})]})])

    def _paint_check_indicator(self, colors):
        size = self.img_checked.width()
        for image, fill, edge in ((self.img_unchecked, colors["field"], colors["muted"]),
                                  (self.img_checked, colors["accent"], colors["accent"])):
            image.put(edge, to=(0, 0, size, size))
            image.put(fill, to=(1, 1, size - 1, size - 1))
        # Two strokes of the check mark, in coordinates relative to the box size
        stroke = max(2, size // 8)
        for (x0, y0), (x1, y1) in (((0.22, 0.48), (0.42, 0.68)), ((0.42, 0.68), (0.78, 0.30))):
            for i in range(size + 1):
                x = int((x0 + (x1 - x0) * i / size) * size)
                y = int((y0 + (y1 - y0) * i / size) * size)
                self.img_checked.put(colors["on_accent"], to=(x, y, x + stroke, y + stroke))

    def _resolved_theme(self):
        choice = self.var_theme.get()
        return detect_system_theme() if choice == "system" else choice

    def _apply_theme(self):
        """(Re)styles every widget from the active palette. Safe to call at any time."""
        name = self._resolved_theme()
        self.active_theme = name
        c = self.palette = PALETTES[name]
        px = self._px
        s = self.style
        
        self.configure(bg=c["bg"])
        s.configure(".", background=c["bg"], foreground=c["text"], font=self.font_body,
                    bordercolor=c["border"], lightcolor=c["surface"], darkcolor=c["surface"],
                    troughcolor=c["subtle"], focuscolor=c["accent"],
                    selectbackground=c["accent"], selectforeground=c["on_accent"],
                    insertcolor=c["text"])
        
        s.configure("TFrame", background=c["bg"])
        s.configure("Card.TFrame", background=c["surface"], relief="solid", borderwidth=1,
                    bordercolor=c["border"], lightcolor=c["surface"], darkcolor=c["surface"])
        s.configure("Surface.TFrame", background=c["surface"])
        s.configure("Divider.TFrame", background=c["border"])
        
        for style_name, fg, bg, font in (
            ("Heading.TLabel", c["text"], c["bg"], self.font_heading),
            ("Sub.TLabel", c["muted"], c["bg"], self.font_small),
            ("Card.TLabel", c["text"], c["surface"], self.font_body),
            ("Strong.TLabel", c["text"], c["surface"], self.font_strong),
            ("Status.TLabel", c["text"], c["surface"], self.font_heading),
            ("Muted.TLabel", c["muted"], c["surface"], self.font_small),
            ("Success.TLabel", c["success"], c["surface"], self.font_small),
            ("Warning.TLabel", c["warning"], c["surface"], self.font_small),
            ("Error.TLabel", c["error"], c["surface"], self.font_small),
        ):
            s.configure(style_name, foreground=fg, background=bg, font=font)
        
        # Buttons: secondary by default, accent for the single primary action
        s.configure("TButton", padding=(px(12), px(5)), background=c["surface"], foreground=c["text"],
                    bordercolor=c["border"], lightcolor=c["surface"], darkcolor=c["surface"],
                    relief="solid", anchor="center")
        s.map("TButton",
              background=[("disabled", c["surface"]), ("pressed", c["border"]), ("active", c["subtle"])],
              lightcolor=[("pressed", c["border"]), ("active", c["subtle"])],
              darkcolor=[("pressed", c["border"]), ("active", c["subtle"])],
              foreground=[("disabled", c["muted"])],
              bordercolor=[("focus", c["accent"])])
        
        s.configure("Primary.TButton", padding=(px(12), px(8)), font=self.font_strong,
                    background=c["accent"], foreground=c["on_accent"], bordercolor=c["accent"],
                    lightcolor=c["accent"], darkcolor=c["accent"], focuscolor=c["on_accent"])
        s.map("Primary.TButton",
              background=[("disabled", c["subtle"]), ("active", c["accent_hover"])],
              lightcolor=[("disabled", c["subtle"]), ("active", c["accent_hover"])],
              darkcolor=[("disabled", c["subtle"]), ("active", c["accent_hover"])],
              bordercolor=[("disabled", c["subtle"]), ("focus", c["text"])],
              foreground=[("disabled", c["muted"])])
        
        # Segmented control (radio buttons without the indicator)
        s.layout("Seg.TRadiobutton", [("Button.border", {"sticky": "nswe", "children": [
            ("Button.focus", {"sticky": "nswe", "children": [
                ("Button.padding", {"sticky": "nswe", "children": [
                    ("Button.label", {"sticky": "nswe"})]})]})]})])
        s.configure("Seg.TRadiobutton", padding=(px(10), px(3)), anchor="center", relief="solid",
                    font=self.font_small, background=c["surface"], foreground=c["muted"],
                    bordercolor=c["border"], lightcolor=c["surface"], darkcolor=c["surface"])
        s.map("Seg.TRadiobutton",
              background=[("selected", c["accent"]), ("active", c["subtle"])],
              lightcolor=[("selected", c["accent"]), ("active", c["subtle"])],
              darkcolor=[("selected", c["accent"]), ("active", c["subtle"])],
              foreground=[("selected", c["on_accent"]), ("active", c["text"])],
              bordercolor=[("focus", c["text"]), ("selected", c["accent"])])
        
        for field in ("TEntry", "TSpinbox"):
            s.configure(field, padding=px(5), fieldbackground=c["field"], foreground=c["text"],
                        bordercolor=c["border"], lightcolor=c["field"], darkcolor=c["field"],
                        arrowcolor=c["text"], arrowsize=px(11), background=c["surface"])
            s.map(field,
                  fieldbackground=[("readonly", c["subtle"]), ("disabled", c["subtle"])],
                  lightcolor=[("focus", c["accent"])],
                  bordercolor=[("focus", c["accent"])],
                  foreground=[("disabled", c["muted"])])
        
        s.configure("TCheckbutton", background=c["surface"], foreground=c["text"])
        s.map("TCheckbutton", background=[("active", c["surface"])])
        self._paint_check_indicator(c)
        
        for bar, color, thickness in (("Overall.Horizontal.TProgressbar", c["accent"], 8),
                                      ("Task.Horizontal.TProgressbar", c["accent"], 5)):
            s.configure(bar, background=color, troughcolor=c["subtle"], bordercolor=c["subtle"],
                        lightcolor=color, darkcolor=color, thickness=px(thickness))
        
        s.configure("Vertical.TScrollbar", background=c["subtle"], troughcolor=c["surface"],
                    bordercolor=c["surface"], lightcolor=c["subtle"], darkcolor=c["subtle"],
                    arrowcolor=c["muted"], arrowsize=px(12))
        s.map("Vertical.TScrollbar", background=[("active", c["border"])])
        
        # Classic Tk widgets are not covered by ttk styles
        for text in (self.text_urls, self.log_area):
            text.configure(bg=c["field"], fg=c["text"], insertbackground=c["text"],
                           selectbackground=c["accent"], selectforeground=c["on_accent"])
        self.text_urls.configure(highlightbackground=c["border"], highlightcolor=c["accent"])
        self.log_area.configure(bg=c["surface"])
        self.lbl_placeholder.configure(bg=c["field"], fg=c["muted"])
        self.scroll_frame.canvas.configure(bg=c["surface"])
        for level, color in (("INFO", c["muted"]), ("SUCCESS", c["success"]),
                             ("WARNING", c["warning"]), ("ERROR", c["error"])):
            self.log_area.tag_config(level, foreground=color)
        
        self._apply_titlebar_theme(name == "dark")

    def _apply_titlebar_theme(self, dark):
        """Matches the native Windows title bar to the theme (no-op elsewhere)."""
        if sys.platform != "win32":
            return
        try:
            import ctypes
            self.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.winfo_id())
            value = ctypes.c_int(1 if dark else 0)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(value), ctypes.sizeof(value))
        except Exception:
            pass

    def _watch_system_theme(self):
        """Follows live OS theme changes while 'System' is selected (cheap on Windows only)."""
        if sys.platform == "win32":
            if self.var_theme.get() == "system" and detect_system_theme() != self.active_theme:
                self._apply_theme()
            self.after(2000, self._watch_system_theme)

    # ------------------------------------------------------------------- layout

    def _segmented(self, parent, variable, options, command=None):
        frame = ttk.Frame(parent, style="Surface.TFrame")
        for value, label in options:
            ttk.Radiobutton(frame, text=label, value=value, variable=variable,
                            style="Seg.TRadiobutton", command=command).pack(side=tk.LEFT)
        return frame

    def _build_ui(self):
        """Header on top, inputs in a fixed left column, live status in the flexible right one."""
        px = self._px
        root = ttk.Frame(self, padding=px(16))
        root.pack(fill=tk.BOTH, expand=True)
        root.columnconfigure(0, minsize=px(360))
        root.columnconfigure(1, weight=1)
        root.rowconfigure(1, weight=1)
        
        header = ttk.Frame(root)
        header.grid(row=0, column=0, columnspan=2, sticky=tk.EW, pady=(0, px(14)))
        titles = ttk.Frame(header)
        titles.pack(side=tk.LEFT)
        ttk.Label(titles, text="Archive.org Downloader", style="Heading.TLabel").pack(anchor=tk.W)
        ttk.Label(titles, text=f"Version {__version__}", style="Sub.TLabel").pack(anchor=tk.W)
        self._segmented(header, self.var_theme,
                        (("system", "System"), ("light", "Light"), ("dark", "Dark")),
                        command=self._apply_theme).pack(side=tk.RIGHT)
        
        left = ttk.Frame(root)
        left.grid(row=1, column=0, sticky=tk.NSEW, padx=(0, px(14)))
        right = ttk.Frame(root)
        right.grid(row=1, column=1, sticky=tk.NSEW)
        
        self._build_inputs(left)
        self._build_status(right)

    def _build_inputs(self, parent):
        px = self._px
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        
        # --- Links
        links = ttk.Frame(parent, style="Card.TFrame", padding=px(14))
        links.grid(row=0, column=0, sticky=tk.NSEW, pady=(0, px(10)))
        ttk.Label(links, text="Links", style="Strong.TLabel").pack(anchor=tk.W)
        ttk.Label(links, text="One item, file or search URL per line", style="Muted.TLabel").pack(anchor=tk.W, pady=(0, px(6)))
        self.text_urls = tk.Text(links, height=4, width=1, wrap="char", undo=True, font=self.font_mono,
                                 relief="flat", borderwidth=0, highlightthickness=1, padx=px(8), pady=px(6))
        self.text_urls.pack(fill=tk.BOTH, expand=True)
        self.lbl_placeholder = tk.Label(self.text_urls, text="https://archive.org/details/\u2026",
                                        font=self.font_mono, borderwidth=0, cursor="xterm")
        self.lbl_placeholder.bind("<Button-1>", lambda e: self.text_urls.focus_set())
        self.text_urls.bind("<<Modified>>", self._on_urls_modified)
        self.text_urls.bind("<Tab>", self._focus_next)
        self.text_urls.bind("<Control-Return>", self._on_shortcut_start)
        
        # Restore previously unfinished session URLs
        self.text_urls.insert("1.0", self.app_config.get("last_urls", ""))
        self._on_urls_modified()
        
        # --- Options
        options = ttk.Frame(parent, style="Card.TFrame", padding=px(14))
        options.grid(row=1, column=0, sticky=tk.EW, pady=(0, px(10)))
        options.columnconfigure(0, weight=1)
        
        ttk.Label(options, text="Save to", style="Muted.TLabel").grid(row=0, column=0, columnspan=2, sticky=tk.W)
        self.var_folder = tk.StringVar(value=self.app_config["download_folder"])
        folder_entry = ttk.Entry(options, textvariable=self.var_folder, state='readonly', width=1)
        folder_entry.grid(row=1, column=0, sticky=tk.NSEW, padx=(0, px(6)))
        folder_entry.bind("<Configure>", lambda e: folder_entry.xview_moveto(1))
        self.var_folder.trace_add("write", lambda *a: folder_entry.after_idle(folder_entry.xview_moveto, 1))
        ttk.Button(options, text="Browse\u2026", command=self._browse_folder).grid(row=1, column=1, sticky=tk.NSEW)
        
        ttk.Label(options, text="File types (e.g. .mp3, .pdf \u2013 empty means all)", style="Muted.TLabel").grid(
            row=2, column=0, columnspan=2, sticky=tk.W, pady=(px(10), 0))
        self.var_exts = tk.StringVar(value=self.app_config["allowed_extensions"])
        ttk.Entry(options, textvariable=self.var_exts, width=1).grid(row=3, column=0, columnspan=2, sticky=tk.EW)
        
        limits = ttk.Frame(options, style="Surface.TFrame")
        limits.grid(row=4, column=0, columnspan=2, sticky=tk.EW, pady=(px(10), 0))
        ttk.Label(limits, text="Parallel downloads", style="Muted.TLabel").grid(row=0, column=0, sticky=tk.W)
        ttk.Label(limits, text="Speed limit (0 = none)", style="Muted.TLabel").grid(row=0, column=1, sticky=tk.W, padx=(px(14), 0))
        
        self.var_workers = tk.IntVar(value=self.app_config["parallel_downloads"])
        ttk.Spinbox(limits, from_=1, to=20, textvariable=self.var_workers, width=8).grid(row=1, column=0, sticky=tk.W)
        
        bandwidth = ttk.Frame(limits, style="Surface.TFrame")
        bandwidth.grid(row=1, column=1, sticky=tk.W, padx=(px(14), 0))
        self.var_bw_val = tk.StringVar(value=self.app_config["bandwidth_value"])
        ttk.Entry(bandwidth, textvariable=self.var_bw_val, width=7).pack(side=tk.LEFT, padx=(0, px(6)))
        self.var_bw_unit = tk.StringVar(value=self.app_config["bandwidth_unit"])
        self._segmented(bandwidth, self.var_bw_unit, (("KB/s", "KB/s"), ("MB/s", "MB/s"))).pack(side=tk.LEFT)
        
        self.var_bw_val.trace_add("write", self._on_bandwidth_change)
        self.var_bw_unit.trace_add("write", self._on_bandwidth_change)
        
        # The worker pool is created once, so later changes need an app restart
        self.lbl_workers_note = ttk.Label(limits, text="Restart the app to change the parallel count.", style="Muted.TLabel")
        self.lbl_workers_note.grid(row=2, column=0, columnspan=2, sticky=tk.W, pady=(px(4), 0))
        self.lbl_workers_note.grid_remove()
        
        self.var_download_desc = tk.BooleanVar(value=self.app_config["download_description"])
        ttk.Checkbutton(options, text="Save item description (HTML)", variable=self.var_download_desc).grid(
            row=5, column=0, columnspan=2, sticky=tk.W, pady=(px(10), 0))
        
        # --- Actions
        actions = ttk.Frame(parent)
        actions.grid(row=2, column=0, sticky=tk.EW)
        actions.columnconfigure(0, weight=1)
        self.btn_start = ttk.Button(actions, text="Start download", style="Primary.TButton", command=self._start_process)
        self.btn_start.grid(row=0, column=0, sticky=tk.NSEW, padx=(0, px(8)))
        self.btn_stop = ttk.Button(actions, text="Cancel all", command=self._stop_process, state=tk.DISABLED)
        self.btn_stop.grid(row=0, column=1, sticky=tk.NSEW)

    def _build_status(self, parent):
        px = self._px
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(2, weight=1)
        
        # --- Summary
        summary = ttk.Frame(parent, style="Card.TFrame", padding=px(14))
        summary.grid(row=0, column=0, sticky=tk.EW, pady=(0, px(10)))
        summary.columnconfigure(0, weight=1)
        self.lbl_status = ttk.Label(summary, style="Status.TLabel")
        self.lbl_status.grid(row=0, column=0, sticky=tk.W)
        self.lbl_global_speed = ttk.Label(summary, style="Strong.TLabel")
        self.lbl_global_speed.grid(row=0, column=1, sticky=tk.E)
        self.prog_overall = ttk.Progressbar(summary, orient=tk.HORIZONTAL, mode='determinate',
                                            style="Overall.Horizontal.TProgressbar")
        self.prog_overall.grid(row=1, column=0, columnspan=2, sticky=tk.EW, pady=px(8))
        self.lbl_overall = ttk.Label(summary, style="Muted.TLabel")
        self.lbl_overall.grid(row=2, column=0, sticky=tk.W)
        self.lbl_eta = ttk.Label(summary, style="Muted.TLabel")
        self.lbl_eta.grid(row=2, column=1, sticky=tk.E)
        
        # --- View switcher
        self.var_view = tk.StringVar(value="downloads")
        switcher = ttk.Frame(parent, style="Surface.TFrame")
        switcher.grid(row=1, column=0, sticky=tk.W, pady=(0, px(8)))
        ttk.Radiobutton(switcher, text="Downloads", value="downloads", variable=self.var_view,
                        style="Seg.TRadiobutton", command=self._show_view).pack(side=tk.LEFT)
        self.btn_log_view = ttk.Radiobutton(switcher, text="Activity log", value="log", variable=self.var_view,
                                            style="Seg.TRadiobutton", command=self._show_view)
        self.btn_log_view.pack(side=tk.LEFT)
        
        # --- Downloads list
        self.view_downloads = ttk.Frame(parent, style="Card.TFrame", padding=px(2))
        self.view_downloads.grid(row=2, column=0, sticky=tk.NSEW)
        self.scroll_frame = ScrollableFrame(self.view_downloads, style="Surface.TFrame")
        self.scroll_frame.pack(fill=tk.BOTH, expand=True)
        self.lbl_empty = ttk.Label(self.view_downloads, style="Muted.TLabel", justify="center",
                                   text="No active downloads.\nAdd links on the left, then press Start (Ctrl+Enter).")
        
        # --- Log
        self.view_log = ttk.Frame(parent, style="Card.TFrame", padding=px(2))
        self.view_log.grid(row=2, column=0, sticky=tk.NSEW)
        scrollbar = ttk.Scrollbar(self.view_log, orient="vertical")
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_area = tk.Text(self.view_log, width=1, height=1, wrap="word", state=tk.DISABLED,
                                font=self.font_mono, relief="flat", borderwidth=0, highlightthickness=0,
                                padx=px(10), pady=px(8), yscrollcommand=scrollbar.set)
        self.log_area.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.config(command=self.log_area.yview)
        
        self._show_view()

    # ----------------------------------------------------------------- behavior

    def _show_view(self):
        if self.var_view.get() == "log":
            self.view_log.tkraise()
            self.log_error_count = 0
            self.btn_log_view.config(text="Activity log")
        else:
            self.view_downloads.tkraise()

    def _on_urls_modified(self, event=None):
        if self.text_urls.get("1.0", "end-1c"):
            self.lbl_placeholder.place_forget()
        else:
            self.lbl_placeholder.place(x=self._px(8), y=self._px(6))
        self.text_urls.edit_modified(False)

    def _focus_next(self, event):
        event.widget.tk_focusNext().focus_set()
        return "break"

    def _on_shortcut_start(self, event=None):
        if self.btn_start.instate(["!disabled"]):
            self._start_process()
        return "break"

    def _browse_folder(self):
        folder = filedialog.askdirectory(initialdir=self.var_folder.get())
        if folder: 
            self.var_folder.set(folder)

    def _get_current_bandwidth_limit(self):
        """Safely parses textual bandwidth input to bytes per second."""
        try:
            val_str = self.var_bw_val.get().strip().replace(',', '.')
            if not val_str: 
                return 0
            val = float(val_str)
            if val <= 0: 
                return 0
            
            unit = self.var_bw_unit.get()
            multiplier = 1024 * 1024 if unit == "MB/s" else 1024
            return int(val * multiplier)
        except ValueError:
            return 0

    def _on_bandwidth_change(self, *args):
        if self.engine:
            limit = self._get_current_bandwidth_limit()
            self.engine.set_bandwidth_limit(limit)

    def _log_to_gui(self, level, message):
        """Thread-safe logging utility routing to both UI and disk."""
        # File logging
        if level == "ERROR":
            self.file_logger.error(message)
        elif level == "WARNING":
            self.file_logger.warning(message)
        else:
            # Map logical SUCCESS to standard INFO level in files
            prefix = "[SUCCESS] " if level == "SUCCESS" else ""
            self.file_logger.info(f"{prefix}{message}")

        # GUI logging
        self.log_area.config(state=tk.NORMAL)
        self.log_area.insert(tk.END, f"[{level}] {message}\n", level)
        self.log_area.see(tk.END)
        self.log_area.config(state=tk.DISABLED)
        
        # Surface unseen errors on the tab, since the log may be hidden
        if level == "ERROR" and self.var_view.get() != "log":
            self.log_error_count += 1
            self.btn_log_view.config(text=f"Activity log ({self.log_error_count} new errors)"
                                     if self.log_error_count > 1 else "Activity log (1 new error)")

    def _print_final_summary(self):
        """Generates a highly visible summary block in the log upon full completion."""
        summary = (
            f"\n{'='*55}\n"
            f"✅ BATCH EXECUTION FINISHED\n"
            f"{'='*55}\n"
            f"Total Processed: {self.stats['total']}\n"
            f"Success:         {self.stats['success']}\n"
            f"Errors:          {self.stats['error']}\n"
            f"Cancelled:       {self.stats['cancelled']}\n"
            f"{'='*55}"
        )
        self._log_to_gui("SUCCESS", summary)
        self.btn_stop.config(state=tk.DISABLED)

    def _check_batch_finished(self):
        """Prints the summary once every counted file has reached a final state."""
        if self.stats['total'] > 0 and self.stats['completed'] == self.stats['total']:
            self._print_final_summary()

    def _refresh_status(self):
        """Derives the headline, counters and empty state from the statistical model."""
        total, done = self.stats['total'], self.stats['completed']
        running = total > done
        
        if self.is_discovering and not running:
            status = "Looking up files\u2026"
        elif running:
            status = f"Downloading \u2013 {int(done * 100 / total)}%"
        elif total == 0:
            status = "Ready"
        elif self.stats['error']:
            status = "Finished with errors"
        elif self.stats['cancelled']:
            status = "Stopped"
        else:
            status = "All files downloaded"
        self.lbl_status.config(text=status)
        
        if total == 0:
            detail = "Nothing queued"
        else:
            detail = f"{done} of {total} files processed"
            in_progress = sum(1 for ui in self.active_tasks_ui.values() if ui['last_status'] == 'started')
            waiting = max(0, total - done - in_progress)
            if waiting:
                detail += f"  \u00b7  {waiting} waiting"
            for key, label in (('error', "failed"), ('cancelled', "cancelled")):
                if self.stats[key]:
                    detail += f"  \u00b7  {self.stats[key]} {label}"
        self.lbl_overall.config(text=detail)
        
        if not running:
            self.lbl_global_speed.config(text="")
            self.lbl_eta.config(text="")
        
        if self.active_tasks_ui:
            self.lbl_empty.place_forget()
        else:
            self.lbl_empty.place(relx=0.5, rely=0.5, anchor="center")
            self.lbl_empty.lift()

    def _fit_text(self, text, font, max_width):
        """Middle-truncates so that both the start of a name and its extension stay readable."""
        if max_width <= 1 or font.measure(text) <= max_width:
            return text
        low, high = 2, len(text)
        while low < high:
            keep = (low + high + 1) // 2
            candidate = text[:keep - keep // 2] + "\u2026" + text[-(keep // 2):]
            if font.measure(candidate) <= max_width:
                low = keep
            else:
                high = keep - 1
        return text[:low - low // 2] + "\u2026" + text[-(low // 2):]

    def _create_task_ui(self, task_id, filename, total_size):
        """Generates dynamic row elements for actively downloading files."""
        if task_id in self.active_tasks_ui: 
            # A restarted task has been picked up by a worker again
            self.active_tasks_ui[task_id]['last_status'] = 'started'
            self._set_detail(task_id, "Starting\u2026")
            self._refresh_status()
            return

        px = self._px
        row_frame = ttk.Frame(self.scroll_frame.scrollable_frame, style="Surface.TFrame")
        row_frame.pack(fill=tk.X)
        body = ttk.Frame(row_frame, style="Surface.TFrame", padding=(px(12), px(10)))
        body.pack(fill=tk.X)
        ttk.Frame(row_frame, style="Divider.TFrame", height=1).pack(fill=tk.X)
        body.columnconfigure(0, weight=1)
        
        name_lbl = ttk.Label(body, style="Card.TLabel", width=1, anchor="w")
        name_lbl.grid(row=0, column=0, sticky=tk.EW)
        name_lbl.bind("<Configure>", lambda e: name_lbl.config(
            text=self._fit_text(filename, self.font_body, e.width - px(4))))
        
        pct_lbl = ttk.Label(body, text="0%", style="Muted.TLabel", anchor="e")
        pct_lbl.grid(row=0, column=1, sticky=tk.E, padx=(px(8), 0))
        
        prog = ttk.Progressbar(body, orient=tk.HORIZONTAL, mode='determinate', maximum=max(1, total_size),
                               style="Task.Horizontal.TProgressbar")
        prog.grid(row=1, column=0, columnspan=2, sticky=tk.EW, pady=px(6))
        
        spd_lbl = ttk.Label(body, text=f"Starting\u2026  \u00b7  {format_size(total_size)}",
                            style="Muted.TLabel", width=1, anchor="w")
        spd_lbl.grid(row=2, column=0, columnspan=2, sticky=tk.EW)
        spd_lbl.bind("<Configure>", lambda e: spd_lbl.config(wraplength=e.width))
        
        btn_action = ttk.Button(body, text="Cancel", width=8, command=lambda: self._cancel_single_task(task_id))
        btn_action.grid(row=0, column=2, rowspan=3, padx=(px(14), 0))

        self.active_tasks_ui[task_id] = {
            'frame': row_frame,
            'prog': prog,
            'pct_lbl': pct_lbl,
            'spd_lbl': spd_lbl,
            'btn': btn_action,
            'last_status': 'started',
            'total': total_size
        }
        self._refresh_status()

    def _set_detail(self, task_id, text, style="Muted.TLabel"):
        if task_id in self.active_tasks_ui:
            self.active_tasks_ui[task_id]['spd_lbl'].config(text=text, style=style)

    def _update_task_ui(self, task_id, current_bytes, speed_bps=0, eta_seconds=-1):
        """Updates values for dynamic UI rows."""
        if task_id in self.active_tasks_ui:
            ui = self.active_tasks_ui[task_id]
            ui['prog']['value'] = current_bytes
            if ui['total'] > 0:
                percent = int((current_bytes / ui['total']) * 100)
                ui['pct_lbl'].config(text=f"{percent}%")
            if speed_bps >= 0 and eta_seconds >= 0:
                self._set_detail(task_id, f"{format_size(current_bytes)} of {format_size(ui['total'])}"
                                          f"  \u00b7  {format_size(speed_bps)}/s"
                                          f"  \u00b7  {format_time(eta_seconds)} left")

    def _set_task_ui_state(self, task_id, detail, btn_text, btn_cmd, style="Muted.TLabel"):
        """Modifies button configuration for specific states (e.g. Cancel -> Retry)."""
        if task_id in self.active_tasks_ui:
            self._set_detail(task_id, detail, style)
            self.active_tasks_ui[task_id]['btn'].config(text=btn_text, command=lambda: btn_cmd(task_id))

    def _remove_task_ui(self, task_id):
        """Cleans up UI elements to prevent memory leaks after completion."""
        if task_id in self.active_tasks_ui:
            self.active_tasks_ui[task_id]['frame'].destroy()
            del self.active_tasks_ui[task_id]
            self._refresh_status()

    def _cancel_single_task(self, task_id):
        if self.engine: 
            self.engine.cancel_task(task_id)

    def _restart_single_task(self, task_id):
        """Safely decrements failure statistics and returns task to the queue."""
        if self.engine and task_id in self.active_tasks_ui:
            last_status = self.active_tasks_ui[task_id].get('last_status')
            
            # Revert stats to correctly reflect the new active state
            if last_status == 'cancelled': 
                self.stats['cancelled'] = max(0, self.stats['cancelled'] - 1)
            elif last_status == 'error': 
                self.stats['error'] = max(0, self.stats['error'] - 1)
                
            self.stats['completed'] = max(0, self.stats['completed'] - 1)
            
            self._set_task_ui_state(task_id, "Waiting in queue\u2026", "Cancel", self._cancel_single_task)
            self.active_tasks_ui[task_id]['prog']['value'] = 0
            self.active_tasks_ui[task_id]['pct_lbl'].config(text="0%")
            self.active_tasks_ui[task_id]['last_status'] = 'queued'
            self.btn_stop.config(state=tk.NORMAL)
            self._update_overall_progress()
            self.engine.restart_task(task_id)

    def _update_overall_progress(self):
        """Synchronizes the visual progress bar with the statistical model."""
        self.prog_overall['maximum'] = max(1, self.stats['total'])
        self.prog_overall['value'] = self.stats['completed']
        self._refresh_status()

    def _process_queue(self):
        """
        The polling mechanism. Reads messages dispatched by background workers 
        and updates the Tkinter UI. It executes on the main thread safely.
        """
        try:
            while True:
                msg = self.message_queue.get_nowait()
                msg_type = msg.get('type')

                if msg_type == 'log':
                    self._log_to_gui(msg['level'], msg['message'])
                
                elif msg_type == 'tasks_added':
                    # Incremental total update directly from the discovery thread
                    self.stats['total'] += msg['count']
                    self._update_overall_progress()

                elif msg_type == 'task_status':
                    status = msg['status']
                    task_id = msg['task_id']
                    
                    if status == 'started':
                        self._create_task_ui(task_id, msg['filename'], msg['total'])
                    elif status == 'progress':
                        self._update_task_ui(task_id, msg['current'], msg.get('speed_bps', -1), msg.get('eta_seconds', -1))
                    elif status in ('done', 'cancelled', 'error'):
                        # Aggregate terminal states to logically advance the progress bar
                        self.stats['completed'] += 1
                        
                        if status == 'done': self.stats['success'] += 1
                        elif status == 'error': self.stats['error'] += 1
                        elif status == 'cancelled': self.stats['cancelled'] += 1
                        
                        if status == 'done':
                            self._remove_task_ui(task_id)
                        elif task_id in self.active_tasks_ui:
                            # Keep failed/cancelled items visible for restart actions
                            self.active_tasks_ui[task_id]['last_status'] = status
                            if status == 'cancelled':
                                self._set_task_ui_state(task_id, "Cancelled", "Retry", self._restart_single_task, "Warning.TLabel")
                            else:
                                reason = " ".join(str(msg.get('error_msg', "")).split())
                                self._set_task_ui_state(task_id, f"Failed: {reason}" if reason else "Failed",
                                                        "Retry", self._restart_single_task, "Error.TLabel")

                        self._update_overall_progress()

                        # While discovery runs, more files may follow; 'process_finished' checks then
                        if not self.is_discovering:
                            self._check_batch_finished()
                
                elif msg_type == 'global_speed_update':
                    if self.stats['completed'] < self.stats['total']:
                        self.lbl_global_speed.config(text=f"{format_size(msg['speed_bps'])}/s")
                        self.lbl_eta.config(text=f"{format_time(msg['eta_seconds'])} remaining")
                
                elif msg_type == 'process_finished':
                    # Allows users to continuously feed new URLs into the engine
                    self.is_discovering = False
                    self.btn_start.config(state=tk.NORMAL)
                    if self.stats['total'] == 0:
                        self.btn_stop.config(state=tk.DISABLED)
                    self._check_batch_finished()
                    self._refresh_status()

                self.message_queue.task_done()
        except queue.Empty:
            pass
        finally:
            self.after(50, self._process_queue)

    def _start_process(self):
        urls = [u.strip() for u in self.text_urls.get("1.0", tk.END).splitlines() if u.strip()]
        if not urls:
            messagebox.showwarning("Input Error", "Please enter at least one URL.")
            return

        base_path = self.var_folder.get()
        if not os.path.exists(base_path):
            try: 
                os.makedirs(base_path)
            except OSError as e:
                messagebox.showerror("Path Error", f"Cannot access output folder:\n{e}")
                return

        exts_raw = self.var_exts.get()
        allowed_exts = [ext if ext.startswith('.') else f".{ext}" for ext in (exts_raw.split(',') if exts_raw else []) if ext.strip()]

        # Clean slate logic: if system is completely idle from a previous run, reset UI
        if self.stats['total'] > 0 and self.stats['completed'] == self.stats['total']:
            self.stats = {'total': 0, 'completed': 0, 'success': 0, 'error': 0, 'cancelled': 0}
            for widget in self.scroll_frame.scrollable_frame.winfo_children():
                widget.destroy()
            self.active_tasks_ui.clear()
            self.scroll_frame.canvas.yview_moveto(0)
            self._update_overall_progress()
            self._log_to_gui("INFO", "--- New Download Session ---")

        # Thread-safe extraction of UI boolean flag
        download_desc_flag = self.var_download_desc.get()

        if self.engine is None:
            try:
                workers = self.var_workers.get()
            except tk.TclError:
                workers = 3 # Fallback if user left it empty or typed a char
                self.var_workers.set(3)
            bw_limit = self._get_current_bandwidth_limit()
            self.engine = ArchiveEngine(self.message_queue, workers, bw_limit)
            self.lbl_workers_note.grid()
        
        self.engine.is_discovery_aborted = False
        self.is_discovering = True
        self.btn_stop.config(state=tk.NORMAL)
        self.btn_start.config(state=tk.DISABLED)
        self.var_view.set("downloads")
        self._show_view()
        self._refresh_status()
        
        # Offload URL discovery to a background thread to prevent GUI freezing
        threading.Thread(
            target=self._discovery_flow, 
            args=(urls, base_path, allowed_exts, download_desc_flag), 
            daemon=True
        ).start()

    def _discovery_flow(self, urls, base_path, allowed_exts, download_desc_flag):
        """Background process that queries Archive.org API to construct task manifests."""
        try:
            self.engine.send_log("INFO", "Initializing discovery sequence...")
            # identifier -> None (whole item) or a set of requested files/folders
            selections = {}

            for url in urls:
                if self.engine.is_discovery_aborted: 
                    return
                parsed = self.engine.parse_url(url)
                if not parsed: 
                    self.engine.send_log("WARNING", f"Could not parse URL: {url}")
                    continue
                
                if parsed['type'] == 'search':
                    for found in self.engine.search_items(parsed['query']):
                        selections[found] = None
                elif parsed['type'] == 'details' or not parsed['path']:
                    selections[parsed['identifier']] = None
                else:
                    paths = selections.setdefault(parsed['identifier'], set())
                    # A whole-item request wins over individual files
                    if paths is not None:
                        paths.add(parsed['path'])

            if not selections:
                self.engine.send_log("WARNING", "No valid items found from provided URLs.")
                return

            for identifier, wanted_paths in selections.items():
                if self.engine.is_discovery_aborted: 
                    return
                self.engine.send_log("INFO", f"Fetching metadata for '{identifier}'...")
                
                api_url = f"{ARCHIVE_API_BASE}/metadata/{identifier}"
                try: 
                    response = self.engine._session.get(api_url, timeout=30)
                    response.raise_for_status()
                    metadata = response.json()
                except Exception as api_err: 
                    self.engine.send_log("ERROR", f"[{identifier}] API connection failed: {api_err}")
                    continue

                # Robust JSON traversal avoiding NoneType exceptions
                meta_dict = metadata.get('metadata') or {}
                title = meta_dict.get('title', identifier)
                title = title[0] if isinstance(title, list) else str(title)
                item_dir = os.path.join(base_path, self.engine.sanitize_filename(title))
                
                try:
                    os.makedirs(item_dir, exist_ok=True)
                except OSError as os_err:
                    self.engine.send_log("ERROR", f"[{identifier}] Failed to create directory '{item_dir}': {os_err}")
                    continue
                
                # Fast, zero-overhead HTML Description generation from memory
                if download_desc_flag:
                    description = meta_dict.get('description')
                    if description:
                        desc_text = description[0] if isinstance(description, list) else str(description)
                        desc_file_path = os.path.join(item_dir, "description.html")
                        try:
                            with open(desc_file_path, "w", encoding="utf-8") as html_file:
                                html_file.write(f"<!DOCTYPE html>\n<html>\n<head>\n<meta charset='utf-8'>\n<title>{title}</title>\n</head>\n<body>\n{desc_text}\n</body>\n</html>")
                            self.engine.send_log("SUCCESS", f"[{identifier}] Saved description to description.html")
                        except OSError as os_err:
                            self.engine.send_log("ERROR", f"[{identifier}] Failed to save description.html: {os_err}")

                files_list = metadata.get('files') or []
                item_tasks = []
                unmatched_paths = set(wanted_paths or ())
                
                for file_info in files_list:
                    if not isinstance(file_info, dict):
                        continue
                        
                    filename_raw = file_info.get('name')
                    if not filename_raw or str(filename_raw).endswith(('_meta.xml', '_files.xml')): 
                        continue
                        
                    filename_raw = str(filename_raw)
                    if wanted_paths is not None:
                        matches = {p for p in wanted_paths
                                   if filename_raw == p or filename_raw.startswith(p + '/')}
                        if not matches:
                            continue
                        unmatched_paths -= matches

                    if allowed_exts and not any(filename_raw.lower().endswith(ext) for ext in allowed_exts): 
                        continue

                    safe_rel_path = self.engine.sanitize_relative_path(filename_raw)
                    full_filepath = os.path.join(item_dir, safe_rel_path)
                    
                    try:
                        # Ensures deep directory structures are created before queueing
                        os.makedirs(os.path.dirname(full_filepath), exist_ok=True)
                    except OSError as os_err:
                        self.engine.send_log("ERROR", f"[{identifier}] Failed to create sub-directory: {os_err}")
                        continue

                    task = DownloadTask(
                        url=f"{ARCHIVE_API_BASE}/download/{identifier}/{quote(filename_raw)}",
                        filepath=full_filepath,
                        expected_size=int(file_info.get('size', 0)),
                        item_identifier=identifier,
                        item_title=title,
                        md5=file_info.get('md5'),
                        sha1=file_info.get('sha1')
                    )
                    item_tasks.append(task)

                for missing in sorted(unmatched_paths):
                    self.engine.send_log("WARNING", f"[{identifier}] Not found in item: {missing}")

                # The count must reach the UI queue before the first worker can report a result
                if item_tasks:
                    self.message_queue.put({'type': 'tasks_added', 'count': len(item_tasks)})
                    for task in item_tasks:
                        self.engine.submit_task(task)
            
        except Exception as critical_err:
            # Prevents silent background thread crashes (Anti-pattern mitigation)
            self.engine.send_log("ERROR", f"Critical failure in discovery thread: {critical_err}")
        finally:
            # Guaranteed to release UI locks regardless of errors
            self.message_queue.put({'type': 'process_finished'})

    def _stop_process(self):
        """Triggers global cancellation without dismantling the engine."""
        if self.engine:
            self._log_to_gui("WARNING", "Global cancellation requested. Cancelling active tasks...")
            self.engine.cancel_all()
            self.btn_stop.config(state=tk.DISABLED)
            self.btn_start.config(state=tk.NORMAL)
            self.lbl_global_speed.config(text="")
            self.lbl_eta.config(text="")

    def _on_close(self):
        """Handles application shutdown gracefully and saves session configurations."""
        try:
            current_urls = self.text_urls.get("1.0", tk.END).strip()
            
            # Logic: If tasks were queued and ALL of them successfully finished, clear URLs.
            if self.stats['total'] > 0 and self.stats['success'] == self.stats['total']:
                urls_to_save = ""
            else:
                # If interrupted, cancelled, or never started, retain current URLs.
                urls_to_save = current_urls
                
            self.app_config.update({
                "download_folder": self.var_folder.get(),
                "allowed_extensions": self.var_exts.get(),
                "parallel_downloads": self.var_workers.get(),
                "bandwidth_value": self.var_bw_val.get(),
                "bandwidth_unit": self.var_bw_unit.get(),
                "download_description": self.var_download_desc.get(),
                "last_urls": urls_to_save,
                "theme": self.var_theme.get()
            })
            self.config_manager.save(self.app_config)
        except Exception:
            pass # Failsafe: Ensures UI state reading errors do not block app shutdown
            
        if self.engine and not self.engine.is_shutdown:
            if messagebox.askokcancel("Quit", "Are you sure you want to exit the application?"):
                self.engine.shutdown()
                self.destroy()
        else: 
            self.destroy()


if __name__ == "__main__":
    enable_dpi_awareness()
    app = DownloaderApp()
    app.mainloop()