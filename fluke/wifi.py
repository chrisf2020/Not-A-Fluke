# Wi-Fi button: nearby AP scanner, AP info screen and the Wi-Fi speed test

import os
import re
import math
import time
import threading
import subprocess
import tkinter as tk
from datetime import datetime

from .config import WIFI_INTERFACE, BG, CARD_BG, BAR_BG, ACCENT, TEXT, MUTED, GOOD, OK, BAD, logger, px
from .graph import MetricsGraph, ChannelGraph, band_aps, ap_color, best_channel, blend
from .speed import get_ip, route_interface, run_ping_test, run_bandwidth_test, speed_test_lock


# --- WI-FI SCANNER HELPERS ---

# 2437 -> 6, 5805 -> 161, 5975 -> 5 (6 GHz)
def freq_to_channel(freq):
    if freq == 2484:
        return 14
    if 2412 <= freq <= 2472:
        return (freq - 2407) // 5
    if 5000 <= freq <= 5900:
        return (freq - 5000) // 5
    if 5925 <= freq <= 7125:
        return (freq - 5950) // 5
    return 0


# middle of the AP's whole channel in MHz. freq is only the primary 20 MHz channel, a 40 or 80 MHz
# AP is centred somewhere else (the channel map needs the middle to draw the arch in the right place)
def ap_center_freq(ap):
    width = int(re.match(r"\d+", ap["width"]).group())
    if width >= 80 and ap.get("segment1", 0) > 0 and ap["freq"] < 5925:
        segment = ap.get("segment2", 0) if width == 160 and ap.get("segment2", 0) > 0 else ap["segment1"]
        return 5000 + 5 * segment
    if width == 40 and ap.get("offset") == "above":
        return ap["freq"] + 10
    if width == 40 and ap.get("offset") == "below":
        return ap["freq"] - 10
    return ap["freq"]


# parses "iw dev wlan0 scan" output into a list of AP dicts
def parse_iw_scan(text):
    access_points = []
    ap = None

    for raw_line in text.splitlines():
        line = raw_line.strip()

        # each AP starts with a line like: BSS 18:60:41:57:46:56(on wlan0) -- associated
        if raw_line.startswith("BSS "):
            ap = {
                "bssid": raw_line[4:21], "ssid": "<hidden>", "freq": 0, "channel": 0,
                "signal": -100, "security": "OPEN", "auth": "", "width": "20 MHz",
                "standard": "a/b/g", "clients": "--", "busy": "--",
                "connected": "associated" in raw_line,
            }
            access_points.append(ap)
            continue

        if ap is None:
            continue

        if line.startswith("freq:"):
            ap["freq"] = int(float(line.split(":")[1]))
            ap["channel"] = freq_to_channel(ap["freq"])
        elif line.startswith("signal:"):
            ap["signal"] = int(float(line.split(":")[1].split()[0]))
        elif line.startswith("SSID:"):
            name = line[5:].strip()
            if name != "" and name.replace("\\x00", "") != "":
                ap["ssid"] = name
        elif line.startswith("capability:") and "Privacy" in line:
            ap["security"] = "WEP"
        elif line.startswith("WPA:"):
            ap["security"] = "WPA"
        elif line.startswith("RSN:"):
            ap["security"] = "WPA2"
        elif "Authentication suites:" in line:
            ap["auth"] = ap["auth"] + line
        elif "station count:" in line:
            ap["clients"] = line.split(":")[1].strip()
        elif "channel utilisation:" in line:
            # comes as "6/255", turn it into a percent
            parts = line.split(":")[1].strip().split("/")
            ap["busy"] = str(round(int(parts[0]) * 100 / int(parts[1]))) + "%"
        elif "channel width:" in line and "MHz" in line and "STA" not in line:
            width = re.search(r"\((.*MHz)\)", line)
            if width:
                ap["width"] = width.group(1)
        elif "secondary channel offset:" in line:
            ap["offset"] = line.split(":")[1].strip()
        elif "center freq segment 1:" in line:
            ap["segment1"] = int(line.split(":")[1])
        elif "center freq segment 2:" in line:
            ap["segment2"] = int(line.split(":")[1])
        elif line.startswith("HT capabilities") and ap["standard"] == "a/b/g":
            ap["standard"] = "Wi-Fi 4 (n)"
        elif line.startswith("VHT capabilities"):
            ap["standard"] = "Wi-Fi 5 (ac)"
        elif line.startswith("HE capabilities"):
            ap["standard"] = "Wi-Fi 6 (ax)"
        elif line.startswith("EHT capabilities"):
            ap["standard"] = "Wi-Fi 7 (be)"

    for ap in access_points:
        # HT only says "secondary channel offset: above/below" for a 40 MHz AP, never the width
        if ap["width"] == "20 MHz" and ap.get("offset") in ("above", "below"):
            ap["width"] = "40 MHz"
        ap["center"] = ap_center_freq(ap)

    # SAE is WPA3, lots of APs offer both
    for ap in access_points:
        if "SAE" in ap["auth"] and "PSK" in ap["auth"]:
            ap["security"] = "WPA2/3"
        elif "SAE" in ap["auth"]:
            ap["security"] = "WPA3"
        elif "802.1X" in ap["auth"]:
            ap["security"] = "WPA2-ENT"

    return access_points


