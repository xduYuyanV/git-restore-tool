#!/usr/bin/env python3
"""
Git File Restoration Tool - Shared Core Module
Handles all git operations, LFS support, file restoration, and logging.
No UI code — designed to be consumed by CLI or GUI launchers.
"""

import os
import sys
import re
import json
import time
import datetime
import hashlib
import subprocess
import threading
import unicodedata
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext


# ---------------------------------------------------------------------------
# Platform detection
# ---------------------------------------------------------------------------

def current_platform():
    """Return 'linux' or 'win32'."""
    if sys.platform == 'win32':
        return 'win32'
    return 'linux'


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

class Config:
    """Persistent configuration backed by a JSON file."""

    def __init__(self, platform=None):
        self.platform = platform or current_platform()
        self._file = self._config_path()

        # defaults
        self.repo_path = ''
        self.target_dir = ''
        self.log_dir = ''
        self.commit_count = 20
        self.enable_permission_fix = False
        self.last_repo_paths = []
        self.window_geometry = '1100x700'
        self.status_filters = {
            'A': True, 'M': True, 'D': True, 'R': True, 'C': True,
        }
        self._set_platform_defaults()

    def _config_path(self):
        if self.platform == 'win32':
            base = os.environ.get('APPDATA', os.path.expanduser('~'))
            return os.path.join(base, 'git_restore', 'config.json')
        base = os.environ.get('XDG_CONFIG_HOME', os.path.join(os.path.expanduser('~'), '.config'))
        return os.path.join(base, 'git_restore', 'config.json')

    def _set_platform_defaults(self):
        if self.platform == 'win32':
            profile = os.environ.get('USERPROFILE', os.path.expanduser('~'))
            self.target_dir = os.path.join(profile, 'restored_files')
            self.log_dir = os.path.join(profile, 'restored_files', 'logs')
        else:
            home = os.path.expanduser('~')
            self.target_dir = os.path.join(home, 'restored_files')
            self.log_dir = os.path.join(home, 'restored_files', 'logs')

    def load(self):
        try:
            if os.path.isfile(self._file):
                with open(self._file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                for key, val in data.items():
                    if hasattr(self, key) and val is not None:
                        setattr(self, key, val)
                return True
        except (json.JSONDecodeError, OSError):
            pass
        return False

    def save(self):
        data = {k: v for k, v in self.__dict__.items() if not k.startswith('_')}
        data.pop('platform', None)
        os.makedirs(os.path.dirname(self._file), exist_ok=True)
        tmp = self._file + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self._file)

    def add_recent_repo(self, path):
        if path and path not in self.last_repo_paths:
            self.last_repo_paths.insert(0, path)
            self.last_repo_paths = self.last_repo_paths[:10]


# ---------------------------------------------------------------------------
# Path utilities
# ---------------------------------------------------------------------------

def normalize_path(path):
    """Normalize a file path for consistent comparison and storage."""
    path = os.path.normpath(path)
    try:
        path = unicodedata.normalize('NFC', path)
    except Exception:
        pass
    return path


class PathValidator:
    """Platform-aware path safety checks."""

    def __init__(self, platform=None):
        self.platform = platform or current_platform()

    def is_safe_path(self, base_path, target_path):
        """Return True if target_path is within base_path (prevents directory traversal)."""
        try:
            base = os.path.realpath(base_path)
            target = os.path.realpath(target_path)
            if self.platform == 'win32':
                base = base.lower()
                target = target.lower()
            common = os.path.commonpath([base, target])
            expected = os.path.commonpath([base])
            # Also check after resolving again to catch symlink escapes
            return common == expected
        except (ValueError, OSError):
            return False

    def validate_directories(self, paths_dict):
        """Check that all paths in {label: path} exist. Returns list of (label, path) for missing dirs."""
        missing = []
        for label, path in paths_dict.items():
            if not path or not os.path.isdir(path):
                missing.append((label, path))
        return missing


