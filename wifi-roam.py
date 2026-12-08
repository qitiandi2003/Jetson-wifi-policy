#!/usr/bin/python3
"""Switch weak Wi-Fi and recover a lost connection using saved networks."""

import argparse
import json
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass

import dbus

NM = "org.freedesktop.NetworkManager"
ROOT = "/org/freedesktop/NetworkManager"
DEVICE = NM + ".Device"
WIRELESS = DEVICE + ".Wireless"
DISCONNECTED = 30
CONFIG = 50
NEED_AUTH = 60
ACTIVATED = 100
USER_REQUESTED = 39
PERIOD = 1
WEAK_SAMPLES = 2
WEAK = 60
CRITICAL = 30
MINIMUM = 65
ADVANTAGE = 15
RECENT_AP_AGE = 35
SWITCH_COOLDOWN = 25
URGENT_SWITCH_COOLDOWN = 10
FAILURE_COOLDOWN = 300
RETRY_DELAY = 8
BACKGROUND_SCAN_INTERVAL = 20
DEGRADED_SCAN_INTERVAL = 10
SCAN_TIMEOUT = 15
SCAN_PROBE_GRACE = 3
ACTIVATION_WAIT = 12
RECOVERY_WINDOW = 180
PROBE_BAD_SAMPLES = 2
PROBE_SLOW_MS = 150
PING_LATENCY = re.compile(r"\btime[=<]([0-9]+(?:\.[0-9]+)?)")
LINK_BSSID = re.compile(r"^Connected to ([0-9a-f:]+)", re.IGNORECASE)
LINK_SIGNAL = re.compile(r"^\s*signal:\s+(-[0-9]+) dBm", re.MULTILINE)
RECOVERY_STAGES = {
    CONFIG: (8, "associating"),
    NEED_AUTH: (1, "waiting for credentials"),
    ACTIVATED: (3, "lost its access point"),
}


@dataclass(frozen=True)
class Candidate:
    uuid: str
    ssid: str
    bssid: str
    strength: int
    priority: int = 0

    @property
    def key(self):
        return self.uuid, self.bssid


def choose(current, candidates, blocked=(), *, require_signal_gain=True):
    minimum = max(MINIMUM, current.strength + ADVANTAGE) if require_signal_gain else MINIMUM
    return max(
        (ap for ap in candidates
         if ap.ssid != current.ssid
         and ap.bssid not in blocked
         and ap.strength >= minimum),
        key=lambda ap: (ap.strength, ap.priority, ap.uuid, ap.bssid),
        default=None,
    )


