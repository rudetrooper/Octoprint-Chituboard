
#!/usr/bin/python
# coding=utf-8


import os, sys
import logging
import re
import flask

# ~ from .chitu_comm import chitu_comm
# ~ from .flash_drive_emu import flash_drive_emu
from .sla_analyser import sla_AnalysisQueue
# ~ from .sla_estimator import SLAPrintTimeEstimator
from .sla_printer import Sla_printer, gcode_modifier
from .sla_ui import *

import octoprint.plugin
import octoprint.util

from octoprint.settings import settings, default_settings

import octoprint.filemanager
import octoprint.filemanager.util
from octoprint.util import dict_merge
from octoprint.filemanager import ContentTypeMapping
from octoprint.printer.estimation import PrintTimeEstimator
from octoprint.events import eventManager, Events

regex_float_pattern = r"[-+]?[0-9]*\.?[0-9]+"
regex_positive_float_pattern = r"[+]?[0-9]*\.?[0-9]+"
regex_int_pattern = r"\d+"
REGEX_XYZ0 = re.compile(r"(?P<axis>[XYZ])(?=[XYZ]|\s|$)")
REGEX_XYZE0 = re.compile(r"(?P<axis>[XYZE])(?=[XYZE]|\s|$)")
parse_m4000 = re.compile(r'B:(\d+)\/(\d+)')
regex_sdPrintingByte = re.compile(r"(?P<current>[0-9]+)/(?P<total>[0-9]+)")