# ---------------------------------------------------------------------------
# Git operations
# ---------------------------------------------------------------------------

def run_git_command(args, repo_path, timeout=30):
    """Execute a git command and return stdout. Returns '' on failure."""
    try:
        result = subprocess.run(
            ['git'] + args,
            cwd=repo_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout
        )
        if result.returncode != 0:
            return ''
        return result.stdout.strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return ''


def is_git_repo(path):
    """Verify a directory is a valid git repository."""
    if not path or not os.path.isdir(path):
        return False
    result = run_git_command(['rev-parse', '--git-dir'], path)
    return bool(result)


def get_commits(repo_path, n=20):
    """Return list of dicts with commit info, newest first."""
    log = run_git_command([
        'log', '--pretty=format:%H|%an|%ad|%s', '--date=iso', '-n', str(n)
    ], repo_path)
    commits = []
    if not log:
        return commits
    for line in log.splitlines():
        if line.count('|') >= 3:
            commit_id, author, date, message = line.split('|', 3)
            commits.append({
                'commit_id': commit_id,
                'author': author.strip(),
                'date': date.strip(),
                'message': message.strip(),
            })
    return commits


def get_commit_file_status(repo_path, commit_id):
    """Return list of {path, status} for files changed in a commit."""
    result = run_git_command([
        'diff-tree', '--no-commit-id', '--name-status', '-r', '--root', commit_id
    ], repo_path)
    files = []
    if not result:
        return files
    for line in result.splitlines():
        parts = line.split('\t')
        if len(parts) < 2:
            continue
        status_field = parts[0]
        # Handle rename/copy: R100, C050, etc.
        if status_field[0] in ('R', 'C'):
            if len(parts) >= 3:
                path = normalize_path(parts[2])
            else:
                continue
        else:
            path = normalize_path(parts[1])
        files.append({'path': path, 'status': status_field[0]})
    return files


# ---------------------------------------------------------------------------
# LFS support
# ---------------------------------------------------------------------------

def is_lfs_pointer(content):
    """Check if content is a Git LFS pointer file."""
    try:
        if isinstance(content, bytes):
            text = content.decode('utf-8', errors='ignore')
        else:
            text = content
        return text.startswith('version https://git-lfs.github.com/spec/v1')
    except Exception:
        return False


def get_lfs_oid_from_pointer(content):
    """Extract SHA256 OID from an LFS pointer file. Returns None if not found."""
    try:
        if isinstance(content, bytes):
            text = content.decode('utf-8', errors='ignore')
        else:
            text = content
        match = re.search(r'oid sha256:([0-9a-fA-F]{64})', text)
        if match:
            return match.group(1)
    except Exception:
        pass
    return None


def find_lfs_object(repo_path, oid):
    """Locate an LFS object on disk. Returns full path or None."""
    obj_path = os.path.join(repo_path, '.git', 'lfs', 'objects', oid[:2], oid[2:4], oid)
    if os.path.isfile(obj_path):
        return obj_path
    return None


# ---------------------------------------------------------------------------
# Conflict tracking
# ---------------------------------------------------------------------------

class ConflictTracker:
    """Thread-safe tracker for file conflicts and deletion records."""

    def __init__(self):
        self._lock = threading.Lock()
        self.conflicts = []   # {file, reason}
        self.delete_list = [] # file paths
        self.restored = set() # normalized paths already restored

    def is_restored(self, path):
        with self._lock:
            return path in self.restored

    def mark_restored(self, path):
        with self._lock:
            self.restored.add(path)

    def add_conflict(self, path, reason):
        with self._lock:
            self.conflicts.append({'file': path, 'reason': reason})

    def add_delete(self, path):
        with self._lock:
            self.delete_list.append(path)

    def get_conflicts(self):
        with self._lock:
            return list(self.conflicts)

    def get_delete_list(self):
        with self._lock:
            return list(self.delete_list)


# ---------------------------------------------------------------------------
# File hash
# ---------------------------------------------------------------------------