# False on a VM or a Pi with wifi turned off, no radio to use
def has_wifi():
    return os.path.exists(f"/sys/class/net/{WIFI_INTERFACE}/wireless")


# takes ~4s. if the radio is busy, retry then use its cached results
# returns APs strongest first
def scan_wifi():
    if not has_wifi():
        logger.warning("no wifi adapter (%s) - nothing to scan", WIFI_INTERFACE)
        return []

    output = ""
    for attempt in range(3):
        result = subprocess.run(["iw", "dev", WIFI_INTERFACE, "scan"], capture_output=True, text=True, timeout=20)
        output = result.stdout
        if "BSS " in output:
            break
        time.sleep(1)

    if "BSS " not in output:
        logger.warning("wifi scan failed, using cached results")
        result = subprocess.run(["iw", "dev", WIFI_INTERFACE, "scan", "dump"], capture_output=True, text=True, timeout=10)
        output = result.stdout

    access_points = parse_iw_scan(output)
    access_points.sort(key=lambda ap: ap["signal"], reverse=True)
    number_duplicates(access_points)
    return access_points


# lots of access points share a name (a school has many "Guest" ones), so give each a number:
# "Guest (1)" is the strongest, "Guest (2)" the next. A name used once stays as it is.
# The numbered name goes in ap["name"], ap["ssid"] stays the real one
def number_duplicates(access_points):
    totals = {}
    for ap in access_points:
        totals[ap["ssid"]] = totals.get(ap["ssid"], 0) + 1
    counts = {}
    for ap in access_points:
        ssid = ap["ssid"]
        ap["name"] = ssid
        if totals[ssid] > 1 and ssid != "<hidden>":
            counts[ssid] = counts.get(ssid, 0) + 1
            ap["name"] = f"{ssid} ({counts[ssid]})"


# the last scan the radio already has, instant (no new scan). Used for the PDF
def cached_wifi():
    if not has_wifi():
        return []
    result = subprocess.run(["iw", "dev", WIFI_INTERFACE, "scan", "dump"], capture_output=True, text=True, timeout=10)
    access_points = parse_iw_scan(result.stdout)
    access_points.sort(key=lambda ap: ap["signal"], reverse=True)
    number_duplicates(access_points)
    return access_points


# lots of access points share a name (a school has many "Guest" ones), so give each a number:
# "Guest (1)" is the strongest, "Guest (2)" the next. A name used once stays as it is.
# The numbered name goes in ap["name"], ap["ssid"] stays the real one
def number_duplicates(access_points):
    totals = {}
    for ap in access_points:
        totals[ap["ssid"]] = totals.get(ap["ssid"], 0) + 1
    counts = {}
    for ap in access_points:
        ssid = ap["ssid"]
        ap["name"] = ssid
        if totals[ssid] > 1 and ssid != "<hidden>":
            counts[ssid] = counts.get(ssid, 0) + 1
            ap["name"] = f"{ssid} ({counts[ssid]})"


