"""Camera-only OpenSync sequences for calibration over the upstream SCPI transport."""

import csv
import math
import time

from .validation import ProjectError


class OpenSyncAdapter:
    def __init__(self, wiring, catalog, serial_factory):
        self.wiring = wiring
        self.devices = {device["id"]: device for device in catalog["devices"]}
        self.serial_factory = serial_factory
        self.port = None
        self.identified = False
        self.quiescent = {"IDLE", "ABORTED"}
        self.owns_sequence = False

    def command(self, command):
        self.port.write((command + ";:SYST:ERR?\r\n").encode("ascii"))
        raw = self.port.readline().decode("ascii").strip()
        # libscpi separates a query reply and its error queue reply with a semicolon.
        reply, sep, error = raw.rpartition(";")
        if not sep:
            if command.endswith("?"):
                reply = raw
                error = self.port.readline().decode("ascii").strip()
            else:
                error = raw
        fields = next(csv.reader([error]), [])
        if not fields or fields[0].strip() not in ("0", "+0"):
            raise RuntimeError(f"OpenSync rejected {command} or did not acknowledge it: {error or 'timeout'}")
        return reply.strip()

    def open(self, assignment):
        device = self.devices.get(assignment["deviceId"])
        if not device:
            raise RuntimeError("Assign an OpenSync device to this project.")
        self.assignment = assignment
        self.port = self.serial_factory(device["port"], baudrate=19200, timeout=.75, write_timeout=.75)
        identity = self.command("*IDN?")
        if "opensync" not in identity.lower() or identity != self.wiring["syncIdentity"]:
            raise RuntimeError("The connected OpenSync identity differs from the capture-host wiring.")
        self.identified = True
        if self.command(":DEV:STAT?") not in self.quiescent:
            raise RuntimeError("OpenSync must be idle before opening the calibration utility.")
        self.firmware = self.command(":SYST:FIRM:VERS?")
        self.command_version = self.command(":SYST:COMM:VERS?")

    def commands(self):
        # Current upstream firmware omits *TRG. Capability is tied to two connected
        # device readbacks and an explicitly qualified firmware build; never probe by firing.
        builds = self.wiring.get("softwareTriggerBuilds", [])
        return {"*TRG"} if [self.firmware, self.command_version] in builds else set()

    def rate_limits(self):
        spacing = max(self.wiring["pulseWidthUs"], self.wiring["maxFrameSkewUs"])
        return .001, min(100.0, 500000.0 / spacing)

    def prepare_camera_triggers(self, cameras, mode, rate):
        if self.command(":DEV:STAT?") not in self.quiescent:
            raise RuntimeError("OpenSync did not confirm idle before calibration programming.")
        assignments = self.assignment["outputs"]
        functions = {"camera-" + camera["slot"][3:] for camera in cameras}
        active = {self.wiring["cameras"][camera["serial"]]["output"] for camera in cameras}
        if any(channel > len(assignments) or assignments[channel - 1] not in functions for channel in active):
            raise ProjectError("A wired calibration output is not assigned to a participating camera.")
        if len(assignments) > 8:
            raise ProjectError("This OpenSync adapter supports eight physical outputs.")

        # Disable T0 first and clear every output, including any experiment lamp channels.
        self.owns_sequence = True
        self.command(":PULS0:STAT OFF")
        for channel in range(1, 9):
            self.command(f":PULS{channel}:STAT OFF")
        for channel in [0, *sorted(active)]:
            self.command(f":PULS{channel}:RES")
        width = self.wiring["pulseWidthUs"]
        # Each accepted external event occupies a T0 period. Separate consecutive
        # output edges by more than the camera timestamp verification envelope.
        minimum_period = max(100.0, width + 10.0, 2 * self.wiring["maxFrameSkewUs"] + 1)
        period_us = 1000000 / rate if mode == "timed" else minimum_period
        if width >= period_us:
            raise ProjectError("The camera trigger width must fit inside a timed period.")
        self.command(":PULS0:DIV 250")
        self.command(f":PULS0:PER {period_us:.6f}US")
        self.command(":PULS0:BCO 0")
        self.command(":PULS0:PCO 1")
        self.command(":PULS0:OCO 0")
        self.command(":PULS0:GAT:MOD DIS")
        self.command(":PULS0:TRIG:MOD " + ("TRIG" if mode == "triggered" else "DIS"))
        self.command(":PULS0:TRIG:EDG RIS")
        for channel in sorted(active):
            prefix = f":PULS{channel}:"
            self.command(prefix + "SYNC T0")
            self.command(prefix + "DIV 1")
            self.command(prefix + "OUTP:LEV " + self.wiring["outputLevel"])
            self.command(prefix + f"BUF ON,{width}US,OFF,1US")
            self.command(prefix + "STAT ON")
        self.command(":PULS0:STAT ON")
        for channel in range(1, 9):
            if self.command(f":PULS{channel}:STAT?") != str(int(channel in active)):
                raise RuntimeError(f"OpenSync output {channel} failed calibration readback.")
        if not math.isclose(float(self.command(":PULS0:PER?")), period_us / 1000000, abs_tol=.000001):
            raise RuntimeError("OpenSync period readback differs from the requested rate.")

    def start(self):
        self.command(":DEV:START")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            status = self.command(":DEV:STAT?")
            if status == "RUNNING":
                self.next_status = time.monotonic() + .5
                return
            if status not in ("ARMING", "IDLE"):
                raise RuntimeError(f"OpenSync could not start calibration: {status}")
            time.sleep(.015)
        raise RuntimeError("OpenSync did not confirm that the sequence started.")

    def trigger(self):
        if "*TRG" not in self.commands():
            raise RuntimeError("The connected OpenSync build has no qualified *TRG command.")
        self.command("*TRG")

    def check_running(self):
        if time.monotonic() >= self.next_status:
            self.next_status = time.monotonic() + .5
            status = self.command(":DEV:STAT?")
            if status != "RUNNING":
                raise RuntimeError(f"OpenSync acquisition reported {status}.")

    def stop_and_verify(self):
        if not self.identified or not self.owns_sequence:
            return
        status = self.command(":DEV:STAT?")
        if status not in self.quiescent:
            try:
                self.command(":DEV:STOP")
            except RuntimeError:
                if self.command(":DEV:STAT?") not in self.quiescent:
                    raise
        deadline = time.monotonic() + 4
        while self.command(":DEV:STAT?") not in self.quiescent:
            if time.monotonic() >= deadline:
                raise RuntimeError("OpenSync did not confirm that acquisition stopped.")
            time.sleep(.025)
        self.command(":PULS0:STAT OFF")
        if self.command(":PULS0:STAT?") != "0":
            raise RuntimeError("OpenSync did not confirm that its calibration clock was disabled.")
        self.owns_sequence = False

    def close(self):
        if self.port is not None:
            self.port.close()
            self.port = None