class NetworkManager:
    def __init__(self, interface, networks):
        self.bus = dbus.SystemBus()
        self.root = self.proxy(ROOT, NM)
        self.interface = interface
        self.networks = {ssid.encode() for ssid in networks}
        self.device = self.root.GetDeviceByIpIface(interface, timeout=5)
        self.wireless = self.proxy(self.device, WIRELESS)

    def proxy(self, path, interface):
        return dbus.Interface(self.bus.get_object(NM, path, introspect=False), interface)

    def properties(self, path, interface):
        return self.proxy(path, "org.freedesktop.DBus.Properties").GetAll(interface, timeout=5)

    def current(self, *, live_signal=False):
        device = self.properties(self.device, DEVICE)
        if device["State"] != ACTIVATED or device["ActiveConnection"] == "/":
            return None
        wireless = self.properties(self.device, WIRELESS)
        if wireless["ActiveAccessPoint"] == "/":
            return None
        connection = self.properties(device["ActiveConnection"], NM + ".Connection.Active")
        ap = self.properties(wireless["ActiveAccessPoint"], NM + ".AccessPoint")
        bssid = str(ap["HwAddress"]).upper()
        strength = int(ap["Strength"])
        if live_signal:
            strength = self.live_strength(bssid, strength)
        return Candidate(str(connection["Uuid"]), bytes(ap["Ssid"]).decode(errors="replace"),
                         bssid, strength)

    def live_strength(self, bssid, reported):
        try:
            result = subprocess.run(["iw", "dev", self.interface, "link"],
                                    capture_output=True, text=True, timeout=0.4)
        except (OSError, subprocess.TimeoutExpired):
            return reported
        link = LINK_BSSID.match(result.stdout)
        signal = LINK_SIGNAL.search(result.stdout)
        if result.returncode or not link or link[1].upper() != bssid or not signal:
            return reported
        dbm = int(signal[1])
        # NetworkManager's station strength is polled every six seconds. Use the
        # same nl80211 scale to catch a fall before the next daemon update.
        return min(reported, max(30, 120 + dbm)) if dbm <= -70 else reported

    def automatic_enabled(self):
        device = self.properties(self.device, DEVICE)
        return device["Managed"] and device["Autoconnect"]

    def recovery_stage(self, uuid):
        device = self.properties(self.device, DEVICE)
        state = int(device["State"])
        if (not device["Managed"] or not device["Autoconnect"]
                or device["StateReason"][1] == USER_REQUESTED
                or (state != DISCONNECTED and state not in RECOVERY_STAGES)):
            return None
        path = str(device["ActiveConnection"])
        if state == DISCONNECTED:
            return (state, path) if path == "/" else None
        if path == "/" or self.properties(path, NM + ".Connection.Active")["Uuid"] != uuid:
            return None
        if state == ACTIVATED and self.properties(self.device, WIRELESS)["ActiveAccessPoint"] != "/":
            return None
        return state, path

    def last_scan(self):
        return int(self.properties(self.device, WIRELESS)["LastScan"])

    def request_scan(self):
        previous = self.last_scan()
        self.wireless.RequestScan(dbus.Dictionary({}, signature="sv"), timeout=5)
        return previous

    def candidates(self, max_age=RECENT_AP_AGE):
        profiles = []
        for path in self.properties(self.device, DEVICE)["AvailableConnections"]:
            settings = self.proxy(path, NM + ".Settings.Connection").GetSettings(timeout=5)
            wifi = settings.get("802-11-wireless", {})
            profile = settings["connection"]
            if profile.get("autoconnect", True) and bytes(wifi.get("ssid", [])) in self.networks:
                profiles.append((profile, wifi))

        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        cutoff = now - max_age
        for path in self.wireless.GetAccessPoints(timeout=5):
            ap = self.properties(path, NM + ".AccessPoint")
            if not cutoff <= ap["LastSeen"] <= now:
                continue
            bssid = str(ap["HwAddress"]).upper()
            for profile, wifi in profiles:
                if bytes(ap["Ssid"]) != bytes(wifi["ssid"]):
                    continue
                if "bssid" in wifi and bytes(wifi["bssid"]).hex(":").upper() != bssid:
                    continue
                frequency = ap["Frequency"]
                band = wifi.get("band")
                if (band == "a" and frequency < 4900) or (band == "bg" and frequency >= 2500):
                    continue
                if wifi.get("channel") and wifi["channel"] != (
                    (frequency - 5000) // 5 if frequency >= 5000 else
                    14 if frequency == 2484 else (frequency - 2407) // 5
                ):
                    continue
                yield Candidate(str(profile["uuid"]), bytes(ap["Ssid"]).decode(errors="replace"),
                                bssid, int(ap["Strength"]), int(profile.get("autoconnect-priority", 0)))

    def gateway_address(self):
        result = subprocess.run(
            ["ip", "-j", "-4", "route", "show", "default", "dev", self.interface],
            capture_output=True, text=True, check=True, timeout=5,
        )
        routes = json.loads(result.stdout)
        return routes[0].get("gateway") if routes else None

    def probe_gateway(self):
        gateway = self.gateway_address()
        if not gateway:
            return None
        return subprocess.Popen(
            ["ping", "-n", "-I", self.interface, "-c", "1", "-W", "1", "-w", "1", gateway],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            env=dict(os.environ, LC_ALL="C"),
        )

    def gateway_reachable(self):
        gateway = self.gateway_address()
        return bool(gateway and any(
            subprocess.run(
                ["ping", "-n", "-I", self.interface, "-c", "1", "-w", "2", gateway],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3,
            ).returncode == 0
            for _ in range(3)
        ))

    def switch(self, candidate, *, expected_recovery=None):
        checkpoint = self.root.CheckpointCreate(
            dbus.Array([self.device], signature="o"), dbus.UInt32(55), dbus.UInt32(0), timeout=5,
        )
        if expected_recovery is not None:
            uuid, stage = expected_recovery
            try:
                unchanged = self.recovery_stage(uuid) == stage
            except dbus.DBusException:
                self.root.CheckpointDestroy(checkpoint, timeout=5)
                raise
            if not unchanged:
                self.root.CheckpointDestroy(checkpoint, timeout=5)
                return False
        try:
            subprocess.run(
                ["nmcli", "--wait", str(ACTIVATION_WAIT), "connection", "up", "uuid", candidate.uuid,
                 "ifname", self.interface, "ap", candidate.bssid],
                check=True, timeout=ACTIVATION_WAIT + 3,
            )
            active = self.current()
            if not active or active.key != candidate.key:
                raise RuntimeError("NetworkManager activated a different access point")
            if not self.gateway_reachable():
                raise RuntimeError("the new Wi-Fi IPv4 gateway did not respond")
            self.root.CheckpointDestroy(checkpoint, timeout=5)
        except Exception:
            try:
                results = self.root.CheckpointRollback(checkpoint, timeout=5)
                logging.warning("NetworkManager rollback result %s", dict(results))
            except dbus.DBusException:
                logging.exception("Immediate rollback failed. The checkpoint has an automatic timeout")
            raise
        return True


