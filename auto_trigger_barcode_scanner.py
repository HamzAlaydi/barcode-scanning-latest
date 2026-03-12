#!/usr/bin/env python3
"""
Hamza2 Scanner — Self Trigger Passive Listener
Camera: Hikvision MV-IDC010X-08MW in Self Trigger mode (1000ms period)
Data arrives automatically on TCP port 9100. No trigger port needed.

Architecture:
  - One reader thread with persistent TCP connection to port 9100
  - Automatic reconnect on disconnect
  - Queue-based GUI updates (zero lag, zero freezing)
  - Deduplication cooldown (same barcode within 1s = ignored)
"""

import socket
import subprocess
import time
import threading
import queue
import tkinter as tk
from tkinter import scrolledtext, messagebox
from datetime import datetime
from enum import Enum

# Try gpiod, gracefully skip on Windows/dev machines
try:
    import gpiod
    HAS_GPIO = True
except ImportError:
    HAS_GPIO = False

# ============================================================
# CONFIGURATION
# ============================================================
CAMERA_IP = "192.168.0.180"
DATA_PORT = 9100
OUTPUT_FILE = "scan_results.txt"
BUZZER_PIN = 6  # Primary buzzer pin (kept for reference)
# All usable GPIO pins on the 40-pin header (GPIO 2–27)
OUTPUT_PINS = [2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13,
               14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27]
DEDUP_COOLDOWN_SEC = 1.0  # Ignore same barcode within this window
RECONNECT_DELAY_SEC = 2.0  # Wait before reconnecting after disconnect
GUI_POLL_MS = 100  # How often GUI checks the queue

# ── Dark-theme colour palette (matches gui.py) ─────────────────────────
BG_DARK      = "#1a1a2e"   # window / root background
BG_PANEL     = "#16213e"   # panel / frame background
BG_LOG       = "#0d1117"   # log pane background
FG_TEXT      = "#e0e0e0"   # primary text
FG_MUTED     = "#8892b0"   # secondary / muted text
FG_LOG       = "#c9d1d9"   # log text
ACCENT_BLUE  = "#4cc9f0"   # register button
ACCENT_GREEN = "#06d6a0"   # start / connected
ACCENT_ORANGE= "#f77f00"   # stop / scanning
ACCENT_RED   = "#ef476f"   # error / disconnected
BTN_DISABLED = "#333333"   # disabled button face
SEP_COLOR    = "#0f3460"   # separator / border accent


# ============================================================
# STATE
# ============================================================
class State(Enum):
    IDLE = "IDLE"
    REGISTERED = "REGISTERED"
    SCANNING = "SCANNING"