# which network the Pi's wifi is on and how strong
# returns {"ssid": ..., "signal": ...} or None if not connected
def parse_iw_link(text):
    if not text.startswith("Connected"):
        return None
    link = {"ssid": "<hidden>", "signal": None}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("SSID:"):
            link["ssid"] = line[5:].strip()
        elif line.startswith("signal:"):
            link["signal"] = int(float(line.split(":")[1].split()[0]))
    return link


def wifi_link():
    try:
        result = subprocess.run(["iw", "dev", WIFI_INTERFACE, "link"], capture_output=True, text=True, timeout=5)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    return parse_iw_link(result.stdout)


SIGNAL_WORDS = ["Weak", "Fair", "Good", "Excellent"]
SIGNAL_COLORS = [BAD, "#FFA500", OK, GOOD]


# 0 = weak .. 3 = excellent
def signal_level(dbm):
    if dbm >= -60:
        return 3
    if dbm >= -70:
        return 2
    if dbm >= -80:
        return 1
    return 0


def signal_color(dbm):
    return SIGNAL_COLORS[signal_level(dbm)]


# ▂▄▆█ with one bar per level
def signal_bars(dbm):
    return "▂▄▆█"[:signal_level(dbm) + 1].ljust(4)


def band_name(freq):
    if freq < 3000:
        return "2.4 GHz"
    if freq < 5925:
        return "5 GHz"
    return "6 GHz"


# very rough guess (assumes 20 dBm AP, indoor loss), can be off by 2x
# good enough to tell which AP is closer
def estimate_distance(dbm, freq):
    if freq <= 0:
        return "--"
    loss_at_one_metre = 20 * math.log10(freq) - 27.55
    metres = 10 ** ((20 - dbm - loss_at_one_metre) / 33)
    if metres < 10:
        return "~" + str(round(metres, 1)) + " m"
    return "~" + str(round(metres)) + " m"


# what the AP info screen shows, in plain words: [(label, value), ...]
def ap_detail_rows(ap):
    security = "Open (no password)" if ap["security"] == "OPEN" else f"Locked ({ap['security']})"
    rows = [
        ("Name", ap.get("name", ap["ssid"])),
        ("Signal", f"{SIGNAL_WORDS[signal_level(ap['signal'])]} ({ap['signal']} dBm)"),
        ("Distance", f"{estimate_distance(ap['signal'], ap['freq'])} (rough)"),
        ("Band", f"{band_name(ap['freq'])}, channel {ap['channel']}"),
        ("Security", security),
        ("Wi-Fi type", ap["standard"]),
        ("Devices on it", ap["clients"]),
        ("Channel busy", ap["busy"]),
        ("MAC", ap["bssid"]),
    ]
    if ap["connected"]:
        rows.append(("", "The Pi is connected to this one"))
    return rows


# --- WI-FI SCREENS (mixed into FlukeApp, see app.py) ---

