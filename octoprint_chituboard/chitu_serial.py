# coding=utf-8
"""Serial port for ChiTu firmware that holds back the end of its M4000 reply.

ChiTu firmware V4.3.13_LCDC (Elegoo Mars 2 Pro) answers M4000 at once with

    ok B:0/0 X:0.000 Y:0.000 Z:61.000 F:256/256 D:0/0/1

but sends the closing "ok\\r\\n" of that line about 14 s later. OctoPrint reads whole lines and
waits for each reply before sending the next command, so every status poll held the serial
line for 14 s, and a button press on the Control tab waited behind it.

The firmware answers other commands immediately in the meantime, each with a numbered
"ok N:<n>" (G1, G90, G91, M27) or "ok C: ..." (M114). A bare "ok" line is only ever that late
end of an M4000 reply.

This wrapper ends an M4000 line as soon as its D: field is complete and then drops one later
bare "ok" for every line it ended early. Firmware that sends the reply as one line never
matches, so nothing changes for it.
"""

import logging
import os
import re
import sys
import time

import serial

try:
	from octoprint.util.comm import BufferedReadlineWrapper
except ImportError:  # OctoPrint without the buffered reader: keep OctoPrint's own serial port
	BufferedReadlineWrapper = None

# The part the firmware sends at once: ends after the D:<current>/<total>/<paused> field.
M4000_DATA = re.compile(rb"^ok B:[^\r\n]*\bD:\d+/\d+/\d+ $")
# A held-back "ok" older than this is forgotten rather than matched to a later bare "ok".
LATE_OK_MAX_AGE = 60.0

_logger = logging.getLogger("octoprint.plugins.chituboard.serial")


if BufferedReadlineWrapper is not None:

	class M4000ReadlineWrapper(BufferedReadlineWrapper):
		def __init__(self, obj):
			BufferedReadlineWrapper.__init__(self, obj)
			# wrapt proxies keep attributes named _self_* on the proxy itself
			self._self_late_oks = []

		def readline(self, terminator=serial.LF):
			while True:
				line = self._readline_or_m4000(terminator)
				if line.strip() == b"ok" and self._take_late_ok():
					continue  # the held-back end of an M4000 reply already passed on
				return line

		def _take_late_ok(self):
			now = time.monotonic()
			self._self_late_oks = [t for t in self._self_late_oks if now - t < LATE_OK_MAX_AGE]
			if self._self_late_oks:
				self._self_late_oks.pop(0)
				return True
			return False

		def _readline_or_m4000(self, terminator):
			# BufferedReadlineWrapper.readline, plus: an M4000 reply counts as complete as soon
			# as its data is in, ended with the "ok" the firmware would have sent.
			termlen = len(terminator)
			timeout = serial.Timeout(self._timeout)

			while not timeout.expired():
				self._buffered += self.read(self.in_waiting)

				termpos = self._buffered.find(terminator)
				if termpos >= 0:
					line = self._buffered[: termpos + termlen]
					del self._buffered[: termpos + termlen]
					return bytes(line)

				if M4000_DATA.match(self._buffered):
					line = bytes(self._buffered) + b"ok\r\n"
					del self._buffered[:]
					self._self_late_oks.append(time.monotonic())
					return line

				if timeout.expired():
					break

				c = self.read(1)
				if not c:
					break
				self._buffered += c

			return b""


def open_serial(port, baudrate, read_timeout):
	"""Open the port the way OctoPrint's default serial factory does and wrap it.

	Returns None (OctoPrint then uses its own factory) when the wrapper isn't available, for
	ports this plugin shouldn't handle, or when opening fails (OctoPrint then reports it)."""
	if BufferedReadlineWrapper is None or port in (None, "AUTO", "VIRTUAL"):
		return None

	from octoprint.settings import settings

	args = {"baudrate": baudrate, "timeout": read_timeout, "write_timeout": 0}
	if settings().getBoolean(["serial", "exclusive"]):
		args["exclusive"] = True

	try:
		serial_obj = serial.Serial(**args)
		serial_obj.port = str(port)

		# OctoPrint's parity workaround for Debian-based systems such as OctoPi (OctoPrint #673)
		use_parity_workaround = settings().get(["serial", "useParityWorkaround"])
		needs_parity_workaround = sys.platform.startswith("linux") and os.path.exists("/etc/debian_version")
		if use_parity_workaround == "always" or (
			needs_parity_workaround and use_parity_workaround == "detect"
		):
			serial_obj.parity = serial.PARITY_ODD
			serial_obj.open()
			serial_obj.close()
			serial_obj.parity = serial.PARITY_NONE

		serial_obj.open()
	except serial.SerialException:
		_logger.info("Could not open %s; leaving it to OctoPrint's own serial port", port)
		return None

	try:
		from octoprint.util.platform import set_close_exec

		if hasattr(serial_obj, "fd"):
			set_close_exec(serial_obj.fd)
	except ImportError:
		pass

	if settings().getBoolean(["serial", "lowLatency"]) and hasattr(serial_obj, "set_low_latency_mode"):
		try:
			serial_obj.set_low_latency_mode(True)
		except Exception:
			_logger.exception("Could not set low latency mode on the serial port, continuing without")

	_logger.info("Serial port %s opened with the M4000 reply fix", port)
	return M4000ReadlineWrapper(serial_obj)