class ScannerApp:
    """Main application — all state in one class, no globals."""

    def __init__(self):
        self.state = State.IDLE
        self.reference_barcode = None
        self.running = False

        # Reader thread
        self.reader_thread = None
        self.barcode_queue = queue.Queue()

        # Deduplication
        self.last_barcode = None
        self.last_barcode_time = 0.0

        # Buzzer
        self.buzzer_request = None
        self.buzzer_chip = None

        # GUI widgets (set in create_gui)
        self.root = None
        self.status_label = None
        self.reference_label = None
        self.scan_log_text = None
        self.register_btn = None
        self.start_stop_btn = None
        self.connection_indicator = None

        # Debug tab
        self.debug_log_text = None
        self.debug_indicators = {}

    # ============================================================
    # BUZZER
    # ============================================================
    def init_buzzer(self):
        if not HAS_GPIO:
            self.scan_log("⚠ GPIO not available (gpiod not installed)")
            return
        try:
            try:
                self.buzzer_chip = gpiod.Chip('/dev/gpiochip4')
                chip_name = 'gpiochip4'
            except Exception:
                self.buzzer_chip = gpiod.Chip('/dev/gpiochip0')
                chip_name = 'gpiochip0'
            config = {
                pin: gpiod.LineSettings(
                    direction=gpiod.line.Direction.OUTPUT,
                    output_value=gpiod.line.Value.INACTIVE
                )
                for pin in OUTPUT_PINS
            }
            self.buzzer_request = self.buzzer_chip.request_lines(
                consumer="scanner_buzzer",
                config=config
            )
            self.scan_log(f"✓ Output on GPIOs {OUTPUT_PINS[0]}-{OUTPUT_PINS[-1]} ({chip_name})")
        except Exception as e:
            self.scan_log(f"⚠ GPIO output not available: {e}")
            self.buzzer_request = None
            self.buzzer_chip = None

    def _set_all_outputs(self, value):
        """Set all output pins to the given value."""
        for pin in OUTPUT_PINS:
            self.buzzer_request.set_value(pin, value)

    def play_mismatch_alarm(self):
        if self.buzzer_request is None:
            return
        try:
            self._set_all_outputs(gpiod.line.Value.ACTIVE)
            time.sleep(0.08)
            self._set_all_outputs(gpiod.line.Value.INACTIVE)
            time.sleep(0.05)
            self._set_all_outputs(gpiod.line.Value.ACTIVE)
            time.sleep(0.08)
            self._set_all_outputs(gpiod.line.Value.INACTIVE)
        except Exception:
            pass

    # ============================================================
    # BARCODE PARSING
    # ============================================================
    @staticmethod
    def extract_barcode(raw_data):
        """Extract the last non-empty line as the barcode. Ignores 'NoRead'."""
        if not raw_data:
            return None
        normalized = raw_data.replace('\r\n', '\n').replace('\r', '\n')
        for part in reversed(normalized.split('\n')):
            cleaned = part.strip()
            if cleaned and cleaned.lower() != 'noread':
                return cleaned
        return None

    # ============================================================
    # TCP READER THREAD — passive listener
    # ============================================================
    def reader_loop(self):
        """
        Runs in a background thread. Maintains a persistent TCP connection
        to the camera's data port. Reads barcodes as they arrive (Self Trigger).
        Reconnects automatically on disconnect.
        """
        while self.running:
            sock = None
            try:
                # Connect
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(5.0)
                sock.connect((CAMERA_IP, DATA_PORT))
                self.barcode_queue.put(("__CONNECTED__", None))

                # Read loop — blocking recv, no polling
                # Camera sends barcode without newline terminators,
                # so each recv() is treated as a complete message.
                while self.running:
                    sock.settimeout(5.0)
                    try:
                        data = sock.recv(4096)
                    except socket.timeout:
                        # No data in 5s — normal, camera sends every 1s
                        # but only when it sees a barcode. Just keep waiting.
                        continue

                    if not data:
                        # Connection closed by camera
                        break

                    raw = data.decode('utf-8', errors='ignore')
                    barcode = self.extract_barcode(raw)
                    if barcode:
                        self.barcode_queue.put(("BARCODE", barcode))

            except (socket.timeout, ConnectionRefusedError, ConnectionResetError, OSError):
                pass
            except Exception:
                pass
            finally:
                if sock:
                    try:
                        sock.close()
                    except Exception:
                        pass

            self.barcode_queue.put(("__DISCONNECTED__", None))

            # Wait before reconnecting
            if self.running:
                time.sleep(RECONNECT_DELAY_SEC)

    # ============================================================
    # GUI QUEUE PROCESSOR — runs via root.after()
    # ============================================================
    def process_queue(self):
        """Called every GUI_POLL_MS by tkinter. Drains the queue."""
        try:
            while True:
                msg_type, payload = self.barcode_queue.get_nowait()

                if msg_type == "__CONNECTED__":
                    self.update_connection_status(True)
                    self.scan_log("✓ Connected to camera")

                elif msg_type == "__DISCONNECTED__":
                    self.update_connection_status(False)
                    self.scan_log("⚠ Disconnected from camera — reconnecting...")

                elif msg_type == "BARCODE":
                    self.handle_barcode(payload)

        except queue.Empty:
            pass

        if self.running:
            self.root.after(GUI_POLL_MS, self.process_queue)

    def handle_barcode(self, barcode):
        """Process a barcode received from the camera."""
        # Safety net: ignore NoRead values entirely
        if not barcode or barcode.lower() == 'noread':
            return

        now = time.time()

        # Deduplication — ignore same barcode within cooldown window
        if barcode == self.last_barcode and (now - self.last_barcode_time) < DEDUP_COOLDOWN_SEC:
            return  # Silently skip duplicate

        self.last_barcode = barcode
        self.last_barcode_time = now

        if self.state == State.SCANNING:
            # Compare with reference
            self.compare_and_log(barcode)

    # ============================================================
    # COMPARISON & LOGGING
    # ============================================================
    def compare_and_log(self, scanned_code):
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if scanned_code == self.reference_barcode:
            self.scan_log(f"[{timestamp}] ✓ MATCH — {scanned_code}")
            self.log_to_file(f"[{timestamp}] OK: {scanned_code}")
        else:
            self.scan_log(f"[{timestamp}] ✗ MISMATCH — {scanned_code} (expected: {self.reference_barcode})")
            self.log_to_file(f"[{timestamp}] ERROR: {scanned_code}")
            threading.Thread(target=self.play_mismatch_alarm, daemon=True).start()

    def log_to_file(self, message):
        try:
            with open(OUTPUT_FILE, 'a') as f:
                f.write(f"{message}\n")
        except Exception:
            pass

    # ============================================================
    # SCANNER ACTIONS
    # ============================================================
    def register_from_next_scan(self):
        """Register the next barcode that arrives as the reference."""
        if self.state == State.SCANNING:
            messagebox.showwarning("Error", "Stop matching first!")
            return
        if self.reference_barcode:
            if not messagebox.askyesno("Overwrite?",
                                       f"Overwrite current reference?\n{self.reference_barcode}"):
                return

        # Temporarily override handle_barcode to capture next one
        self.scan_log("📸 Waiting for next barcode from camera...")
        self.update_status("Waiting for barcode...")
        self._registering = True
        self._orig_handle = self.handle_barcode
        self.handle_barcode = self._register_capture

    def _register_capture(self, barcode):
        """One-shot capture for registration."""
        self._registering = False
        self.handle_barcode = self._orig_handle

        self.reference_barcode = barcode
        self.state = State.REGISTERED
        self.last_barcode = barcode
        self.last_barcode_time = time.time()

        self.scan_log(f"✓ Reference registered: {self.reference_barcode}")
        self.log_to_file(f"REFERENCE REGISTERED: {self.reference_barcode}")
        self.update_status(f"Registered: {self.reference_barcode}")
        self.update_reference_display(self.reference_barcode)
        self.update_button_states()
        messagebox.showinfo("Success", f"Reference registered:\n{self.reference_barcode}")

    def start_scanning(self):
        if not self.reference_barcode:
            messagebox.showwarning("Error", "Register a reference first!")
            return
        self.state = State.SCANNING
        # Reset dedup so the first scan after start always shows
        self.last_barcode = None
        self.last_barcode_time = 0.0
        self.scan_log("=" * 50)
        self.scan_log("▶ MATCHING STARTED")
        self.scan_log(f"  Reference: {self.reference_barcode}")
        self.scan_log(f"  Camera self-triggers every ~1s")
        self.scan_log(f"  Dedup cooldown: {DEDUP_COOLDOWN_SEC}s")
        self.scan_log("=" * 50)
        self.log_to_file(f"MATCHING STARTED — Reference: {self.reference_barcode}")
        self.update_status(f"SCANNING — Ref: {self.reference_barcode}")
        self.update_button_states()

    def stop_scanning(self):
        self.state = State.REGISTERED
        self.scan_log("=" * 50)
        self.scan_log("■ MATCHING STOPPED")
        self.scan_log("=" * 50)
        self.log_to_file("MATCHING STOPPED")
        self.update_status(f"Stopped — Ref: {self.reference_barcode}")
        self.update_button_states()

    def on_start_stop_button(self):
        if self.state == State.IDLE:
            messagebox.showwarning("Error", "Register a reference first!")
        elif self.state == State.REGISTERED:
            self.start_scanning()
        elif self.state == State.SCANNING:
            self.stop_scanning()

    # ============================================================
    # GUI HELPERS
    # ============================================================
    def scan_log(self, message):
        if self.scan_log_text:
            self.scan_log_text.insert(tk.END, f"{message}\n")
            self.scan_log_text.see(tk.END)

    def update_status(self, message):
        if self.status_label:
            self.status_label.config(text=f"Status: {message}")

    def update_reference_display(self, barcode):
        if self.reference_label:
            if barcode:
                self.reference_label.config(text=f"Reference: {barcode}",
                                            fg=ACCENT_GREEN)
            else:
                self.reference_label.config(text="Reference: Not set",
                                            fg=ACCENT_RED)

    def update_connection_status(self, connected):
        if self.connection_indicator:
            if connected:
                self.connection_indicator.config(
                    text="  ●  Camera: Connected  ",
                    fg="#ffffff", bg=ACCENT_GREEN)
            else:
                self.connection_indicator.config(
                    text="  ●  Camera: Disconnected — waiting...  ",
                    fg="#ffffff", bg=ACCENT_RED)

    def update_button_states(self):
        if self.state == State.IDLE:
            self.register_btn.config(state='normal',
                                     bg=ACCENT_BLUE, activebackground="#3ab4d9")
            self.start_stop_btn.config(state='normal', text="Start Matching",
                                       bg=BTN_DISABLED, activebackground="#444444")
        elif self.state == State.REGISTERED:
            self.register_btn.config(state='normal',
                                     bg=ACCENT_BLUE, activebackground="#3ab4d9")
            self.start_stop_btn.config(state='normal', text="▶  Start Matching",
                                       bg=ACCENT_GREEN, activebackground="#05b888")
        elif self.state == State.SCANNING:
            self.register_btn.config(state='disabled',
                                     bg=BTN_DISABLED, activebackground=BTN_DISABLED)
            self.start_stop_btn.config(state='normal', text="■  Stop Matching",
                                       bg=ACCENT_ORANGE, activebackground="#d96e00")

    # ============================================================
    # DEBUG TAB
    # ============================================================
    def debug_log(self, msg):
        if self.debug_log_text:
            ts = datetime.now().strftime("%H:%M:%S")
            self.debug_log_text.insert(tk.END, f"[{ts}] {msg}\n")
            self.debug_log_text.see(tk.END)
            self.root.update_idletasks()

    def set_debug_indicator(self, test_id, status):
        colors = {
            "pass": ACCENT_GREEN, "fail": ACCENT_RED, "warn": ACCENT_ORANGE,
            "running": ACCENT_BLUE, "waiting": FG_MUTED
        }
        if test_id in self.debug_indicators:
            self.debug_indicators[test_id].config(fg=colors.get(status, FG_MUTED))
            self.root.update_idletasks()

    def debug_test_ping(self):
        self.set_debug_indicator("t1", "running")
        self.debug_log("\n─── TEST 1: Ping Camera ───")
        self.debug_log(f"Pinging {CAMERA_IP}...")
        try:
            # Try Linux ping first, fall back to Windows
            try:
                result = subprocess.run(
                    ["ping", "-c", "3", "-W", "2", CAMERA_IP],
                    capture_output=True, text=True, timeout=10)
            except (FileNotFoundError, subprocess.SubprocessError):
                result = subprocess.run(
                    ["ping", "-n", "3", "-w", "2000", CAMERA_IP],
                    capture_output=True, text=True, timeout=10)
            if result.returncode == 0:
                for line in result.stdout.strip().split('\n'):
                    if any(x in line for x in ['time=', 'Time=', 'rtt', 'packets', 'Packets']):
                        self.debug_log(f"  {line.strip()}")
                self.debug_log("✓ PASS — Camera reachable!")
                self.set_debug_indicator("t1", "pass")
                return True
            else:
                self.debug_log("✗ FAIL — Camera NOT reachable!")
                self.debug_log(f"  Check: power, cable, IP ({CAMERA_IP}), subnet")
                self.set_debug_indicator("t1", "fail")
                return False
        except Exception as e:
            self.debug_log(f"✗ FAIL — {e}")
            self.set_debug_indicator("t1", "fail")
            return False

    def debug_test_data_port(self):
        self.set_debug_indicator("t2", "running")
        self.debug_log(f"\n─── TEST 2: Connect Data Port ({DATA_PORT}) ───")
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(5.0)
            sock.connect((CAMERA_IP, DATA_PORT))
            self.debug_log(f"✓ PASS — Port {DATA_PORT} open!")
            self.debug_log(f"  {sock.getsockname()} → {sock.getpeername()}")
            sock.close()
            self.set_debug_indicator("t2", "pass")
            return True
        except socket.timeout:
            self.debug_log(f"✗ FAIL — Timeout on port {DATA_PORT}")
            self.set_debug_indicator("t2", "fail")
            return False
        except ConnectionRefusedError:
            self.debug_log(f"✗ FAIL — Port {DATA_PORT} REFUSED")
            self.set_debug_indicator("t2", "fail")
            return False
        except Exception as e:
            self.debug_log(f"✗ FAIL — {e}")
            self.set_debug_indicator("t2", "fail")
            return False

    def debug_test_passive_listen(self):
        self.set_debug_indicator("t3", "running")
        self.debug_log(f"\n─── TEST 3: Passive Listen ({DATA_PORT}, 5 sec) ───")
        self.debug_log("Camera is in Self Trigger mode — barcodes should arrive automatically.")
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(5.0)
            sock.connect((CAMERA_IP, DATA_PORT))
        except Exception as e:
            self.debug_log(f"✗ FAIL — Cannot connect: {e}")
            self.set_debug_indicator("t3", "fail")
            return False

        received = []
        start = time.time()
        while time.time() - start < 5.0:
            try:
                sock.settimeout(1.0)
                data = sock.recv(4096)
                if data:
                    raw = data.decode('utf-8', errors='ignore')
                    elapsed = time.time() - start
                    barcode = self.extract_barcode(raw)
                    self.debug_log(f"  📥 [{elapsed:.1f}s] Barcode: {barcode}  (raw: {repr(raw.strip())})")
                    received.append(barcode)
            except socket.timeout:
                elapsed = time.time() - start
                self.debug_log(f"  ... [{elapsed:.1f}s] waiting")
            except Exception:
                break
            self.root.update()

        sock.close()

        if received:
            unique = list(set(received))
            self.debug_log(f"\n✓ PASS — Received {len(received)} barcode(s) in 5s")
            self.debug_log(f"  Unique: {unique}")
            if len(unique) == 1:
                self.debug_log("  ✓ Consistent — same barcode every read")
            self.set_debug_indicator("t3", "pass")
            return True
        else:
            self.debug_log("\n⚠ No barcodes received in 5s")
            self.debug_log("  Check: Is a barcode visible to the camera?")
            self.set_debug_indicator("t3", "warn")
            return False

    def debug_test_continuous(self):
        self.set_debug_indicator("t4", "running")
        self.debug_log(f"\n─── TEST 4: Continuous Listen (10 sec) ───")
        self.debug_log("Listening for 10 seconds, counting barcodes...\n")
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(5.0)
            sock.connect((CAMERA_IP, DATA_PORT))
        except Exception as e:
            self.debug_log(f"✗ FAIL — Cannot connect: {e}")
            self.set_debug_indicator("t4", "fail")
            return False

        received = []
        start = time.time()
        while time.time() - start < 10.0:
            try:
                sock.settimeout(2.0)
                data = sock.recv(4096)
                if data:
                    raw = data.decode('utf-8', errors='ignore')
                    barcode = self.extract_barcode(raw)
                    elapsed = time.time() - start
                    self.debug_log(f"  [{elapsed:.1f}s] ✓ {barcode}")
                    received.append(barcode)
            except socket.timeout:
                continue
            except Exception:
                break
            self.root.update()

        sock.close()

        self.debug_log(f"\n  {'─' * 40}")
        self.debug_log(f"  Total barcodes: {len(received)} in 10s")
        if received:
            unique = list(set(received))
            self.debug_log(f"  Unique barcodes: {unique}")
            if len(unique) == 1:
                self.debug_log("  ✓ Consistent — same barcode every time")
            else:
                self.debug_log("  ⚠ Multiple different barcodes seen")

        if len(received) >= 7:
            self.debug_log("  ✓ PASS — Camera streaming reliably!")
            self.set_debug_indicator("t4", "pass")
            return True
        elif len(received) >= 4:
            self.debug_log("  ⚠ PARTIAL — Some reads missing")
            self.set_debug_indicator("t4", "warn")
            return False
        else:
            self.debug_log("  ✗ FAIL — Not enough barcodes received")
            self.set_debug_indicator("t4", "fail")
            return False

    def debug_test_buzzer(self):
        self.set_debug_indicator("t5", "running")
        self.debug_log("\n─── TEST 5: Buzzer Test ───")
        self.debug_log(f"GPIO available: {HAS_GPIO}")
        self.debug_log(f"Output pins: GPIO {OUTPUT_PINS[0]}-{OUTPUT_PINS[-1]} ({len(OUTPUT_PINS)} pins)")

        if not HAS_GPIO:
            self.debug_log("⚠ SKIP — gpiod not installed (Windows/dev machine)")
            self.set_debug_indicator("t5", "warn")
            return False

        if self.buzzer_request is None:
            self.debug_log("✗ FAIL — Buzzer not initialized")
            self.debug_log("  Check: GPIO chip, pin number, permissions")
            self.set_debug_indicator("t5", "fail")
            return False

        try:
            self.debug_log("  🔔 Playing double-beep pattern on all GPIOs...")
            self._set_all_outputs(gpiod.line.Value.ACTIVE)
            time.sleep(0.15)
            self._set_all_outputs(gpiod.line.Value.INACTIVE)
            time.sleep(0.1)
            self._set_all_outputs(gpiod.line.Value.ACTIVE)
            time.sleep(0.15)
            self._set_all_outputs(gpiod.line.Value.INACTIVE)
            self.debug_log("✓ PASS — All GPIOs fired! Did you hear the buzzer?")
            self.set_debug_indicator("t5", "pass")
            return True
        except Exception as e:
            self.debug_log(f"✗ FAIL — {e}")
            self.set_debug_indicator("t5", "fail")
            return False

    def debug_run_all(self):
        def run():
            for tid in self.debug_indicators:
                self.set_debug_indicator(tid, "waiting")
            self.debug_log_text.delete("1.0", tk.END)
            self.debug_log("=" * 50)
            self.debug_log("  RUNNING ALL TESTS")
            self.debug_log("=" * 50)

            r = {}
            r['t1'] = self.debug_test_ping()
            if not r['t1']:
                self.debug_log("\n⛔ STOPPED — Camera not reachable")
                self.debug_summary(r)
                return
            time.sleep(0.3)

            r['t2'] = self.debug_test_data_port()
            if not r['t2']:
                self.debug_log("\n⛔ STOPPED — Data port failed")
                self.debug_summary(r)
                return
            time.sleep(0.3)

            r['t3'] = self.debug_test_passive_listen()
            time.sleep(0.3)

            r['t4'] = self.debug_test_continuous()
            time.sleep(0.3)

            r['t5'] = self.debug_test_buzzer()
            self.debug_summary(r)

        threading.Thread(target=run, daemon=True).start()

    def debug_summary(self, results):
        labels = {
            't1': 'Ping Camera',
            't2': f'Data Port ({DATA_PORT})',
            't3': 'Passive Listen (5s)',
            't4': 'Continuous Listen (10s)',
            't5': 'Buzzer Test',
        }
        self.debug_log("\n" + "=" * 50)
        self.debug_log("  SUMMARY")
        self.debug_log("=" * 50)
        for k, label in labels.items():
            s = results.get(k)
            if s is True:
                self.debug_log(f"  ✓ {label}: PASS")
            elif s is False:
                self.debug_log(f"  ✗ {label}: FAIL")
            else:
                self.debug_log(f"  - {label}: NOT TESTED")
        self.debug_log("=" * 50)

    def debug_copy_log(self):
        if self.debug_log_text:
            content = self.debug_log_text.get("1.0", tk.END)
            self.root.clipboard_clear()
            self.root.clipboard_append(content)
            self.debug_log("✓ Copied to clipboard!")

    # ============================================================
    # GUI CREATION — dark theme matching gui.py
    # ============================================================
    def create_gui(self):
        self.root = tk.Tk()
        self.root.title("Barcode Scanner — Self Trigger Mode")
        self.root.geometry("800x480")
        self.root.resizable(True, True)
        self.root.configure(bg=BG_DARK)

        # ── Main container ──────────────────────────────────────────────────
        main_frame = tk.Frame(self.root, bg=BG_DARK, padx=8, pady=6)
        main_frame.grid(row=0, column=0, sticky="nsew")
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)

        # ── Notebook (tabs) ─────────────────────────────────────────────────
        # We use a simple tk.Frame-based tab system for full dark-theme control
        tab_bar = tk.Frame(main_frame, bg=BG_DARK)
        tab_bar.grid(row=0, column=0, sticky="ew")

        self.tab_container = tk.Frame(main_frame, bg=BG_DARK)
        self.tab_container.grid(row=1, column=0, sticky="nsew")
        main_frame.rowconfigure(1, weight=1)
        main_frame.columnconfigure(0, weight=1)

        # Create tab frames
        self.scanner_tab = tk.Frame(self.tab_container, bg=BG_DARK)
        self.debug_tab = tk.Frame(self.tab_container, bg=BG_DARK)

        # Tab buttons
        self.scanner_tab_btn = tk.Button(
            tab_bar, text="  📷 Scanner  ",
            font=("Helvetica", 11, "bold"),
            bg=BG_PANEL, fg=ACCENT_BLUE,
            activebackground=BG_PANEL, activeforeground=ACCENT_BLUE,
            relief=tk.FLAT, bd=0, padx=16, pady=6,
            command=lambda: self._switch_tab("scanner"))
        self.scanner_tab_btn.pack(side="left", padx=(0, 2))

        self.debug_tab_btn = tk.Button(
            tab_bar, text="  🔧 Debug  ",
            font=("Helvetica", 11),
            bg=BG_DARK, fg=FG_MUTED,
            activebackground=BG_DARK, activeforeground=FG_TEXT,
            relief=tk.FLAT, bd=0, padx=16, pady=6,
            command=lambda: self._switch_tab("debug"))
        self.debug_tab_btn.pack(side="left", padx=(0, 2))

        # Show scanner tab by default
        self._switch_tab("scanner")

        # ── Build both tabs ─────────────────────────────────────────────────
        self._build_scanner_tab(self.scanner_tab)
        self._build_debug_tab(self.debug_tab)

        # ── Window close ────────────────────────────────────────────────────
        def on_closing():
            if messagebox.askokcancel("Quit", "Do you want to quit?"):
                self.cleanup()
                self.root.destroy()
        self.root.protocol("WM_DELETE_WINDOW", on_closing)

    def _switch_tab(self, tab_name):
        """Switch between scanner and debug tabs."""
        # Hide all tabs
        self.scanner_tab.pack_forget()
        self.debug_tab.pack_forget()

        # Reset tab button styles
        self.scanner_tab_btn.config(bg=BG_DARK, fg=FG_MUTED,
                                     font=("Helvetica", 11))
        self.debug_tab_btn.config(bg=BG_DARK, fg=FG_MUTED,
                                   font=("Helvetica", 11))

        # Show selected tab
        if tab_name == "scanner":
            self.scanner_tab.pack(fill="both", expand=True)
            self.scanner_tab_btn.config(bg=BG_PANEL, fg=ACCENT_BLUE,
                                         font=("Helvetica", 11, "bold"))
        elif tab_name == "debug":
            self.debug_tab.pack(fill="both", expand=True)
            self.debug_tab_btn.config(bg=BG_PANEL, fg=ACCENT_BLUE,
                                       font=("Helvetica", 11, "bold"))

    def _build_scanner_tab(self, parent):
        """Build the Scanner tab with dark theme."""
        # ── Title bar ───────────────────────────────────────────────────────
        title_frame = tk.Frame(parent, bg=BG_PANEL, pady=4)
        title_frame.pack(fill="x", pady=(0, 4))
        tk.Label(title_frame, text="⬡  BARCODE  SCANNER",
                 font=("Helvetica", 14, "bold"), fg=ACCENT_BLUE, bg=BG_PANEL
                 ).pack()

        # ── Camera status banner ────────────────────────────────────────────
        self.connection_indicator = tk.Label(
            parent,
            text="  ●  Camera: Disconnected — waiting...  ",
            font=("Helvetica", 10, "bold"),
            fg="#ffffff", bg=ACCENT_RED, pady=3)
        self.connection_indicator.pack(fill="x", pady=(0, 4))

        # ── Status row ──────────────────────────────────────────────────────
        status_frame = tk.Frame(parent, bg=BG_PANEL, padx=10, pady=6)
        status_frame.pack(fill="x", pady=(0, 4))
        status_frame.columnconfigure(2, weight=1)

        self.status_label = tk.Label(status_frame,
                                      text=f"State: {self.state.value}",
                                      font=("Helvetica", 11, "bold"),
                                      fg=FG_TEXT, bg=BG_PANEL, anchor="w")
        self.status_label.grid(row=0, column=0, sticky="w")

        tk.Label(status_frame, text="  │  ", font=("Helvetica", 11),
                 fg=SEP_COLOR, bg=BG_PANEL).grid(row=0, column=1, sticky="w")

        self.reference_label = tk.Label(status_frame,
                                         text="Reference: Not set",
                                         font=("Helvetica", 11),
                                         fg=ACCENT_RED, bg=BG_PANEL, anchor="w")
        self.reference_label.grid(row=0, column=2, sticky="w")

        # ── Buttons ─────────────────────────────────────────────────────────
        btn_frame = tk.Frame(parent, bg=BG_DARK)
        btn_frame.pack(fill="x", pady=4)
        btn_frame.columnconfigure(0, weight=1)
        btn_frame.columnconfigure(1, weight=1)

        self.register_btn = tk.Button(
            btn_frame, text="Register Reference",
            command=self.register_from_next_scan,
            font=("Helvetica", 13, "bold"),
            bg=BTN_DISABLED, fg="#ffffff",
            activebackground="#3ab4d9", activeforeground="#ffffff",
            disabledforeground="#666666",
            padx=10, pady=12,
            relief=tk.FLAT, bd=0, cursor="hand2")
        self.register_btn.grid(row=0, column=0, padx=(0, 4), sticky="ew")

        self.start_stop_btn = tk.Button(
            btn_frame, text="Start Matching",
            command=self.on_start_stop_button,
            font=("Helvetica", 13, "bold"),
            bg=BTN_DISABLED, fg="#ffffff",
            activebackground="#444444", activeforeground="#ffffff",
            disabledforeground="#666666",
            padx=10, pady=12,
            relief=tk.FLAT, bd=0, cursor="hand2")
        self.start_stop_btn.grid(row=0, column=1, padx=(4, 0), sticky="ew")

        # ── Activity log ────────────────────────────────────────────────────
        log_header = tk.Frame(parent, bg=BG_PANEL)
        log_header.pack(fill="x")
        tk.Label(log_header, text="  ACTIVITY LOG",
                 font=("Helvetica", 9, "bold"),
                 fg=FG_MUTED, bg=BG_PANEL, anchor="w", pady=2
                 ).pack(fill="x")

        log_frame = tk.Frame(parent, bg=BG_LOG, bd=0)
        log_frame.pack(fill="both", expand=True, pady=(0, 2))

        self.scan_log_text = scrolledtext.ScrolledText(
            log_frame,
            font=("Consolas", 9),
            bg=BG_LOG, fg=FG_LOG,
            insertbackground=FG_LOG,
            selectbackground=SEP_COLOR,
            relief=tk.FLAT, bd=0,
            wrap=tk.WORD,
            padx=6, pady=4)
        self.scan_log_text.pack(fill="both", expand=True)

        self.update_button_states()
        self.update_reference_display(None)

    def _build_debug_tab(self, parent):
        """Build the Debug tab with dark theme."""
        # ── Title ───────────────────────────────────────────────────────────
        title_frame = tk.Frame(parent, bg=BG_PANEL, pady=4)
        title_frame.pack(fill="x", pady=(0, 4))
        tk.Label(title_frame, text="⬡  TCP  DEBUG  TOOL",
                 font=("Helvetica", 14, "bold"), fg=ACCENT_BLUE, bg=BG_PANEL
                 ).pack()

        tk.Label(parent,
                 text=f"Camera: {CAMERA_IP}  |  Data Port: {DATA_PORT}",
                 font=("Consolas", 9), fg=FG_MUTED, bg=BG_DARK
                 ).pack(pady=(0, 6))

        # ── Diagnostic Tests ────────────────────────────────────────────────
        tests_frame = tk.Frame(parent, bg=BG_PANEL, padx=10, pady=8)
        tests_frame.pack(fill="x", pady=(0, 4))

        tk.Label(tests_frame, text="DIAGNOSTIC TESTS",
                 font=("Helvetica", 9, "bold"),
                 fg=FG_MUTED, bg=BG_PANEL, anchor="w"
                 ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))

        tests = [
            ("t1", "Step 1: Ping Camera", self.debug_test_ping),
            ("t2", "Step 2: Data Port (9100)", self.debug_test_data_port),
            ("t3", "Step 3: Passive Listen (5s)", self.debug_test_passive_listen),
            ("t4", "Step 4: Continuous Listen (10s)", self.debug_test_continuous),
            ("t5", "Step 5: Buzzer Test", self.debug_test_buzzer),
        ]
        for i, (tid, label, cb) in enumerate(tests):
            ind = tk.Label(tests_frame, text="  ●  ",
                           font=("Helvetica", 12), fg=FG_MUTED, bg=BG_PANEL)
            ind.grid(row=i + 1, column=0, padx=(0, 3))
            self.debug_indicators[tid] = ind

            btn = tk.Button(
                tests_frame, text=label,
                command=lambda c=cb: threading.Thread(target=c, daemon=True).start(),
                font=("Helvetica", 10), width=30, anchor="w",
                bg=BG_DARK, fg=FG_TEXT,
                activebackground=BG_PANEL, activeforeground=FG_TEXT,
                relief=tk.FLAT, bd=0,
                padx=8, pady=4, cursor="hand2")
            btn.grid(row=i + 1, column=1, padx=3, pady=2, sticky="w")

        # ── Action buttons ──────────────────────────────────────────────────
        action_frame = tk.Frame(tests_frame, bg=BG_PANEL)
        action_frame.grid(row=len(tests) + 1, column=0, columnspan=2,
                          pady=(10, 3))

        tk.Button(action_frame, text="▶ RUN ALL",
                  command=self.debug_run_all,
                  font=("Helvetica", 11, "bold"),
                  bg=ACCENT_BLUE, fg="#ffffff",
                  activebackground="#3ab4d9", activeforeground="#ffffff",
                  relief=tk.FLAT, bd=0,
                  padx=15, pady=6, cursor="hand2"
                  ).pack(side="left", padx=5)

        tk.Button(action_frame, text="↺ Reset",
                  command=lambda: [
                      self.set_debug_indicator(t, "waiting")
                      for t in self.debug_indicators
                  ] or self.debug_log_text.delete("1.0", tk.END),
                  font=("Helvetica", 10),
                  bg=BG_DARK, fg=FG_TEXT,
                  activebackground=BG_PANEL, activeforeground=FG_TEXT,
                  relief=tk.FLAT, bd=0,
                  padx=10, pady=6, cursor="hand2"
                  ).pack(side="left", padx=5)

        # ── Debug log header ────────────────────────────────────────────────
        log_header = tk.Frame(parent, bg=BG_PANEL)
        log_header.pack(fill="x")
        tk.Label(log_header, text="  DEBUG LOG",
                 font=("Helvetica", 9, "bold"),
                 fg=FG_MUTED, bg=BG_PANEL, anchor="w", pady=2
                 ).pack(fill="x")

        # ── Debug log ───────────────────────────────────────────────────────
        log_frame = tk.Frame(parent, bg=BG_LOG, bd=0)
        log_frame.pack(fill="both", expand=True, pady=(0, 2))

        self.debug_log_text = scrolledtext.ScrolledText(
            log_frame,
            font=("Consolas", 9),
            bg=BG_LOG, fg=FG_LOG,
            insertbackground=FG_LOG,
            selectbackground=SEP_COLOR,
            relief=tk.FLAT, bd=0,
            wrap=tk.WORD,
            padx=6, pady=4)
        self.debug_log_text.pack(fill="both", expand=True)

        # Copy log button
        tk.Button(parent, text="📋 Copy Log",
                  command=self.debug_copy_log,
                  font=("Helvetica", 9),
                  bg=BG_PANEL, fg=FG_TEXT,
                  activebackground=BG_DARK, activeforeground=FG_TEXT,
                  relief=tk.FLAT, bd=0,
                  padx=8, pady=3, cursor="hand2"
                  ).pack(pady=(2, 0))

    # ============================================================
    # CLEANUP
    # ============================================================
    def cleanup(self):
        self.running = False
        self.state = State.IDLE
        time.sleep(0.3)
        if HAS_GPIO and self.buzzer_request:
            try:
                self._set_all_outputs(gpiod.line.Value.INACTIVE)
                self.buzzer_request.release()
            except Exception:
                pass
            self.buzzer_request = None
        if HAS_GPIO and self.buzzer_chip:
            try:
                self.buzzer_chip.close()
            except Exception:
                pass
            self.buzzer_chip = None
        self.log_to_file(f"Session ended: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    # ============================================================
    # MAIN
    # ============================================================
    def run(self):
        self.create_gui()
        self.log_to_file(f"\nSession: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

        self.scan_log("=" * 50)
        self.scan_log("  BARCODE SCANNER — SELF TRIGGER MODE")
        self.scan_log("=" * 50)
        self.scan_log(f"Camera: {CAMERA_IP}:{DATA_PORT}")
        self.scan_log(f"Camera self-triggers every ~1s")
        self.scan_log(f"Dedup cooldown: {DEDUP_COOLDOWN_SEC}s")
        self.scan_log(f"No trigger port — passive listener only")
        self.scan_log("=" * 50 + "\n")

        self.init_buzzer()

        # Start reader thread + queue processor
        self.running = True
        self.reader_thread = threading.Thread(target=self.reader_loop, daemon=True)
        self.reader_thread.start()
        self.root.after(GUI_POLL_MS, self.process_queue)

        self.scan_log("✓ Ready! Register a reference barcode to begin.\n")

        try:
            self.root.mainloop()
        except KeyboardInterrupt:
            pass
        finally:
            self.cleanup()


if __name__ == "__main__":
    app = ScannerApp()
    app.run()