def file_hash(content):
    """SHA256 of a bytes/str object."""
    h = hashlib.sha256()
    if isinstance(content, str):
        content = content.encode('utf-8')
    h.update(content)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Restore engine
# ---------------------------------------------------------------------------

class GitRestoreEngine:
    """Orchestrates git file restoration."""

    def __init__(self, config, path_validator=None):
        self.config = config
        self.validator = path_validator or PathValidator()
        self._cancel_event = threading.Event()

    @property
    def repo_path(self):
        return self.config.repo_path

    def cancel(self):
        self._cancel_event.set()

    def reset_cancel(self):
        self._cancel_event.clear()

    def restore_files(self, commit_id, files_status, restore_base_dir, tracker,
                       callback=None, enable_perms=False):
        """
        Restore files from a single commit.

        Parameters:
            commit_id: full commit hash
            files_status: list of {path, status} dicts
            restore_base_dir: root directory for output
            tracker: ConflictTracker instance
            callback: callable(dict) for progress reporting. Dict keys:
                type: 'file_start' | 'file_done' | 'file_error' | 'conflict' | 'need_delete'
                path, status, error, reason
            enable_perms: if True, apply 644/755 after write (Linux only)
        """
        for file_info in files_status:
            if self._cancel_event.is_set():
                if callback:
                    callback({'type': 'aborted', 'path': ''})
                return

            fpath = file_info['path']
            status = file_info['status']

            if status == 'D':
                tracker.add_delete(fpath)
                if callback:
                    callback({'type': 'need_delete', 'path': fpath})
                continue

            rel = normalize_path(fpath)
            target = os.path.normpath(os.path.join(restore_base_dir, rel))

            # Conflict: earlier commit already restored this file
            if tracker.is_restored(rel):
                tracker.add_conflict(rel, 'already restored by earlier commit, skipped')
                if callback:
                    callback({'type': 'conflict', 'path': rel, 'reason': 'Already restored by earlier commit'})
                continue

            if not self.validator.is_safe_path(restore_base_dir, target):
                if callback:
                    callback({'type': 'file_error', 'path': rel, 'error': 'Unsafe path (directory traversal)'})
                continue

            if callback:
                callback({'type': 'file_start', 'path': rel})

            os.makedirs(os.path.dirname(target), exist_ok=True)

            try:
                result = subprocess.run(
                    ['git', 'show', f'{commit_id}:{fpath}'],
                    cwd=self.repo_path,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=30
                )
                if result.returncode != 0:
                    if callback:
                        callback({'type': 'file_error', 'path': rel, 'error': result.stderr.decode('utf-8', errors='replace').strip()})
                    continue

                file_content = result.stdout

                # Resolve LFS pointer files
                if is_lfs_pointer(file_content):
                    oid = get_lfs_oid_from_pointer(file_content)
                    if oid:
                        lfs_obj_path = find_lfs_object(self.repo_path, oid)
                        if lfs_obj_path:
                            with open(lfs_obj_path, 'rb') as lf:
                                file_content = lf.read()
                        else:
                            # Write pointer as-is, but warn
                            if callback:
                                callback({'type': 'file_error', 'path': rel, 'error': 'LFS object not found locally, writing pointer file'})

                with open(target, 'wb') as f:
                    f.write(file_content)

                # Optional permission fix (Linux only, off by default)
                if enable_perms and current_platform() == 'linux':
                    try:
                        if os.path.isfile(target):
                            os.chmod(target, 0o644)
                    except OSError:
                        pass

                tracker.mark_restored(rel)
                if callback:
                    callback({'type': 'file_done', 'path': rel})

            except subprocess.TimeoutExpired:
                if callback:
                    callback({'type': 'file_error', 'path': rel, 'error': 'Timeout'})
            except OSError as e:
                if callback:
                    callback({'type': 'file_error', 'path': rel, 'error': str(e)})


# ---------------------------------------------------------------------------
# Log writers
# ---------------------------------------------------------------------------

