#!/usr/bin/env python3
"""Offline long-lived manager stand-in. Waits for TERM and exits cleanly."""
import signal
import sys
import time

stopping = False

def stop(_signum, _frame):
    global stopping
    stopping = True

signal.signal(signal.SIGTERM, stop)
print("stub manager started", flush=True)
while not stopping:
    time.sleep(0.05)
print("stub manager stopped", flush=True)
sys.exit(0)