class GatewayProbe:
    def __init__(self):
        self.link = None
        self.pending = None
        self.worked = False
        self.bad_samples = 0
        self.started_during_scan = False

    def check(self, manager, current, *, scanning):
        link = current.key if current else None
        if link != self.link:
            if self.pending:
                self.pending.kill()
                self.pending.communicate()
            self.link = link
            self.pending = None
            self.worked = False
            self.bad_samples = 0
        if link is None:
            return False

        if self.pending:
            status = self.pending.poll()
            if status is None:
                return self.bad_samples >= PROBE_BAD_SAMPLES
            output, _ = self.pending.communicate()
            self.pending = None
            latency = PING_LATENCY.search(output)
            slow = latency and float(latency[1]) >= PROBE_SLOW_MS
            scan_interference = self.started_during_scan or scanning
            if status == 0:
                self.worked = True
            if self.worked and (status == 1 or (status == 0 and slow)) and not scan_interference:
                self.bad_samples += 1
            elif not scan_interference or (status == 0 and not slow):
                self.bad_samples = 0

        self.started_during_scan = scanning
        self.pending = manager.probe_gateway()
        return self.bad_samples >= PROBE_BAD_SAMPLES


class RoamingPolicy:
    def __init__(self):
        self.previous = None
        self.weak_samples = 0
        self.weak_since = 0
        self.scan_requested_at = -float("inf")
        self.scan_before_request = None
        self.background_scan = False
        self.probe = GatewayProbe()
        self.gateway_degraded = False
        self.switch_after = 0
        self.urgent_switch_after = 0
        self.retry_after = 0
        self.failed_until = {}
        self.recovery_from = None
        self.recovery_since = 0
        self.recovery_stage = None
        self.stage_since = 0

    def scan_completed(self, manager, now):
        if self.scan_before_request is None:
            return False

        elapsed = now - self.scan_requested_at
        if manager.last_scan() > self.scan_before_request:
            self.scan_before_request = None
            log = logging.debug if self.background_scan else logging.info
            log("Wi-Fi scan completion observed after %.1fs", elapsed)
            return True
        if elapsed >= SCAN_TIMEOUT:
            self.scan_before_request = None
            log = logging.debug if self.background_scan else logging.warning
            log("Wi-Fi scan has no updated result after %.1fs", elapsed)
        return False

    def request_scan(self, manager, now, interval, reason, *, background=False):
        if self.scan_before_request is None and now - self.scan_requested_at >= interval:
            self.scan_requested_at = now
            self.scan_before_request = manager.request_scan()
            self.background_scan = background
            log = logging.debug if background else logging.info
            log("Requested Wi-Fi scan for %s (retry interval %ds)", reason, interval)

    def recover(self, manager, now):
        previous = self.recovery_from
        if not previous or now - self.recovery_since >= RECOVERY_WINDOW:
            return
        stage = manager.recovery_stage(previous.uuid)
        if stage != self.recovery_stage:
            self.recovery_stage = stage
            self.stage_since = now
        if stage is None or now < self.retry_after:
            return

        state, _ = stage
        candidate = choose(previous, manager.candidates(), self.failed_until, require_signal_gain=False)
        if not candidate:
            if state in (DISCONNECTED, ACTIVATED):
                self.request_scan(manager, now, DEGRADED_SCAN_INTERVAL, "recovery after losing " + previous.ssid)
            return
        if state == DISCONNECTED:
            return
        grace, description = RECOVERY_STAGES[state]
        if now - self.stage_since < grace or manager.recovery_stage(previous.uuid) != stage:
            return

        logging.info("Recovering Wi-Fi after %.1fs offline: %s is %s; trying %s %s at %d/100",
                     now - self.recovery_since, previous.ssid, description, candidate.ssid,
                     candidate.bssid, candidate.strength)
        self.switch_to(manager, candidate, expected_recovery=(previous.uuid, stage))

    def check(self, manager, now):
        current = manager.current(live_signal=True)
        scan_finished = self.scan_completed(manager, now)
        monitored = current and current.ssid.encode() in manager.networks and manager.automatic_enabled()
        scan_grace = ((scan_finished or self.scan_before_request is not None)
                      and now - self.scan_requested_at <= SCAN_PROBE_GRACE)
        degraded = self.probe.check(manager, current if monitored else None, scanning=scan_grace)
        if degraded != self.gateway_degraded:
            logging.info("Wi-Fi gateway probes %s", "show loss or high latency" if degraded else "recovered or reset")
            self.gateway_degraded = degraded
        previous = self.previous
        self.previous = current
        self.failed_until = {
            bssid: until for bssid, until in self.failed_until.items() if until > now
        }
        if not current:
            if previous and previous.ssid.encode() in manager.networks:
                self.recovery_from = previous
                self.recovery_since = now
                self.recovery_stage = None
                logging.info("Lost Wi-Fi %s; monitoring automatic reconnection", previous.ssid)
            self.weak_samples = 0
            self.recover(manager, now)
            return

        self.recovery_from = None
        if not previous or current.key != previous.key:
            logging.info("Active Wi-Fi %s %s at %d/100", current.ssid, current.bssid, current.strength)
            self.weak_samples = 0
        if not monitored:
            return
        weak = current.strength <= WEAK
        if not weak and not degraded:
            if self.weak_samples:
                logging.info("Wi-Fi %s recovered to %d/100", current.ssid, current.strength)
            self.weak_samples = 0
            self.request_scan(manager, now, BACKGROUND_SCAN_INTERVAL, "saved network discovery", background=True)
            return

        if not self.weak_samples:
            self.weak_since = now
        self.weak_samples += 1
        if self.weak_samples <= WEAK_SAMPLES:
            logging.info("Degraded Wi-Fi %s %s at %d/100 (%d/%d samples)",
                         current.ssid, current.bssid, current.strength, self.weak_samples, WEAK_SAMPLES)
        urgent = degraded or current.strength <= CRITICAL
        cooldown_until = self.urgent_switch_after if urgent else self.switch_after
        if now < max(cooldown_until, self.retry_after) or (not urgent and self.weak_samples < WEAK_SAMPLES):
            return

        candidates = list(manager.candidates())
        if not choose(current, candidates, self.failed_until, require_signal_gain=not degraded):
            if scan_finished:
                alternatives = ", ".join(
                    f"{ap.ssid} {ap.bssid} {ap.strength}/100"
                    + (" (recent failure)" if ap.bssid in self.failed_until else "")
                    for ap in sorted(candidates, key=lambda ap: ap.strength, reverse=True)
                    if ap.ssid != current.ssid
                )
                logging.info("Keeping %s at %d/100. No eligible alternative. Recent alternatives: %s",
                             current.ssid, current.strength, alternatives or "none")
            else:
                self.request_scan(manager, now, DEGRADED_SCAN_INTERVAL, f"{current.ssid} at {current.strength}/100")
            return

        refreshed = manager.current(live_signal=True)
        if (not refreshed or refreshed.key != current.key or not manager.automatic_enabled()
                or (not degraded and refreshed.strength > WEAK)):
            logging.info("Active Wi-Fi changed or recovered before the switch. Skipping switch")
            self.weak_samples = 0
            return
        if not degraded and refreshed.strength > CRITICAL and self.weak_samples < WEAK_SAMPLES:
            return

        candidate = choose(refreshed, candidates, self.failed_until, require_signal_gain=not degraded)
        if not candidate:
            return

        logging.info("Switching from %s at %d/100 to %s %s at %d/100 (%s, weak for %.1fs)",
                     refreshed.ssid, refreshed.strength, candidate.ssid, candidate.bssid, candidate.strength,
                     "gateway loss or high latency" if degraded else "weak signal",
                     now - self.weak_since)
        self.weak_samples = 0
        self.switch_to(manager, candidate)

    def switch_to(self, manager, candidate, *, expected_recovery=None):
        switch_started = time.monotonic()
        try:
            if not manager.switch(candidate, expected_recovery=expected_recovery):
                logging.info("Wi-Fi reconnection changed before fallback; keeping NetworkManager's choice")
                return
        except (dbus.DBusException, OSError, subprocess.SubprocessError, RuntimeError):
            failed_at = time.monotonic()
            self.failed_until[candidate.bssid] = failed_at + FAILURE_COOLDOWN
            self.retry_after = failed_at + RETRY_DELAY
            logging.exception("Switch to %s %s failed. Skipping this access point for %d seconds",
                              candidate.ssid, candidate.bssid, FAILURE_COOLDOWN)
        else:
            finished = time.monotonic()
            self.switch_after = finished + SWITCH_COOLDOWN
            self.urgent_switch_after = finished + URGENT_SWITCH_COOLDOWN
            logging.info("Switched to %s %s and verified Wi-Fi IPv4 gateway reachability in %.1fs",
                         candidate.ssid, candidate.bssid, finished - switch_started)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--interface", default="wlP7p1s0")
    parser.add_argument("--ssid", action="append", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    if not args.apply:
        manager = NetworkManager(args.interface, args.ssid)
        current = manager.current()
        candidates = sorted(manager.candidates(), key=lambda ap: ap.strength, reverse=True)
        print("Current:", current)
        print("Recently seen saved access points:", candidates)
        print("Eligible with weak current link:", choose(current, candidates)
              if current and current.ssid.encode() in manager.networks and current.strength <= WEAK else None)
        return

    policy = RoamingPolicy()
    logging.info("Monitoring %s every %ds. Check alternatives after %d samples at or below %d/100 "
                 "or one at or below %d/100. Candidate minimum %d/100 and advantage %d points",
                 args.interface, PERIOD, WEAK_SAMPLES, WEAK, CRITICAL, MINIMUM, ADVANTAGE)
    logging.info("Wi-Fi scans every %ds while healthy, every %ds while degraded; "
                 "gateway probes trigger after %d consecutive failures or replies at least %dms",
                 BACKGROUND_SCAN_INTERVAL, DEGRADED_SCAN_INTERVAL, PROBE_BAD_SAMPLES, PROBE_SLOW_MS)
    logging.info("Wi-Fi outage recovery enabled: retry on a stronger saved network after %.0fs waiting for credentials",
                 RECOVERY_STAGES[NEED_AUTH][0])
    while True:
        try:
            manager = NetworkManager(args.interface, args.ssid)
            policy.check(manager, time.monotonic())
        except (dbus.DBusException, OSError, subprocess.SubprocessError, RuntimeError):
            policy.weak_samples = 0
            logging.exception("Wi-Fi policy could not complete this check")
        time.sleep(PERIOD)


if __name__ == "__main__":
    main()