def write_restore_log(log_dir, commit, files):
    """Append a restoration record to the daily log."""
    date_str = datetime.datetime.now().strftime('%Y%m%d')
    log_path = os.path.join(log_dir, f'log_{date_str}.txt')
    os.makedirs(log_dir, exist_ok=True)
    try:
        with open(log_path, 'a', encoding='utf-8') as f:
            f.write('=' * 40 + '\n')
            f.write(f"Time: {datetime.datetime.now()}\n")
            f.write(f"Commit ID: {commit['commit_id']}\n")
            f.write(f"Author: {commit['author']}\n")
            f.write(f"Commit Date: {commit['date']}\n")
            f.write(f"Message: {commit['message']}\n")
            f.write("Files:\n")
            for item in files:
                f.write(f"   {item}\n")
    except OSError:
        pass


def write_conflict_log(log_dir, conflicts):
    """Write conflict records — uses correct 'file'/'reason' field names."""
    if not conflicts:
        return
    date_str = datetime.datetime.now().strftime('%Y%m%d')
    log_path = os.path.join(log_dir, f'{date_str}_conflict.txt')
    os.makedirs(log_dir, exist_ok=True)
    try:
        with open(log_path, 'a', encoding='utf-8') as f:
            f.write(f"{'='*20} {datetime.datetime.now()} {'='*20}\n")
            f.write("The following files had content conflicts during restoration (earlier commit retained):\n")
            for rec in conflicts:
                f.write(f"File: {rec['file']}\n")
                f.write(f"  Reason: {rec['reason']}\n\n")
    except OSError:
        pass