class Chituboard(   octoprint.plugin.SettingsPlugin,
					octoprint.plugin.SimpleApiPlugin,
					octoprint.plugin.ProgressPlugin,
					octoprint.plugin.AssetPlugin,
					octoprint.plugin.TemplatePlugin,
					octoprint.plugin.WizardPlugin,
					octoprint.plugin.StartupPlugin,
					octoprint.plugin.EventHandlerPlugin,
					octoprint.plugin.ShutdownPlugin
					):

	firmware_version = "V4.13" # firmware version on my printer
	finished_print = None
	# Pause tracking from the M4000 D: field (see _rewrite_m4000_response)
	_last_d = None  # (current byte, paused flag) of the latest M4000 reply
	_pause_watch = None  # while pausing: {"running_at": byte or None, "resends": n}
	PAUSE_RESENDS_MAX = 3
	
	def __init__(self, **kwargs):
		super(Chituboard, self).__init__(**kwargs)
		self._initialized = False
		self.gcode_modifier = gcode_modifier()
		self._logged_replacement = {}
		self._logger = logging.getLogger("octoprint.plugins.Chituboard")
		# ~ self._conn_settings = {
		# ~ 'baudrate': 115200,
		# ~ 'additionalPorts': '/dev/ttyS0',
		# ~ 'firmwareDetection': False,				# do not try to auto detect firmware
		# ~ 'disconnectOnErrors': False,			# Firmware doesn't send proper errors
		# ~ 'sdAlwaysAvailable': True,				# Internal SD card available since USB gadget mode enabled
		# ~ 'neverSendChecksum': True,				# Chitu protocol does not use command checksums
		# ~ 'exclusive': True,						# firmware has slow communication rate so need exclusive serial access
		# ~ 'helloCommand': 'M4002',	# FF hello command and set communication to USB
		# ~ 'abortHeatupOnCancel': False	# prevent sending of M108 command which doesn't work
		# ~ }
		
		#default_settings["serial"] = dict_merge(default_settings["serial"], self._conn_settings)
		
	#def _initialize(self):
	#	if self._initialized == True:
	#		return
	#	self._logger.info("Plugin active, working around broken 'CBD make it' firmware")
	#	self._logger.info("get settings: %s"% self._settings.get(["allowedExten"]))

		self._initialized = True


	##############################################
	#		 allowed file extesions part		#
	##############################################
	
	@property
	def allowed(self):
		if self._settings is None:
			#self._logger.info("settings is none: %s " % self._settings.get(["allowedExten"]))
			return str("cbddlp, photon, ctb, fdg, pws, pw0, pwms, pwmx")
		else:
			#self._logger.info("add Extensions: %s " % self._settings.get(["allowedExten"]))
			return str(self._settings.get(["allowedExten"]))
	

	def get_extension_tree(self, *args, **kwargs):
		self._logger.debug("add Extensions: %s " % self.allowed)
		return dict(machinecode=dict(sla_bin=ContentTypeMapping(self.allowed.replace(" ", "").split(","), "application/octet-stream")))


	##############################################
	#			   change ui					#
	##############################################

	def get_template_configs(self):
		# Todo: create modelviewer similar to octoprint Gcode viewer.
		# No replacement Control tab: a copy of OctoPrint's breaks with each OctoPrint release (1.11
		# moved the webcam into the Classic Webcam plugin, and the copy's webcam bindings stopped
		# the whole tab from binding). static/css/chituboard.css hides what resin printers lack.
		return []
				# ~ dict(type="settings", template="chituboard_settings.jinja2", custom_bindings=False)]
				# ~ dict(type="tab", name="Modelview", template="Modeleditor.jinja2" , custom_bindings=False)

	def is_template_autoescaped(self):
		# The plugin's templates put no variables into HTML, so autoescaping changes nothing for
		# them. Opting in silences OctoPrint's warning (1.11+); 1.13 enforces it for all plugins.
		return True

	##############################################
	#			   js assets                     #
	##############################################
	
	def get_assets(self):
		return dict(js=["js/chituboard.js"], css=["css/chituboard.css"], less=["less/chituboard.less"])
		
	##############################################
	#			   Wizard                        #
	##############################################
	def is_wizard_required(self):
		return True
		
	def get_wizard_version(self):
		return 1
	# Todo: save serial settings after wizard finished
	def on_wizard_finish(self, handled):
		
		self._settings.global_set(["serial", "helloCommand"], self._settings.get(["helloCommand"]))
		self._settings.global_set(["serial", "disconnectOnErrors"], False)
		self._settings.global_set(["serial", "firmwareDetection"], False)
		self._settings.global_set(["serial", "sdAlwaysAvailable"], True)
		self._settings.global_set(["serial", "neverSendChecksum"], True)
		self._settings.global_set(["serial", "capabilities", "autoreport_sdstatus"], False)
		self._settings.global_set(["serial", "capabilities", "autoreport_temp"], False)
		self._settings.global_set(["serial", "timeout", "sdStatusAutoreport"], 0)
		self._settings.global_set(["serial", "timeout", "temperatureAutoreport"], 0)
		self._settings.global_set(["serial", "baudrate"], self._settings.get(["defaultBaudRate"]))
		self._settings.global_set(["serial", "exclusive"], True)
		self._settings.global_set(["serial", "unknownCommandsNeedAck"], True)
		self._settings.save(trigger_event=True)
		self._logger.info("Octoprint-Chituboard: load settings from wizard finished ")
		handled = True
		return handled
		
		
	
	##############################################
	#			   SimpleAPI commands            #
	##############################################
	def is_api_protected(self):
		# Require a logged-in user (or API key) for the layer status, explicitly rather than
		# relying on OctoPrint's default (False since 1.11.2, to become True).
		return True

	def on_api_get(self, request):
		# get current layer number and total layer count
		# and convert to string
		result = "-"
		if self._printer._sliced_model_file and self._printer.is_printing():
			
			result = "{}/{}".format(
				self._printer.get_current_layer(),
				self._printer._sliced_model_file.layer_count
			)
		return flask.jsonify(layerString = result)
	
	##############################################
	#              Progress plugin               #
	##############################################
	# update layer number on client side on print progress
	def on_print_progress(self, storage, path, progress):
		if not self._printer.is_printing():
			return
		result = "-"
		if self._printer._sliced_model_file:
			
			result = "{}/{}".format(
				self._printer.get_current_layer(),
				self._printer._sliced_model_file.layer_count
			)
		self._plugin_manager.send_plugin_message("Chituboard",dict(layerString = result))
	
	##############################################
	#              Events plugin                 #
	##############################################	
	
	def register_custom_events(*args, **kwargs):
		return ["layer_change"]

	##############################################
	#			   CLI commands                  #
	##############################################
	def analysis_commands(self,*args, **kwargs):
		import click
		@click.command(name="sla_analysis")
		@click.argument("name", default=None)
		def sla_analysis(name):
			"""
			Analyze files created in chitubox, photon workshop and Lychee.
			Will be used in analysis queue
			"""
			import time, yaml
			from pathlib import Path
			from octoprint.util import monotonic_time
			start_time = monotonic_time()
			from .file_formats.utils import get_file_format
			if os.path.isabs(name):
				file_format = get_file_format(name)
				sliced_model_file = file_format.read(Path(name))
				click.echo("DONE:{}s".format(monotonic_time() - start_time))
				click.echo("RESULTS:")
				result = {
					"filename": sliced_model_file.filename,
					"path": name,
					"bed_size_mm": list(sliced_model_file.bed_size_mm),
					"height_mm": round(sliced_model_file.height_mm, 4),
					"layer_count": sliced_model_file.layer_count,
					"layer_height_mm": round(sliced_model_file.layer_height_mm, 4),
					"resolution": list(sliced_model_file.resolution),
					"print_time_secs": sliced_model_file.print_time_secs,
					"total_time": sliced_model_file.print_time_secs/60,
					"volume": sliced_model_file.volume,
					#"end byte offset by layer": sliced_model_file.end_byte_offset_by_layer,
					"printer name": sliced_model_file.printer_name,
					"printing_area": sliced_model_file.printing_area,
					"dimensions": sliced_model_file.dimensions,
					}
				click.echo(yaml.safe_dump(result,default_flow_style=False, indent=2, allow_unicode=False))
			else:
				click.echo("ERROR: not absolute path, nothing to analyse")
				sys.exit(0)	

		return [sla_analysis]

	##############################################
	#			   Settings					 #
	##############################################

	def get_settings_defaults(self):
		return dict(
			changeSerialDefaults = False,
			allowedExten = 'cbddlp, photon, ctb, fdg, pws, pw0, pwms, pwmx',
			defaultBaudRate = 115200,
			additionalPorts = "/dev/ttyS0",
			layerImgDisplay = False,
			workAsFlashDrive = True, #false printer use separate flash drive
			chitu_comm = False,
			photonFileEditor = False,
			useHeater = False,
			heaterTemp = 30,# C
			heaterTime = 20,#min
			resinGauge = False,
			tempSensorPrinter = None,#1wire/ntc
			tempSensorBed = None,#1wire/ntc
			helloCommand = "M4002",
			terminalFilterAdded = False,  # the M4000 terminal filter was offered once
			fixDelayedM4000Ok = True,  # chitu_serial: don't wait for the late end of M4000 replies
			pauseCommand = "M25")
			
	def get_settings_version(self):
		return 1
	
	# ~ def on_settings_save(self, data):
		# ~ allowedExten = self.settings(
		# ~ octoprint.plugin.SettingsPlugin.on_settings_save(self, data)
		# ~ allowedExten = 
			
	def on_settings_initialized(self):
		
		# ~ self._settings.global_set(["serial", "exclusive"], True)
		# ~ self._settings.global_set(["serial", "unknownCommandsNeedAck"], True)
		self._add_terminal_filter()
		self._logger.info("Octoprint-Chituboard: load settings finished")

	TERMINAL_FILTER = dict(
		name="Suppress ChiTu status messages (M4000)",
		regex=r"(Send: (N\d+\s+)?M4000)|(Recv:\s+ok B:\d+/\d+)",
	)

	def _add_terminal_filter(self):
		"""The plugin polls with M4000 instead of M105, which OctoPrint's temperature filter doesn't
		match. Offer a filter for it in the Terminal tab (added once; users can remove it)."""
		if self._settings.get_boolean(["terminalFilterAdded"]):
			return
		filters = self._settings.global_get(["terminalFilters"]) or []
		if not any(f.get("name") == self.TERMINAL_FILTER["name"] for f in filters):
			self._settings.global_set(["terminalFilters"], filters + [dict(self.TERMINAL_FILTER)])
		self._settings.set_boolean(["terminalFilterAdded"], True)
		self._settings.save()
		

	def on_after_startup(self):
		self._logger.info("Octoprint-Chituboard plugin startup")
		#self._initialize()

	##############################################
	#			   UDP Upload				   #
	##############################################
	# use code from https://github.com/MarcoAntonini/chitubox-file-receiver/blob/master/chitubox-file-receiver.py
	# commented out since chituboxes method of sending files
	# to printer over udp is hacky and unsafe
		#if self._settings.get(["chitu_comm"]):
			#TODO: check if we can write to watched folder
			#self.Chitu_comm = chitu_comm(self)
			#self.Chitu_comm.start_listen_reqest()
			#self._logger.info("chitubox udp reciver enabeled")


		#more at octoprint/settings.py
	#def on_shutdown(self):
		#self.Chitu_comm.shutdownService()

	##############################################
	#			   File analysis				#
	##############################################
	def get_sla_analysis_factory(*args, **kwargs):
		return dict(sla_bin=sla_AnalysisQueue)


	##############################################
	#			   Printerfactory			   #
	##############################################
	def get_sla_printer_factory(self,components):
		"""
		Replace octoprint standard.py with new version
		"""
		self.sla_printer = Sla_printer(components["file_manager"],components["analysis_queue"],components["printer_profile_manager"])
		return self.sla_printer
		
			
	##############################################
	#			   Gcode modifiers			  #
	##############################################
	# Used alot of code from Foosel Octoprint to make integration into Octoprint easier.
	REGEX_XYZ0 = re.compile(r"(?P<axis>[XYZ])(?=[XYZ]|\s|$)")
	REGEX_XYZE0 = re.compile(r"(?P<axis>[XYZE])(?=[XYZE]|\s|$)")
	fix_M114 = re.compile(r"C: ")
	parse_m4000 = re.compile(r'B:(\d+)\/(\d+)')
	regex_sdPrintingByte = re.compile(r"(?P<current>[0-9]+)/(?P<total>[0-9]+)")
	"""Regex matching SD printing status reports.
		Groups will be as follows:
		* ``current``: current byte position in file being printed
		* ``total``: total size of file being printed
	"""
	regex_float_pattern = r"[-+]?[0-9]*\.?[0-9]+"
	regex_positive_float_pattern = r"[+]?[0-9]*\.?[0-9]+"
	regex_int_pattern = r"\d+"
	parse_M4000 = {
		"floatB": re.compile(r"(^|[^A-Za-z])[Bb]:\s*(?P<actual>%s)(\s*\/?\s*(?P<target>%s))" %
						 (regex_float_pattern, regex_float_pattern)),
		"floatD": re.compile(r"(^|[^A-Za-z])[Dd]:\s*(?P<current>%s)(\s*\/?\s*(?P<total>%s))(\s*\/?\s*(?P<pause>%s))" %
						 (regex_float_pattern, regex_float_pattern, regex_int_pattern)),
		"floatE": re.compile(r"(^|[^A-Za-z])[Ee](?P<value>%s)" % regex_float_pattern),
		"floatX": re.compile(r"(^|[^A-Za-z])[Xx]:(?P<value>%s)" % regex_float_pattern),
		"floatY": re.compile(r"(^|[^A-Za-z])[Yy]:(?P<value>%s)" % regex_float_pattern),
		"floatZ": re.compile(r"(^|[^A-Za-z])[Zz]:(?P<value>%s)" % regex_float_pattern),
		"intN": re.compile(r"(^|[^A-Za-z])[Nn](?P<value>%s)" % regex_int_pattern),
		"intS": re.compile(r"(^|[^A-Za-z])[Ss](?P<value>%s)" % regex_int_pattern),
		"intT": re.compile(r"(^|[^A-Za-z])[Tt](?P<value>%s)" % regex_int_pattern),
		}
	"""Regexes for parsing M4000 parameters. Due to inconsistencies between printers"""
		
	def get_serial_factory(self, comm_instance, port, baudrate, read_timeout, *args, **kwargs):
		"""Serial port that doesn't wait ~14 s for the end of each M4000 reply (chitu_serial)."""
		if not self._settings.get_boolean(["fixDelayedM4000Ok"]):
			return None
		from .chitu_serial import open_serial
		return open_serial(port, baudrate, read_timeout)

	def get_gcode_receive_modifier(self, comm_instance, line, *args, **kwargs):
		line = self._rewrite_wait_to_busy(line)
		line = self._rewrite_sd_status_while_paused(line)
		line = self._rewrite_identifier(line)
		line, end_msg = self._rewrite_print_finished(line)
		line = self._rewrite_start(line)
		line = self._rewrite_m4000_response(line)
		line = self._rewrite_m114_response(line)
		line = self._rewrite_error(line)
		if end_msg == True:
			try:
				# for some reason the printer doesn't properly 
				self._printer._comm._changeState(self._printer._comm.STATE_OPERATIONAL)
				self._printer._comm._currentFile = None
			except Exception:
				self._logger.exception("Error while changing state")
		return line
	
	def _rewrite_sd_status_while_paused(self, line):
		"""While OctoPrint has the print pausing or paused, keep M27's "SD printing byte" reports
		away from OctoPrint: when the position moves on (the printer lifting, resuming or stopping)
		OctoPrint takes it for a print started on the printer and logs a new print job. The pause
		flag in the M4000 reply decides about resumed and stopped instead."""
		if "SD printing byte" in line and (self._printer.is_pausing() or self._printer.is_paused()):
			return "echo:paused, printer position " + line.split("byte", 1)[1].strip()
		return line

	def _rewrite_m4000_response(self,line):
		"""
		convert M4000 response to M105 report temp response
		needed for octoprint comm layer _monitor loop
		"""
		rewritten = None
		matchB = self.parse_M4000["floatB"].search(line)
		matchD = self.parse_M4000["floatD"].search(line)
		matchX = self.parse_M4000["floatX"].search(line)
		matchY = self.parse_M4000["floatY"].search(line)
		matchZ = self.parse_M4000["floatZ"].search(line)
		
		if matchB:
			try:
				#print(matchB.group(0), matchB.group('actual'))
				actual = matchB.group('actual')
				target = matchB.group('target')
			except Exception as inst:
				self._logger.info("Error parsing M400 response: %s %s", type(inst), inst)
			else:
				rewritten = line.replace(matchB.group(0), " T:0 /0 B:{} /{}\r\n".format(actual,target))
		if matchD:
			rewritten = self._follow_pause_flag(matchD, matchX, matchY, matchZ) or rewritten

		if rewritten:
			return rewritten

		return line
		# ~ if "B:0/0" in line:
			# ~ m = parse_m4000.search(line)
			# ~ # rewritten = line.replace("B:0/0", "T:0 /0 B:{} /{}" % (m.group(1), m.group(2)))
			# ~ rewritten = line.replace("ok B:0/0", "T:21.21 /0.0 B:20.32 /0.0")
			# ~ rewritten = "T:21.21 /0.0 B:20.32 /0.0"
			# ~ self._log_to_terminal(rewritten)
			# ~ # self._log_replacement("temperature poll",line, rewritten, only_once=True)
			# ~ return rewritten
		# ~ else:
			# ~ return line

	def _follow_pause_flag(self, matchD, matchX, matchY, matchZ):
		"""Follow the printer's pause state from the M4000 D:<byte>/<total>/<paused> field.

		Seen on an Elegoo Mars 2 Pro: the flag is 0 while printing and while the plate moves down
		at the start of a print; 1 while paused, and still 1 during the move down after a resume
		until the next layer starts. The firmware pauses at the end of a layer. An M25 sent during
		that move down after a resume may be dropped.

		Only acted on while OctoPrint has the print pausing or paused, since a flag of 1 can also
		be that move down (a pause on the touchscreen during printing isn't detected).
		Returns a replacement line for the reply, or None."""
		try:
			current = int(matchD.group("current"))
			total = int(matchD.group("total"))
			paused = int(matchD.group("pause"))
		except Exception as inst:
			self._logger.info("Error parsing M4000 response: %s %s", type(inst), inst)
			return None

		previous, self._last_d = self._last_d, (current, paused)
		if not self._printer.is_pausing():
			self._pause_watch = None
		if not (self._printer.is_pausing() or self._printer.is_paused()):
			return None

		if total == 0:
			# no print job on the printer any more (stopped on its touchscreen or with M33): end
			# ours as well, or OctoPrint stays paused
			self._logger.info("printer has no print job any more (D:%s/%s/%s), print cancelled", current, total, paused)
			self._printer.on_comm_print_job_cancelled(suppress_script=True)
			self._printer._comm._changeState(self._printer._comm.STATE_OPERATIONAL)
			self._printer.unselect_file()
			self._printer._comm._currentFile = None
			self._log_to_terminal("printer has no print job any more, print cancelled")
			return None

		if self._printer.is_paused():
			if paused == 0:
				# resumed on the printer's touchscreen
				self._printer._comm._changeState(self._printer._comm.STATE_PRINTING)
				self._printer.on_comm_print_job_resumed(suppress_script=True)
				self._logger.info("printer resumed (M4000 pause flag 0)")
				self._log_to_terminal("printer resumed")
			return None

		# Pausing. A flag of 1 only confirms the pause once the printer has been seen running
		# (flag 0) since the pause was requested: right after a resume it is still 1 from the
		# previous pause.
		watch = self._pause_watch
		if watch is None:
			running_before = previous is not None and previous[1] == 0
			watch = self._pause_watch = {"running_at": previous[0] if running_before else None, "resends": 0}

		if paused == 0:
			if watch["running_at"] is None:
				watch["running_at"] = current
			elif current > watch["running_at"]:
				# finished a layer without pausing: the firmware dropped the M25
				watch["running_at"] = current
				if watch["resends"] < self.PAUSE_RESENDS_MAX:
					watch["resends"] += 1
					self._logger.info("printer went on printing (byte %s), sending the pause again (%s)", current, watch["resends"])
					self._log_to_terminal("printer didn't pause, sending M25 again")
					self._printer.commands("M25 I0", force=True,
						tags={"source:plugin", "Plugin:Chituboard", "trigger:chituboard.pause_resend"})
			return None

		if watch["running_at"] is None:
			return None  # flag 1 left over from the move down after a resume

		# printer is now paused (also before the first layer, at byte 0)
		self._printer._comm._record_pause_data = True
		self._printer._comm._changeState(self._printer._comm.STATE_PAUSED)
		self._logger.info("printer paused from parse M4000")
		rewritten = "ok X:{} Y:{} Z:{} E:0.000000".format(
			matchX.group("value"), matchY.group("value"), matchZ.group("value"))
		# A state change: worth a terminal line (the routine poll rewrite isn't).
		self._log_to_terminal(rewritten)
		return rewritten
	def _rewrite_m114_response(self,line):
		"""
		firmware returns incorrectly formatted M114 response
		Firmware response to M114
		ok C: X:0.000000 Y:0.000000 Z:60.000000 E:0.000000
		strip C: from line
		"""
		if "C: X:" in line:
			rewritten = self.fix_M114.sub("", line)
			self._log_to_terminal(rewritten)
			return rewritten
		else:
			return line
		
	def _rewrite_wait_to_busy(self, line):
		# firmware wrongly assumes "wait" to mean "busy", fix that
		# Used Code from Foosel Octoprint-FixCBDFirmware plugin
		if line == "wait" or line.startswith("wait"):
			self._log_replacement("wait", "wait", "echo:busy processing", only_once=True)
			return "echo:busy processing"
		else:
			return line
	
	def _rewrite_start(self, line):
		if line.startswith('ok V'): # proceed hello command # ok V4.2.20.3_LCDM
			# harvest firmware version to generate a proper aswer to M115
			self.firmware_version = line[3:]
			self._log_replacement("start command",line, "ok start", only_once=True)	
			return 'ok start' + line
		return line
		
	def _rewrite_error(self, line):
		"""
		printer provides incorrectly formatted M27 response
		when not printing. Replace message to trigger cancel
		print behavior in comm.py monitoring loop
		'Error:It's not printing now!' -> 'Not SD printing'
		"""
		if "not printing now" in line:
			if self._printer.is_printing() or self._printer.is_finishing():
				self.finished_print = None
				self._log_replacement("Not SD printing", line, "Not SD printing", only_once=True)
				self._printer.unselect_file()
				self._printer._comm._changeState(self._printer._comm.STATE_OPERATIONAL)
				self._printer._comm._currentFile = None
				self._logger.debug("printer now operational")
			return "Not SD printing"
		else:
			return line
		
	def _rewrite_identifier(self, line):
		# change identifier to signal stuff is fixed so that printer safety no longer triggers
		rewritten = None
		if "CBD make it" in line:
			# ~ rewritten = line.replace("CBD make it", "CBD made it, foosel fixed it")
			rewritten = line.replace("CBD make it.", "FIRMWARE_NAME:{} PROTOCOL_VERSION:{} ".format("CBD made it", self.firmware_version))
		elif "ZWLF make it" in line:
			rewritten = line.replace("ZWLF make it", "FIRMWARE_NAME:{} PROTOCOL_VERSION:{} ".format("ZWLF made it", self.firmware_version))

		if rewritten:
			self._log_replacement("identifier", line, rewritten)
			return rewritten
		return line
		
	def _rewrite_end_msg(self,line):
		"""
		Unfortunately Chituboard resin printers don't send a standard "Done printing file"
		message after finishing the print.
		Possible ending messages:
		at the end of  End read
		"""
		if "End read" in line:
			try:
				self._printer._comm._changeState(self._printer._comm.STATE_FINISHING)
				self._printer._comm._currentFile.done = True
				self._printer._comm._currentFile.pos = 0
				self._printer._sliced_model_file = None
				self._printer._comm._callback.on_comm_print_job_done()

			except Exception:
				self._logger.exception("Error while changing state")
			return line + "\r\n Done printing file", True
		else:	
			return line, False
			
	def _rewrite_print_finished(self,line):
		"""
		Unfortunately Chituboard resin printers don't send a standard "Done printing file"
		message after finishing the print.
		Need to manually generate this proper message.
		For some reason passing 'Done printing file' to line doesn't trigger
		- temporary fix: manually trigger file unselect to stop SD polling
		"""
		if "SD printing byte" in line:
			# answer to M27, at least on Marlin, Repetier and Sprinter: "SD printing byte %d/%d"
			match = self.regex_sdPrintingByte.search(line)
			if match:
				try:
					current = int(match.group("current"))
					total = int(match.group("total"))
					self._logger.info(line)
				except Exception:
					self._logger.exception(
						"Error while parsing SD status report"
					)
				else:
					if current == total != 0:
						eventManager().fire(Events.PLUGIN_CHITUBOARD_LAYER_CHANGE)
						if self.finished_print == None:
							self.finished_print = 1
							self._logger.info("finished print = None")
							return line, False
						elif self.finished_print == 1:
							self._logger.info("finished print = 1")
							self._logger.info("Done printing file")
							self._log_replacement("Done printing file", line, "Done printing file", only_once=True)
							line = "Done printing file"
							self.finished_print = None
							return line, True
						elif self.finished_print == 2:
							# ~ self._printer._comm._changeState(self._printer._comm.STATE_OPERATIONAL)
							self._logger.info("printer now operational")
							self._printer.unselect_file()
							self._printer._sliced_model_file = None
							# ~ self._printer._comm._currentFile = None
							self.finished_print == None
							return line, False
						else:
							return line, False
		return line, False
		
	def _log_replacement(self, t, orig, repl, only_once=False):
		# Used Code from Foosel Octoprint-FixCBDFirmware plugin
		if not only_once or not self._logged_replacement.get(t, False):
			self._logger.info("Replacing {} with {}".format(orig, repl))
			self._logged_replacement[t] = True
			if only_once:
				self._logger.info(
					"Further replacements of this kind will be logged at DEBUG level."
				)
			self._log_to_terminal("{} -> {}".format(orig, repl))
		else:
			# Repeats (e.g. the M27 answer on every SD status poll) stay out of the terminal.
			self._logger.debug("Replacing {} with {}".format(orig, repl))
		
	def _log_to_terminal(self, *lines, **kwargs):
		# Used Code from Foosel Octoprint-FixCBDFirmware plugin
		prefix = kwargs.pop("prefix", "Repl:")
		if self._printer:
			self._printer.log_lines(
				*list(map(lambda x: "{} {}".format(prefix, x), lines))
			)

	##############################################
	#			   Plugin Update				#
	##############################################

	def get_update_information(self):
	
		return {
			"chituboard": {
			"displayName": "Chituboard",
			"displayVersion": self._plugin_version,
			"type": "github_release",
			"user": "rudetrooper",
			"repo": "Octoprint-Chituboard",
			"current": self._plugin_version,
			"pip": "https://github.com/rudetrooper/Octoprint-Chituboard/archive/{target_version}.zip",
			}
			}