class WifiScreens:

    # the three buttons along the top of every Wi-Fi screen
    def wifi_tabs(self):
        return [("Networks", self.show_wifi_frame), ("Channels", self.open_wifi_channels), ("Speed", self.open_wifi_speed)]

    # list of nearby networks, strongest first
    def build_wifi_ui(self):
        self.wifi_scanning = False
        self.pressed_row = None          # the network row under your finger, see row_pressed
        self.wifi_frame = tk.Frame(self.container, bg=BG)
        self.make_switcher(self.wifi_frame, self.wifi_tabs(), "Networks")

        top = tk.Frame(self.wifi_frame, bg=BG)
        top.pack(fill=tk.X, padx=px(8))
        self.wifi_status_lbl = tk.Label(top, text="", font=("Helvetica", 10), bg=BG, fg=MUTED)
        self.wifi_status_lbl.pack(side=tk.LEFT)
        self.wifi_scan_button = self.make_button(top, "↻ Scan", self.start_wifi_scan, size=11)
        self.wifi_scan_button.pack(side=tk.RIGHT, pady=px(2))

        self.wifi_canvas, self.wifi_rows = self.make_scroll_area(self.wifi_frame)

    # channel map: every nearby AP drawn as an arch on its channel, one band at a time
    def build_wifi_channels_ui(self):
        self.wifi_aps = []
        self.channel_band = "2.4"
        self.channels_frame = tk.Frame(self.container, bg=BG)
        self.make_switcher(self.channels_frame, self.wifi_tabs(), "Channels")

        top = tk.Frame(self.channels_frame, bg=BG)
        top.pack(fill=tk.X, padx=px(8))
        # its own line under the buttons, so the buttons always fit
        self.channels_status_lbl = tk.Label(top, text="", font=("Helvetica", 10), bg=BG, fg=MUTED)
        self.channels_status_lbl.pack(side=tk.BOTTOM, anchor="w")
        self.channels_scan_button = self.make_button(top, "↻ Scan", self.start_wifi_scan, size=11)
        self.channels_scan_button.pack(side=tk.RIGHT, pady=px(2))
        self.channels_band_button = self.make_button(top, "2.4 GHz", self.toggle_channel_band, size=11)
        self.channels_band_button.pack(side=tk.RIGHT, padx=px(4), pady=px(2))
        # zoom in / out on the channels, drag sideways on the chart to move along
        self.make_button(top, "+", lambda: self.channel_graph.zoom_in(), size=11).pack(side=tk.RIGHT, padx=px(2))
        self.make_button(top, "−", lambda: self.channel_graph.zoom_out(), size=11).pack(side=tk.RIGHT, padx=px(2))

        # names and colours under the chart, tap one (or its arch) for the details
        self.channel_legend = tk.Frame(self.channels_frame, bg=BG)
        self.channel_legend.pack(side=tk.BOTTOM, fill=tk.X, padx=px(8), pady=(0, px(4)))

        self.channel_graph = ChannelGraph(self.channels_frame, on_tap=self.show_ap_from_channels)
        self.channel_graph.canvas.pack(fill=tk.BOTH, expand=True, padx=px(8), pady=(px(2), px(4)))

    # shown when a network is tapped
    def build_ap_ui(self):
        self.ap_frame = tk.Frame(self.container, bg=BG)
        self.ap_back = self.show_wifi_frame      # Back goes to the list or the channel map
        self.make_header(self.ap_frame, "Network info", back=lambda: self.ap_back())
        self.ap_canvas, ap_inner = self.make_scroll_area(self.ap_frame)
        self.ap_card = tk.Frame(ap_inner, bg=BG)
        self.ap_card.pack(fill=tk.X)

    # same graph as the Cable tab but over wifi instead of the cable
    def build_wifi_speed_ui(self):
        self.wifi_speed_running = False
        self.wifi_speed_done = False
        self.wifi_speed_frame = tk.Frame(self.container, bg=BG)
        self.make_switcher(self.wifi_speed_frame, self.wifi_tabs(), "Speed")

        top = tk.Frame(self.wifi_speed_frame, bg=BG)
        top.pack(fill=tk.X, padx=px(8))
        self.wifi_speed_status_lbl = tk.Label(top, text="", font=("Helvetica", 10), bg=BG, fg=MUTED,
                                              wraplength=px(280), justify=tk.LEFT)
        self.wifi_speed_status_lbl.pack(side=tk.LEFT)
        self.wifi_speed_button = self.make_button(top, "▶ Run", self.start_wifi_speed_test, size=11)
        self.wifi_speed_button.pack(side=tk.RIGHT, pady=px(2))

        self.wifi_speed_canvas, inner = self.make_scroll_area(self.wifi_speed_frame)
        card = self.make_card(inner, "Wi-Fi speed")
        self.wifi_graph = MetricsGraph(card, WIFI_INTERFACE)
        self.wifi_graph.canvas.pack(fill=tk.X, padx=px(4), pady=px(4))

    def open_wifi(self):
        if self.current_view in ("wifi_speed", "channels"):
            return
        self.show_wifi_frame()
        self.wifi_canvas.yview_moveto(0)
        self.start_wifi_scan()

    def show_wifi_frame(self):
        self.show_frame(self.wifi_frame, "wifi")

    # Channels button: shows the last scan, or scans if there hasn't been one yet
    def open_wifi_channels(self):
        self.show_frame(self.channels_frame, "channels")
        if len(self.wifi_aps) == 0 and not self.wifi_scanning:
            self.start_wifi_scan()

    # flips the channel map between 2.4 GHz and 5 GHz
    def toggle_channel_band(self):
        self.channel_band = "5" if self.channel_band == "2.4" else "2.4"
        self.channels_band_button.config(text=f"{self.channel_band} GHz")
        self.update_channel_status()
        self.channel_graph.show(self.wifi_aps, self.channel_band)
        self.update_channel_legend()

    # one coloured name per network on this band, same colours as the chart
    def update_channel_legend(self):
        for child in self.channel_legend.winfo_children():
            child.destroy()
        columns = 2 if self.portrait else 3
        most = 14 if self.portrait else 9
        spot = 0
        # rank keeps each name the same colour as its arch. Hidden networks are left out of the list
        for rank, ap in enumerate(band_aps(self.wifi_aps, self.channel_band)):
            if ap["ssid"] == "<hidden>":
                continue
            if spot == most:
                break
            label = tk.Label(self.channel_legend, text=f"● {ap.get('name', ap['ssid'])}", font=("Helvetica", 10, "bold"),
                             bg=BG, fg=ap_color(rank), anchor="w")
            label.grid(row=spot // columns, column=spot % columns, sticky="ew", padx=px(4))
            label.bind("<ButtonPress-1>", lambda event, w=label: self.row_pressed(w))
            label.bind("<B1-Motion>", self.row_moved)
            label.bind("<ButtonRelease-1>", lambda event, a=ap, r=rank:
                       self.row_released(lambda: self.show_ap_from_channels(a, ap_color(r))))
            spot = spot + 1
        for column in range(columns):
            self.channel_legend.columnconfigure(column, weight=1, uniform="legend")

    # "4 on 2.4 GHz at 12:24 PM" under the Channels tab
    def update_channel_status(self):
        if len(self.wifi_aps) == 0:
            return
        count = len(band_aps(self.wifi_aps, self.channel_band))
        best = best_channel(self.wifi_aps, self.channel_band)
        self.channels_status_lbl.config(text=f"{count} on {self.channel_band} GHz at {self.wifi_scan_stamp}, "
                                             f"best channel {best}")

    # scan takes ~4s so it runs on a thread to keep the screen responsive
    def start_wifi_scan(self):
        if self.wifi_scanning:
            return
        if not has_wifi():
            self.wifi_status_lbl.config(text="No Wi-Fi adapter on this device")
            self.channels_status_lbl.config(text="No Wi-Fi adapter on this device")
            return
        self.wifi_scanning = True
        self.wifi_scan_button.config(text="Scanning...")
        self.channels_scan_button.config(text="Scanning...")
        self.wifi_status_lbl.config(text="Looking for networks...")
        self.channels_status_lbl.config(text="Looking for networks...")
        threading.Thread(target=self.wifi_scan_thread, daemon=True).start()

    def wifi_scan_thread(self):
        try:
            access_points = scan_wifi()
        except Exception:
            logger.exception("wifi scan failed")
            access_points = []
        self.root.after(0, self.show_wifi_results, access_points)

    # each row: signal bars, name, band and locked/open. tap for more
    def show_wifi_results(self, access_points, stamp=None):
        self.wifi_scanning = False
        self.wifi_scan_button.config(text="↻ Scan")
        self.channels_scan_button.config(text="↻ Scan")

        for child in self.wifi_rows.winfo_children():
            child.destroy()

        stamp = stamp or datetime.now().strftime("%I:%M %p")
        self.wifi_aps = access_points
        self.wifi_scan_stamp = stamp
        self.channel_graph.show(access_points, self.channel_band)
        self.update_channel_legend()
        self.update_channel_status()
        if len(access_points) == 0:
            self.channels_status_lbl.config(text="No networks found")
        self.wifi_status_lbl.config(text=f"{len(access_points)} networks at {stamp}")

        if len(access_points) == 0:
            tk.Label(self.wifi_rows, text="No networks found", font=("Helvetica", 14),
                     bg=BG, fg=MUTED).pack(pady=px(30))
            return

        for ap in access_points:
            row = self.rounded_box(self.wifi_rows, padx=px(8), pady=px(2), radius=px(22))
            name = ap.get("name", ap["ssid"]) + ("  (Pi)" if ap["connected"] else "")
            lock = "open" if ap["security"] == "OPEN" else "locked"
            parts = [
                tk.Label(row, text=signal_bars(ap["signal"]), font=("DejaVu Sans Mono", 12, "bold"),
                         bg=CARD_BG, fg=signal_color(ap["signal"])),
                tk.Label(row, text=name, font=("Helvetica", 12, "bold"), bg=CARD_BG, fg=TEXT, anchor="w"),
                tk.Label(row, text=f"{band_name(ap['freq'])}  {lock}", font=("Helvetica", 10), bg=CARD_BG, fg=MUTED),
            ]
            parts[0].pack(side=tk.LEFT, padx=(px(8), px(4)), pady=px(5))
            parts[2].pack(side=tk.RIGHT, padx=px(8))
            parts[1].pack(side=tk.LEFT, fill=tk.X, expand=True)
            for widget in [row] + parts:
                widget.bind("<ButtonPress-1>", lambda event, r=row: self.row_pressed(r))
                widget.bind("<B1-Motion>", self.row_moved)
                widget.bind("<ButtonRelease-1>", lambda event, a=ap: self.row_released(lambda: self.show_ap_info(a)))

    # press a network (in the list, or a name under the channel graph): it lights up so you can see
    # which one you're about to open. Slide off it (or scroll) and it goes back to normal, and
    # letting go does nothing
    def row_pressed(self, row):
        self.pressed_row = row
        self.light_up_row(row, True)

    def row_moved(self, event):
        row = self.pressed_row
        if row is None:
            return
        under = self.root.winfo_containing(event.x_root, event.y_root)
        on_row = under is not None and (under == row or under.master == row)
        # the rounded edge around a list row counts as the row too
        if isinstance(row.master, tk.Canvas) and under == row.master:
            on_row = True
        if self.drag_moved or not on_row:
            self.light_up_row(row, False)
            self.pressed_row = None

    # open_it = what to show when the finger lifts on the same network it pressed
    def row_released(self, open_it):
        row = self.pressed_row
        self.pressed_row = None
        if row is None:
            return
        self.light_up_row(row, False)
        open_it()

    # the row and everything in it get a light blue (or back to normal)
    def light_up_row(self, row, on):
        normal = BG if row.master == self.channel_legend else CARD_BG
        color = blend(ACCENT, normal, 0.75) if on else normal
        row.config(bg=color)
        for child in row.winfo_children():
            child.config(bg=color)
        if isinstance(row.master, tk.Canvas):
            row.master.itemconfig("face", fill=color)

    # ignore the tap if the finger was dragging, otherwise scrolling
    # would open whatever row you started on
    def show_ap_info(self, ap):
        if self.drag_moved:
            return
        self.ap_back = self.show_wifi_frame
        self.fill_ap_info(ap)

    # tapped on the channel map, Back goes back to the map. The name keeps the chart's colour
    def show_ap_from_channels(self, ap, color=ACCENT):
        self.ap_back = lambda: self.show_frame(self.channels_frame, "channels")
        self.fill_ap_info(ap, color)

    def fill_ap_info(self, ap, color=ACCENT):
        for child in self.ap_card.winfo_children():
            child.destroy()
        card = self.make_card(self.ap_card, ap.get("name", ap["ssid"]), color)
        for label, value in ap_detail_rows(ap)[1:]:
            self.make_row(card, label, value)
        tk.Frame(card, bg=CARD_BG, height=px(6)).pack()
        self.show_frame(self.ap_frame, "ap")
        self.ap_canvas.yview_moveto(0)

    # --- WI-FI SPEED TEST ---

    # runs once the first time you open it, after that use Run
    def open_wifi_speed(self):
        self.show_frame(self.wifi_speed_frame, "wifi_speed")
        self.wifi_speed_canvas.yview_moveto(0)
        if not self.wifi_speed_done:
            self.start_wifi_speed_test()

    def start_wifi_speed_test(self):
        if self.wifi_speed_running:
            return
        if not has_wifi():
            self.wifi_speed_status_lbl.config(text="No Wi-Fi adapter on this device", fg=BAD)
            return
        wifi_ip = get_ip(WIFI_INTERFACE)
        if wifi_ip == "":
            self.wifi_speed_status_lbl.config(text="The Pi isn't connected to Wi-Fi", fg=BAD)
            return
        if route_interface(wifi_ip) not in ("", WIFI_INTERFACE):
            # traffic would go out the cable, so the numbers wouldn't be wifi
            self.wifi_speed_status_lbl.config(text="Unplug the cable to test Wi-Fi", fg=BAD)
            return
        self.wifi_speed_running = True
        self.wifi_speed_done = True
        self.wifi_speed_button.config(text="Testing...")
        threading.Thread(target=self.wifi_speed_thread, daemon=True).start()

    def set_wifi_speed_status(self, text, color=ACCENT):
        self.root.after(0, lambda: self.wifi_speed_status_lbl.config(text=text, fg=color))

    # ping burst + bandwidth test over wifi, then draw the graph
    def wifi_speed_thread(self):
        results = {"speed_down": "Failed", "speed_up": "Failed", "ping_latency": "Failed",
                   "ping_jitter": "Failed", "ping_loss": "Failed"}
        curves = {"down": [], "up": []}
        try:
            link = wifi_link()
            name = link["ssid"] if link else WIFI_INTERFACE
            logger.info("wifi speed test started on %s", name)

            self.set_wifi_speed_status(f"{name}: checking ping...")
            run_ping_test(results, WIFI_INTERFACE)

            if speed_test_lock.locked():
                self.set_wifi_speed_status("Waiting for the LAN test to finish...")
            curves = run_bandwidth_test(
                results, WIFI_INTERFACE,
                on_status=lambda text: self.set_wifi_speed_status(f"{name}: {text}")
            )

            # kept for History > Speed history
            if results["speed_down"] != "Failed":
                from .history import save_scan_record, now_stamp
                from .config import WIFI_LOG_PATH
                save_scan_record({"ssid": name, "started_at": now_stamp(), "speed_down": results["speed_down"],
                                  "speed_up": results["speed_up"]}, WIFI_LOG_PATH)
            stamp = datetime.now().strftime("%I:%M %p")
            signal = f", {SIGNAL_WORDS[signal_level(link['signal'])].lower()} signal" if link and link["signal"] is not None else ""
            self.set_wifi_speed_status(f"{name}{signal}, tested {stamp}", MUTED)
        except Exception:
            logger.exception("wifi speed test failed")
            self.set_wifi_speed_status("Wi-Fi speed test failed (see notafluke log)", BAD)
        self.root.after(0, self.finish_wifi_speed_test, results, curves)

    def finish_wifi_speed_test(self, results, curves):
        self.wifi_speed_last = (results, curves)     # kept when the screen turns
        self.wifi_speed_running = False
        self.wifi_speed_button.config(text="▶ Run")
        self.wifi_graph.show(results, curves)