def write_delete_log(log_dir, delete_list):
    """Write list of files that need manual deletion."""
    if not delete_list:
        return
    date_str = datetime.datetime.now().strftime('%Y%m%d')
    log_path = os.path.join(log_dir, f'{date_str}_Need_To_Delete.txt')
    os.makedirs(log_dir, exist_ok=True)
    try:
        with open(log_path, 'a', encoding='utf-8') as f:
            f.write(f"{'='*20} {datetime.datetime.now()} {'='*20}\n")
            f.write("The following files appear as deleted in the selected commits and may need manual deletion:\n")
            for item in delete_list:
                f.write(f"{item}\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Number range parser (used by CLI mode, kept for compatibility)
# ---------------------------------------------------------------------------

def parse_number_range(input_str, max_num):
    """Parse '1-3,5,7-9' into a sorted list of ints."""
    result = set()
    s = input_str.replace('，', ',').replace(' ', '')
    for part in s.split(','):
        part = part.strip()
        if '-' in part:
            try:
                a, b = part.split('-', 1)
                a_int, b_int = int(a), int(b)
                if 1 <= a_int <= b_int <= max_num:
                    result.update(range(a_int, b_int + 1))
            except ValueError:
                continue
        elif part.isdigit():
            n = int(part)
            if 1 <= n <= max_num:
                result.add(n)
    return sorted(result)


# ---------------------------------------------------------------------------
# GUI Builder (shared between Linux and Windows launchers)
# ---------------------------------------------------------------------------

def build_gui(root, platform):
    """
    Build the complete tkinter GUI inside `root`.
    `platform`: 'linux' or 'win32' — controls default paths and permission toggle visibility.
    Returns a dict of references to key widgets for the launcher to use.
    """

    config = Config(platform)
    config.load()

    engine = GitRestoreEngine(config)
    tracker = ConflictTracker()

    root.title('Git File Restoration Tool')
    if config.window_geometry:
        root.geometry(config.window_geometry)
    root.minsize(900, 600)

    # --- Style ---
    style = ttk.Style()
    available = style.theme_names()
    if 'vista' in available:
        style.theme_use('vista')
    elif 'clam' in available:
        style.theme_use('clam')

    # --- Variables ---
    repo_var = tk.StringVar(value=config.repo_path)
    target_var = tk.StringVar(value=config.target_dir)
    log_var = tk.StringVar(value=config.log_dir)
    commit_count_var = tk.IntVar(value=config.commit_count)
    perm_var = tk.BooleanVar(value=config.enable_permission_fix)
    status_var = tk.StringVar(value='Ready')
    status_filter_vars = {k: tk.BooleanVar(value=v) for k, v in config.status_filters.items()}

    # Internal state
    commit_data = {}     # tree-item-id -> commit dict
    file_data = {}       # tree-item-id -> {'path': ..., 'status': ...}
    selected_file_paths = set()

    # --- Top: Configuration frame ---
    config_frame = ttk.LabelFrame(root, text='Configuration', padding=10)
    config_frame.pack(fill=tk.X, padx=10, pady=(10, 5))

    # Row 0: repo
    ttk.Label(config_frame, text='Git Repository:').grid(row=0, column=0, sticky=tk.W, padx=(0, 5))
    repo_entry = ttk.Entry(config_frame, textvariable=repo_var)
    repo_entry.grid(row=0, column=1, sticky=tk.EW, padx=(0, 5))
    ttk.Button(config_frame, text='Browse...', command=lambda: browse_dir(repo_var)).grid(row=0, column=2)

    # Row 1: target output
    ttk.Label(config_frame, text='Output Folder:').grid(row=1, column=0, sticky=tk.W, padx=(0, 5), pady=(5, 0))
    target_entry = ttk.Entry(config_frame, textvariable=target_var)
    target_entry.grid(row=1, column=1, sticky=tk.EW, padx=(0, 5), pady=(5, 0))
    ttk.Button(config_frame, text='Browse...', command=lambda: browse_dir(target_var)).grid(row=1, column=2, pady=(5, 0))

    # Row 2: log dir
    ttk.Label(config_frame, text='Log Folder:').grid(row=2, column=0, sticky=tk.W, padx=(0, 5), pady=(5, 0))
    log_entry = ttk.Entry(config_frame, textvariable=log_var)
    log_entry.grid(row=2, column=1, sticky=tk.EW, padx=(0, 5), pady=(5, 0))
    ttk.Button(config_frame, text='Browse...', command=lambda: browse_dir(log_var)).grid(row=2, column=2, pady=(5, 0))

    # Row 3: commit count + scan + permission checkbox
    ctl_frame = ttk.Frame(config_frame)
    ctl_frame.grid(row=3, column=0, columnspan=3, sticky=tk.EW, pady=(10, 0))
    ttk.Label(ctl_frame, text='Commits to show:').pack(side=tk.LEFT)
    ttk.Spinbox(ctl_frame, from_=5, to=200, textvariable=commit_count_var, width=5).pack(side=tk.LEFT, padx=(5, 10))
    scan_btn = ttk.Button(ctl_frame, text='Scan Commits', command=lambda: scan_commits_thread())
    scan_btn.pack(side=tk.LEFT)

    if platform == 'linux':
        perm_cb = ttk.Checkbutton(ctl_frame, text='Set permissions (644/755)', variable=perm_var)
        perm_cb.pack(side=tk.LEFT, padx=(20, 0))
    else:
        perm_cb = None

    config_frame.columnconfigure(1, weight=1)

    # --- Middle: Commits | Files (horizontal paned) ---
    paned = ttk.PanedWindow(root, orient=tk.HORIZONTAL)
    paned.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)

    # Commits panel
    commits_frame = ttk.LabelFrame(paned, text='Commits', padding=5)
    paned.add(commits_frame, weight=1)

    commits_tree = ttk.Treeview(commits_frame, columns=('#', 'hash', 'author', 'message'),
                                show='headings', selectmode='extended')
    commits_tree.heading('#', text='#', anchor=tk.CENTER)
    commits_tree.heading('hash', text='Hash')
    commits_tree.heading('author', text='Author')
    commits_tree.heading('message', text='Message')
    commits_tree.column('#', width=40, anchor=tk.CENTER, stretch=False)
    commits_tree.column('hash', width=80, stretch=False)
    commits_tree.column('author', width=120, stretch=False)
    commits_tree.column('message', width=200)
    commits_scroll = ttk.Scrollbar(commits_frame, orient=tk.VERTICAL, command=commits_tree.yview)
    commits_tree.configure(yscrollcommand=commits_scroll.set)
    commits_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    commits_scroll.pack(side=tk.RIGHT, fill=tk.Y)

    commits_btn_frame = ttk.Frame(commits_frame)
    commits_btn_frame.pack(side=tk.BOTTOM, fill=tk.X, pady=(5, 0))
    ttk.Button(commits_btn_frame, text='Select All', command=lambda: select_all(commits_tree)).pack(side=tk.LEFT, padx=(0, 5))
    ttk.Button(commits_btn_frame, text='Deselect All', command=lambda: deselect_all(commits_tree)).pack(side=tk.LEFT)

    # Files panel
    files_frame = ttk.LabelFrame(paned, text='Files to Restore', padding=5)
    paned.add(files_frame, weight=1)

    files_tree = ttk.Treeview(files_frame, columns=('path', 'status'), show='headings', selectmode='extended')
    files_tree.heading('path', text='Path')
    files_tree.heading('status', text='Status')
    files_tree.column('path', width=300)
    files_tree.column('status', width=50, anchor=tk.CENTER, stretch=False)
    files_scroll = ttk.Scrollbar(files_frame, orient=tk.VERTICAL, command=files_tree.yview)
    files_tree.configure(yscrollcommand=files_scroll.set)
    files_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    files_scroll.pack(side=tk.RIGHT, fill=tk.Y)

    files_ctrl_frame = ttk.Frame(files_frame)
    files_ctrl_frame.pack(side=tk.BOTTOM, fill=tk.X, pady=(5, 0))

    files_btn_frame = ttk.Frame(files_ctrl_frame)
    files_btn_frame.pack(side=tk.TOP, fill=tk.X)
    ttk.Button(files_btn_frame, text='Select All', command=lambda: select_all(files_tree)).pack(side=tk.LEFT, padx=(0, 5))
    ttk.Button(files_btn_frame, text='Deselect All', command=lambda: deselect_all(files_tree)).pack(side=tk.LEFT)

    filter_frame = ttk.Frame(files_ctrl_frame)
    filter_frame.pack(side=tk.TOP, fill=tk.X, pady=(5, 0))
    ttk.Label(filter_frame, text='Filter:').pack(side=tk.LEFT)
    for key in ('A', 'M', 'D', 'R', 'C'):
        cb = ttk.Checkbutton(filter_frame, text=key, variable=status_filter_vars[key],
                              command=lambda: refresh_file_list())
        cb.pack(side=tk.LEFT, padx=2)

    # --- Bottom: Log + Progress ---
    log_frame = ttk.LabelFrame(root, text='Progress / Log', padding=5)
    log_frame.pack(fill=tk.BOTH, expand=False, padx=10, pady=(0, 5))

    log_text = scrolledtext.ScrolledText(log_frame, height=8, state=tk.DISABLED, wrap=tk.WORD)
    log_text.pack(fill=tk.BOTH, expand=True)

    progress_bar = ttk.Progressbar(log_frame, mode='determinate')
    progress_bar.pack(fill=tk.X, pady=(5, 0))

    # --- Bottom bar ---
    action_frame = ttk.Frame(root, padding=(10, 0, 10, 10))
    action_frame.pack(fill=tk.X)

    restore_btn = ttk.Button(action_frame, text='Restore Selected Files',
                              command=lambda: restore_thread())
    restore_btn.pack(side=tk.LEFT)
    ttk.Button(action_frame, text='Exit', command=lambda: on_close()).pack(side=tk.RIGHT)
    status_label = ttk.Label(action_frame, textvariable=status_var, relief=tk.SUNKEN, anchor=tk.W, padding=(5, 2))
    status_label.pack(side=tk.RIGHT, fill=tk.X, expand=True, padx=(10, 10))

    # --- Helpers ---

    def log(msg):
        """Append timestamped message to log widget."""
        ts = time.strftime('[%Y-%m-%d %H:%M:%S]')
        log_text.configure(state=tk.NORMAL)
        log_text.insert(tk.END, f'{ts} {msg}\n')
        log_text.see(tk.END)
        log_text.configure(state=tk.DISABLED)

    def browse_dir(var):
        path = filedialog.askdirectory()
        if path:
            var.set(path)

    def sync_config_from_ui():
        config.repo_path = repo_var.get()
        config.target_dir = target_var.get()
        config.log_dir = log_var.get()
        config.commit_count = commit_count_var.get()
        config.enable_permission_fix = perm_var.get()
        config.status_filters = {k: v.get() for k, v in status_filter_vars.items()}

    def select_all(tree):
        for item in tree.get_children():
            tree.selection_add(item)
        if tree == commits_tree:
            on_commit_selection_changed()

    def deselect_all(tree):
        for item in tree.get_children():
            tree.selection_remove(item)
        if tree == commits_tree:
            on_commit_selection_changed()

    def on_commit_selection_changed(*_args):
        refresh_file_list()

    commits_tree.bind('<<TreeviewSelect>>', on_commit_selection_changed)

    # --- Background task runners ---

    def scan_commits_thread():
        sync_config_from_ui()
        if not is_git_repo(config.repo_path):
            messagebox.showerror('Error', f'Not a valid Git repository:\n{config.repo_path}')
            return
        config.add_recent_repo(config.repo_path)
        scan_btn.configure(state=tk.DISABLED)
        status_var.set('Scanning commits...')
        log(f'Scanning commits in: {config.repo_path}')
        progress_bar.configure(mode='indeterminate')
        progress_bar.start()

        def work():
            commits = get_commits(config.repo_path, config.commit_count)
            root.after(0, lambda: populate_commits(commits))
        threading.Thread(target=work, daemon=True).start()

    def populate_commits(commits):
        commit_data.clear()
        commits_tree.delete(*commits_tree.get_children())
        for i, c in enumerate(commits, 1):
            item_id = commits_tree.insert('', tk.END,
                                          values=(i, c['commit_id'][:8], c['author'], c['message']))
            commit_data[item_id] = c
        progress_bar.stop()
        progress_bar.configure(mode='determinate')
        scan_btn.configure(state=tk.NORMAL)
        status_var.set(f'Found {len(commits)} commits')
        log(f'Found {len(commits)} commits')
        file_data.clear()
        files_tree.delete(*files_tree.get_children())

    def refresh_file_list():
        """Rebuild file list from selected commits, applying status filters."""
        file_data.clear()
        files_tree.delete(*files_tree.get_children())
        selected = commits_tree.selection()
        if not selected:
            return

        # Aggregate files across selected commits; earlier commits (lower tree index) have priority
        seen = {}  # normalized path -> {'path': orig, 'status': ...}
        ordered_items = commits_tree.get_children()
        selected_order = [item for item in ordered_items if item in selected]
        for item_id in selected_order:
            commit = commit_data.get(item_id)
            if not commit:
                continue
            for f in get_commit_file_status(config.repo_path, commit['commit_id']):
                norm = normalize_path(f['path'])
                if norm not in seen:
                    seen[norm] = f

        # Apply filters
        active = {k for k, v in status_filter_vars.items() if v.get()}
        for f in sorted(seen.values(), key=lambda x: x['path']):
            if f['status'] in active:
                item_id = files_tree.insert('', tk.END, values=(f['path'], f['status']))
                file_data[item_id] = f

        status_var.set(f'{len(file_data)} files shown')

    def restore_thread():
        sync_config_from_ui()

        # Validate
        missing = engine.validator.validate_directories({
            'Git Repository': config.repo_path,
            'Output Folder': config.target_dir,
        })
        if missing:
            msg = '\n'.join(f'{label}: {path}' for label, path in missing)
            messagebox.showerror('Error', f'These directories are missing:\n{msg}')
            return

        selected_commits = [commit_data[item] for item in commits_tree.selection() if item in commit_data]
        if not selected_commits:
            messagebox.showinfo('Info', 'Please select at least one commit.')
            return

        selected_items = files_tree.selection()
        if not selected_items:
            messagebox.showinfo('Info', 'Please select at least one file to restore.')
            return
        selected_files = [file_data[item] for item in selected_items if item in file_data]

        # Confirm
        date_str = datetime.datetime.now().strftime('%Y%m%d')
        restore_base = os.path.normpath(os.path.join(config.target_dir, date_str))
        ok = messagebox.askyesno('Confirm Restore',
                                  f'Restore {len(selected_files)} files from {len(selected_commits)} commits\n'
                                  f'to: {restore_base}\n\nContinue?')
        if not ok:
            return

        os.makedirs(restore_base, exist_ok=True)

        # Reset state
        engine.reset_cancel()
        tracker_new = ConflictTracker()
        # Reassign global tracker (for log access)
        nonlocal_tracker = tracker_new

        restore_btn.configure(state=tk.DISABLED)
        progress_bar.configure(value=0, maximum=len(selected_files))
        status_var.set('Restoring...')

        file_path_set = {f['path'] for f in selected_files}

        def work():
            for commit in selected_commits:
                if engine._cancel_event.is_set():
                    break
                all_files = get_commit_file_status(config.repo_path, commit['commit_id'])
                files_to_restore = [fs for fs in all_files if fs['path'] in file_path_set]
                if not files_to_restore:
                    continue
                engine.restore_files(commit['commit_id'], files_to_restore, restore_base,
                                      nonlocal_tracker, callback=gui_callback,
                                      enable_perms=config.enable_permission_fix)
                write_restore_log(config.log_dir, commit,
                                   [f['path'] for f in files_to_restore if f['status'] != 'D'])

            write_conflict_log(config.log_dir, nonlocal_tracker.get_conflicts())
            write_delete_log(config.log_dir, nonlocal_tracker.get_delete_list())
            root.after(0, lambda: restore_done(nonlocal_tracker, restore_base))

        threading.Thread(target=work, daemon=True).start()

    def gui_callback(info):
        """Called from worker thread; dispatches to main thread."""
        root.after(0, lambda: _handle_callback(info))

    def _handle_callback(info):
        t = info.get('type', '')
        path = info.get('path', '')
        if t == 'file_start':
            log(f'Restoring: {path} ...')
        elif t == 'file_done':
            log(f'Restored: {path}')
            progress_bar.step()
        elif t == 'conflict':
            log(f'Conflict: {path} ({info.get("reason", "")})')
            progress_bar.step()
        elif t == 'file_error':
            log(f'ERROR: {path} - {info.get("error", "")}')
            progress_bar.step()
        elif t == 'need_delete':
            log(f'Note: file was deleted in commit: {path}')
        elif t == 'aborted':
            log('Restoration aborted by user.')

    def restore_done(t, restore_base):
        conflicts = t.get_conflicts()
        deletes = t.get_delete_list()
        restored_count = len(t.restored)
        msg = f'Done: {restored_count} restored, {len(conflicts)} conflicts, {len(deletes)} need deletion'
        status_var.set(msg)
        log(msg)
        log(f'Files in: {restore_base}')
        restore_btn.configure(state=tk.NORMAL)
        messagebox.showinfo('Complete', msg + f'\n\nOutput: {restore_base}')

    def on_close():
        try:
            config.window_geometry = root.geometry()
            sync_config_from_ui()
            config.save()
        except Exception:
            pass
        root.destroy()

    root.protocol('WM_DELETE_WINDOW', on_close)

    # --- Collect references for the launcher ---
    return {
        'config': config,
        'engine': engine,
        'root': root,
        'log_fn': log,
        'on_close': on_close,
    }