__plugin_pythoncompat__ = ">=3.7,<4"

def __plugin_load__():
	global __plugin_implementation__
	__plugin_implementation__ = Chituboard()

	global __plugin_hooks__
	__plugin_hooks__ = {
		"octoprint.plugin.softwareupdate.check_config": __plugin_implementation__.get_update_information,
		"octoprint.comm.protocol.gcode.queuing": (__plugin_implementation__.gcode_modifier.get_gcode_queuing_modifier,1),
		"octoprint.filemanager.extension_tree"  : __plugin_implementation__.get_extension_tree,
		"octoprint.filemanager.analysis.factory": __plugin_implementation__.get_sla_analysis_factory,
		"octoprint.printer.factory"			 : (__plugin_implementation__.get_sla_printer_factory,1),
		# ~ "octoprint.comm.protocol.gcode.sending" : __plugin_implementation__.gcode_modifier.get_gcode_send_modifier,
		"octoprint.comm.protocol.gcode.received": (__plugin_implementation__.get_gcode_receive_modifier,1),
		"octoprint.comm.transport.serial.factory": __plugin_implementation__.get_serial_factory,
		"octoprint.cli.commands": __plugin_implementation__.analysis_commands,
		"octoprint.events.register_custom_events": __plugin_implementation__.register_custom_events
		#"octoprint.comm.protocol.gcode.error": handle_error
	}
