#!/usr/bin/env python3
"""
Git File Restoration Tool - Linux Launcher
Run: python3 git_restore_linux.py
"""

import sys
import os

# Ensure we can import the core module from the same directory
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from git_restore_core import build_gui


def main():
    import tkinter as tk
    root = tk.Tk()
    refs = build_gui(root, platform='linux')
    root.mainloop()


if __name__ == '__main__':
    main()
