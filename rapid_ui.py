"""Onboard switch settings and live travel for the PRO X TKL RAPID."""
from collections import deque
from contextlib import closing
from functools import partial
import threading

from gi.repository import Adw, Gdk, GLib, Graphene, Gtk

import analog_keys
import depots
import devices
import features
import hidpp
import mouse
import perkey
import rapid_profile as storage
from ui import box, button_widget, label, page_header
from worker import Worker

KEY_LABELS = {0x28: 'Enter', 0x2A: '⌫', 0x2C: 'Space', 0xE0: 'Ctrl', 0xE1: 'Shift', 0xE2: 'Alt',
              0xE3: 'Super', 0xE4: 'Ctrl', 0xE5: 'Shift', 0xE6: 'Alt Gr', 0xE7: 'Fn',
              0x32: '#', 0x46: 'PrtSc', 0x47: 'ScrLk', 0x4B: 'PgUp', 0x4E: 'PgDn', 0x64: '< >'}
WASD = {0x1D, 0x23, 0x22, 0x21}
SAMPLES = 120
REST = (None, 0)
LIVE = (.25, .80, .94)
THRESHOLD = (.97, .71, .34)


def _mm(value):
	return f'{value / 10:.1f} mm'


class TravelStream:
	def __init__(self, device, ready, failed, finished):
		self.stop = threading.Event()
		self.latest = REST
		self.thread = threading.Thread(target=self._read, args=(device, ready, failed, finished), daemon=True)

	def _notification(self, index, event):
		if event and event[:2] == (index, 0):
			key, depth = event[2][:2]
			if key in storage.PAIR_IDS and depth <= 40:
				# The firmware reports the furthest switch, not a snapshot of all switches.
				self.latest = (key, depth) if depth else REST

	def _read(self, device, ready, failed, finished):
		try:
			with closing(devices.open_hidpp(device)) as dev:
				dev.software_id = 9
				index = dev.feature_index(storage.ANALOG)
				try:
					dev.call(storage.ANALOG, 3, b'\1')
					GLib.idle_add(ready, self)
					while not self.stop.is_set():
						self._notification(index, dev.next_event(.08))
				finally:
					dev.call(storage.ANALOG, 3, b'\0')
		except (OSError, hidpp.HidppError) as error:
			if not self.stop.is_set():
				GLib.idle_add(failed, self, str(error))
		finally:
			GLib.idle_add(finished, self)


class ActuationPage(Gtk.Box):
	def __init__(self, win, device):
		super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=18, css_classes=['page'])
		self.win, self.device = win, device
		self.worker = Worker()
		self.snapshot = None
		self.keys = []
		self.key_names = {}
		self.selected = set()
		self.changed = {}
		self.new_default = 10
		self.rapid_values = {}
		self.updating_rapid = False
		self.loading = False
		self.selecting = False
		self.closed = False
		self.stream = None
		self.stream_online = False
		self.current = REST
		self.sampling = None
		self.samples = deque([0] * SAMPLES, maxlen=SAMPLES)
		self.bounds = (0, 0, 1, 1)
		self.profile = label('Reading the active onboard profile…', ['muted'], wrap=True)
		self.reload = button_widget('Reload', ['ghost'], self._reload)
		self.save = button_widget('Save to keyboard', ['apply'], self._confirm_save)
		self.append(page_header('Actuation', 'Configure magnetic switches in the active onboard profile.',
		                        self.reload, self.save))
		self.append(self.profile)

		editor = box(Gtk.Orientation.HORIZONTAL, 20, css=['card'])
		keyboard = box(spacing=10, hexpand=True)
		tools = box(Gtk.Orientation.HORIZONTAL, 8)
		tools.append(button_widget('WASD', ['ghost'], lambda: self._select(WASD)))
		tools.append(button_widget('All keys', ['ghost'], lambda: self._select(self.key_names)))
		tools.append(button_widget('Clear selection', ['ghost'], lambda: self._select(set())))
		keyboard.append(tools)
		self.map_area = Gtk.DrawingArea(content_height=208, vexpand=True)
		self.map_area.set_draw_func(self._draw_keys)
		self.map_area.set_tooltip_text('Click a key to select it. Ctrl-click or Shift-click to toggle additional keys.')
		click = Gtk.GestureClick()
		click.connect('pressed', self._click)
		self.map_area.add_controller(click)
		keyboard.append(self.map_area)
		self.selection = label('Default for keys without an individual setting', ['muted'], wrap=True)
		self.live = label('Connecting to the live sensor…', ['muted', 'small'], wrap=True)
		keyboard.append(self.selection)
		keyboard.append(self.live)
		keyboard.append(label('Numbers on the keys show actuation points in mm. Purple dots indicate Rapid Trigger.',
		                      ['muted', 'small'], wrap=True))
		editor.append(keyboard)
		editor.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL))

		travel = box(spacing=7)
		travel.append(label('Key travel', ['section-title']))
		travel.append(label('Initial actuation point', ['small', 'muted'], wrap=True, max_width_chars=23))
		gauge = box(Gtk.Orientation.HORIZONTAL, 0)
		self.slider = Gtk.Scale.new_with_range(Gtk.Orientation.VERTICAL, 1, 40, 1)
		self.slider.add_css_class('rapid-travel')
		self.slider.set_size_request(28, 192)
		self.slider.set_value(10)
		self.slider.set_draw_value(False)
		self.slider.set_round_digits(0)
		self.slider.update_property([Gtk.AccessibleProperty.LABEL], ['Actuation point in tenths of a millimetre'])
		self.slider.connect('value-changed', self._edit)
		self.meter = Gtk.DrawingArea(content_width=115)
		self.meter.set_draw_func(self._draw_meter)
		gauge.append(self.slider)
		gauge.append(self.meter)
		travel.append(gauge)
		self.value = label('Profile default  ' + _mm(10), ['small'], wrap=True, max_width_chars=21)
		self.live_value = label('Live  ' + _mm(0), ['small'])
		self.live_threshold = label(' ', ['warn', 'small'])
		self.rapid_readout = label('', ['small'], wrap=True, max_width_chars=23)
		travel.append(self.value)
		travel.append(self.live_value)
		travel.append(self.live_threshold)
		travel.append(self.rapid_readout)
		editor.append(travel)
		self.append(editor)

		rapid = box(spacing=9, css=['card'])
		rapid.append(label('Rapid Trigger', ['section-title']))
		rapid.append(label('This sensitivity applies when lifting and pressing a key again after initial actuation.',
		                   ['muted', 'small'], wrap=True))
		rapid_tools = box(Gtk.Orientation.HORIZONTAL, 8)
		self.rapid_assignment = Gtk.CheckButton(label='Rapid Trigger for selection')
		self.rapid_assignment.connect('toggled', self._toggle_rapid_assignment)
		rapid_tools.append(self.rapid_assignment)
		self.rapid_sensitivity = box(Gtk.Orientation.HORIZONTAL, 8)
		self.rapid_sensitivity.append(label('Rapid Trigger sensitivity (mm)', ['small']))
		self.rapid_distance = Gtk.SpinButton.new_with_range(.1, 4.0, .1)
		self.rapid_distance.set_digits(1)
		self.rapid_distance.set_value(.5)
		self.rapid_distance.set_snap_to_ticks(True)
		self.rapid_distance.update_property([Gtk.AccessibleProperty.LABEL], ['Rapid Trigger sensitivity in millimetres'])
		self.rapid_distance.connect('value-changed', self._edit_rapid_distance)
		self.rapid_sensitivity.append(self.rapid_distance)
		rapid_tools.append(self.rapid_sensitivity)
		rapid.append(rapid_tools)
		self.rapid_master = Gtk.CheckButton(label='Enable Rapid Trigger for this profile')
		self.rapid_master.connect('toggled', self._toggle_rapid_master)
		rapid.append(self.rapid_master)
		self.rapid_selection = label('Select keys to configure Rapid Trigger.', ['muted', 'small'], wrap=True)
		rapid.append(self.rapid_selection)
		self.rapid_preview = button_widget('Apply until profile changes', ['ghost'], self._preview_rapid)
		self.rapid_preview.set_halign(Gtk.Align.START)
		rapid.append(self.rapid_preview)
		self.append(rapid)

		self.diagnostics = Gtk.Expander(label='Diagnostics · Key travel over time', css_classes=['card'])
		self.chart = Gtk.DrawingArea(content_height=185)
		self.chart.set_draw_func(self._draw_chart)
		self.diagnostics.set_child(self.chart)
		self.append(self.diagnostics)
		self.connect('map', self._mapped)
		self.connect('unmap', self._unmapped)
		self._refresh_controls()

	def _mapped(self, *_):
		self.live.set_label('Connecting to the live sensor…')
		self._refresh_travel()
		if not self.loading and (self.snapshot is None or not self.save.get_sensitive()):
			self._load()
		if self.stream is None:
			self._start_stream()
		self.sampling = GLib.timeout_add(33, self._tick)

	def _start_stream(self):
		self.stream = TravelStream(self.device, self._stream_ready, self._stream_failed, self._stream_finished)
		self.stream.thread.start()

	def _restart_stream(self):
		if not self.get_mapped() or self.closed:
			return
		self.stream_online = False
		self.current = REST
		self.live.set_label('Connecting to the live sensor…')
		self._refresh_travel()
		if self.stream:
			self.stream.stop.set()
		else:
			self._start_stream()

	def _reload(self):
		self._load()
		self._restart_stream()

	def _unmapped(self, *_):
		if self.sampling is not None:
			GLib.source_remove(self.sampling)
			self.sampling = None
		if self.stream:
			self.stream.stop.set()
		self.stream_online = False
		self.current = REST

	def close(self):
		self.closed = True
		self._unmapped()
		self.worker.stop()

	def _stream_ready(self, stream):
		if self.stream is stream and not stream.stop.is_set():
			self.stream_online = True
			self._refresh_travel()

	def _stream_failed(self, stream, message):
		if self.stream is stream:
			self.stream_online = False
			self.current = REST
			self._refresh_travel()
			self.live.set_label(f'Could not read live key travel. {message}')

	def _stream_finished(self, stream):
		if self.stream is not stream:
			return
		self.stream = None
		if stream.stop.is_set() and self.get_mapped() and not self.closed:
			self._start_stream()

	def _tick(self):
		if self.stream_online and self.stream:
			current = self.stream.latest
			if current != self.current:
				self.current = current
				self._refresh_travel()
			self.samples.append(self._measured()[1])
		if self.diagnostics.get_expanded():
			self.chart.queue_draw()
		return True

	def _measured(self):
		if self.selected and self.current[0] not in self.selected:
			return REST
		return self.current

	def _selection_threshold(self):
		if not self.selected:
			return self.new_default
		values = {self.changed.get(key, self.new_default) for key in self.selected}
		return next(iter(values)) if len(values) == 1 else None

	def _threshold(self):
		key, _depth = self._measured()
		return self.changed.get(key, self.new_default) if key is not None else self._selection_threshold()

	def _refresh_travel(self):
		key, depth = self._measured()
		threshold = self._threshold()
		selected_threshold = self._selection_threshold()
		if not self.selected:
			threshold_text = 'Profile default  ' + _mm(self.new_default)
		elif selected_threshold is None:
			threshold_text = 'Selection  ·  mixed actuation points'
		else:
			threshold_text = 'Selection  ' + _mm(selected_threshold)
		self.value.set_label(f'Unsaved · {threshold_text}' if self._actuation_edited() else threshold_text)
		self.live_value.set_label('Live  ' + (_mm(depth) if self.stream_online else '—'))
		self.live_threshold.set_label(f'{self.key_names.get(key, "Key")} · threshold {_mm(threshold)}'
		                              if key is not None else ' ')
		if self.stream_online:
			if key is not None:
				reached = ' · configured threshold reached' if self.snapshot and depth >= threshold else ''
				self.live.set_label(f'{self.key_names.get(key, "Key")}  {_mm(depth)}{reached}')
			elif self.current[0] is not None:
				self.live.set_label('Press a selected key to measure its travel.')
			else:
				self.live.set_label('Slowly press a key to measure its travel.')
		self.meter.queue_draw()
		self.map_area.queue_draw()
		self._refresh_rapid_readout()

	def _refresh_rapid_readout(self):
		key, _ = self._measured()
		if self.snapshot is None:
			text = 'Rapid Trigger  …'
		elif not self.rapid_master.get_active():
			text = 'Rapid Trigger  off'
		elif key is None and not self.selected:
			text = f'Rapid Trigger  ·  {len(self.rapid_values)} keys'
		else:
			keys = self.selected if key is None else {key}
			values = {self.rapid_values.get(k) for k in keys}
			if values == {None}:
				text = 'Rapid Trigger  off'
			elif len(values) == 1:
				text = 'Rapid Trigger  ' + _mm(next(iter(values)))
			else:
				text = 'Rapid Trigger  ·  mixed'
		self.rapid_readout.set_label(f'Unsaved · {text}' if self._rapid_edited() else text)

	def _device_job(self, operation):
		with closing(devices.open_hidpp(self.device)) as dev:
			dev.software_id = storage.PROFILE_SOFTWARE_ID
			return operation(dev)

	def _load(self):
		self.loading = True
		self._refresh_controls()

		def read(dev):
			layout_code = dev.call(0x4540, 0)[0] if dev.has(0x4540) else None
			return storage.read_active(dev), features.control_list(dev), layout_code

		def read_with_layout():
			snapshot, cids, layout_code = self._device_job(read)
			model = self.device.model.key
			if layout_code == 4:
				model += '_iso'
			depots.fetch_metadata(model)
			layout = perkey.load_layout(model)
			if not layout:
				raise OSError('Could not load the keyboard layout. Check your connection and reload.')
			return snapshot, cids, model, layout

		self.worker.submit(read_with_layout, self._loaded, self._error)

	def _loaded(self, result):
		self.snapshot, cids, model, layout = result
		self._install_snapshot(self.snapshot)
		usages = analog_keys.cid_usages(model)
		by_usage = {}
		for i, cid in enumerate(cids):
			if i != 0x47 and i in storage.PAIR_IDS and cid in usages:
				by_usage.setdefault(usages[cid], i)
		self.keys = [(by_usage[key], KEY_LABELS.get(key, mouse.KEY_NAMES.get(key, str(key))), x, y, w, h)
		             for group, key, x, y, w, h in layout[2] if group == 'PERKEY_KEYBOARD' and key in by_usage]
		self.key_names = {key: name for key, name, *_ in self.keys}
		if self.keys:
			self.bounds = (min(x for _, _, x, _, _, _ in self.keys), min(y for _, _, _, y, _, _ in self.keys),
			               max(x + w for _, _, x, _, w, _ in self.keys), max(y + h for _, _, _, y, _, h in self.keys))
		self._refresh_controls()
		self.map_area.queue_draw()

	def _install_snapshot(self, snapshot):
		self.snapshot = snapshot
		self.new_default = snapshot.default
		self.changed = {key: value for key, value in snapshot.values.items() if value != snapshot.default}
		self.rapid_values = dict(snapshot.rapid_values)
		self.rapid_master.set_active(snapshot.rapid_enabled)
		self.loading = False
		self.profile.set_label(f'Active onboard profile {snapshot.active}  ·  Fn + F{snapshot.active + 1}')
		self._select(self.selected)

	def _error(self, error):
		self.loading = False
		self.profile.set_label(str(error))
		self._refresh_controls()

	def _select(self, keys):
		self.selected = set(keys)
		self.samples = deque([0] * SAMPLES, maxlen=SAMPLES)
		chosen = {self.changed.get(key, self.new_default) for key in self.selected}
		self.selecting = True
		try:
			self.slider.set_value(next(iter(chosen)) if len(chosen) == 1 else self.new_default)
		finally:
			self.selecting = False
		count = len(self.selected)
		if count == 1:
			name = self.key_names.get(next(iter(self.selected)), 'Key')
			self.selection.set_label(f'Selected key  {name}')
		elif count:
			self.selection.set_label(f'{count} keys selected')
		else:
			self.selection.set_label('Default for keys without an individual setting')
		rapid = {self.rapid_values[key] for key in self.selected & self.rapid_values.keys()}
		self.updating_rapid = True
		try:
			self.rapid_distance.set_value(next(iter(rapid)) / 10 if len(rapid) == 1 else .5)
		finally:
			self.updating_rapid = False
		self._refresh_travel()
		self._refresh_controls()

	def _edit(self, slider):
		value = round(slider.get_value())
		if self.selecting or self.loading or self.snapshot is None:
			return
		if self.selected and self.selected == self.key_names.keys():
			self.new_default = value
			self.changed.clear()
		elif self.selected:
			for key in self.selected:
				if value == self.new_default:
					self.changed.pop(key, None)
				else:
					self.changed[key] = value
		else:
			self.new_default = value
			self.changed = {key: v for key, v in self.changed.items() if v != value}
		self._refresh_controls()
		self._refresh_travel()

	def _toggle_rapid_assignment(self, button):
		if self.updating_rapid or self.loading or not self.selected:
			return
		value = round(self.rapid_distance.get_value() * 10)
		if button.get_active():
			for key in self.selected:
				self.rapid_values.setdefault(key, value)
			self.rapid_master.set_active(True)
		else:
			for key in self.selected:
				self.rapid_values.pop(key, None)
			if not self.rapid_values:
				self.rapid_master.set_active(False)
		self._refresh_controls()
		self.map_area.queue_draw()

	def _edit_rapid_distance(self, spin):
		if self.updating_rapid or self.loading or not self.selected.issubset(self.rapid_values):
			return
		self.rapid_values.update(dict.fromkeys(self.selected, round(spin.get_value() * 10)))
		self._refresh_controls()

	def _toggle_rapid_master(self, _button):
		self._refresh_controls()
		self.map_area.queue_draw()

	def _key_list(self, keys):
		if keys == WASD:
			return 'WASD'
		if len(keys) > 6:
			return f'{len(keys)} keys'
		return ', '.join(sorted(self.key_names.get(key, str(key)) for key in keys))

	def _actuation_edited(self):
		snapshot = self.snapshot
		return snapshot is not None and (self.new_default != snapshot.default or self.changed != {
			key: value for key, value in snapshot.values.items() if value != snapshot.default})

	def _rapid_edited(self):
		snapshot = self.snapshot
		return snapshot is not None and (
			self.rapid_master.get_active() != snapshot.rapid_enabled or self.rapid_values != snapshot.rapid_values)

	def _refresh_controls(self):
		editable = self.snapshot is not None and not self.loading
		rapid_changed = self._rapid_edited()
		self.reload.set_sensitive(not self.loading)
		self.slider.set_sensitive(editable)
		self.rapid_master.set_sensitive(editable and (bool(self.rapid_values) or self.rapid_master.get_active()))
		assigned = self.selected & self.rapid_values.keys()
		all_assigned = bool(assigned) and assigned == self.selected
		self.updating_rapid = True
		try:
			self.rapid_assignment.set_active(all_assigned)
			self.rapid_assignment.set_inconsistent(bool(assigned) and not all_assigned)
		finally:
			self.updating_rapid = False
		self.rapid_assignment.set_sensitive(editable and bool(self.selected))
		self.rapid_distance.set_sensitive(editable and all_assigned)
		self.rapid_sensitivity.set_visible(bool(assigned))
		scope = self.selected or self.rapid_values.keys()
		if scope:
			assigned = scope & self.rapid_values.keys()
			parts = []
			if assigned:
				values = {self.rapid_values[key] for key in assigned}
				sensitivity = _mm(next(iter(values))) if len(values) == 1 else 'mixed sensitivities'
				parts.append(f'{self._key_list(assigned)} · Rapid Trigger {sensitivity}')
				if not self.rapid_master.get_active():
					parts.append('Disabled for this profile')
			if unassigned := scope - assigned:
				parts.append(f'{self._key_list(unassigned)} · Rapid Trigger off')
			detail = '  |  '.join(parts)
		else:
			detail = 'No keys assigned to Rapid Trigger.'
		status = 'Unsaved · ' if rapid_changed else 'Saved · ' if self.snapshot else ''
		self.rapid_selection.set_label(status + detail)
		self.rapid_preview.set_sensitive(editable and rapid_changed)
		self.save.set_sensitive(editable and (self._actuation_edited() or rapid_changed))
		self._refresh_rapid_readout()

	def _preview_rapid(self):
		snapshot, values = self.snapshot, dict(self.rapid_values)
		enabled = self.rapid_master.get_active()
		self.loading = True
		self._refresh_controls()
		self.worker.submit(lambda: self._device_job(lambda dev: storage.apply_rapid_live(dev, snapshot, enabled, values)),
		                   self._preview_applied, self._error)

	def _preview_applied(self, _result):
		self.loading = False
		self._refresh_controls()
		self._restart_stream()
		self.win.toast('Rapid Trigger applied until the profile changes.')

	def _confirm_save(self):
		dialog = Adw.AlertDialog(heading=f'Save onboard profile {self.snapshot.active}?',
		                        body='The configured actuation points and Rapid Trigger values will be saved on the keyboard.')
		dialog.add_response('cancel', 'Cancel')
		dialog.add_response('save', 'Save')
		dialog.set_response_appearance('save', Adw.ResponseAppearance.SUGGESTED)
		dialog.set_default_response('cancel')
		dialog.set_close_response('cancel')
		dialog.connect('response::save', lambda *_: self._save())
		dialog.present(self.win)

	def _save(self):
		observed, default, overrides = self.snapshot, self.new_default, dict(self.changed)
		rapid_on, rapid_values = self.rapid_master.get_active(), dict(self.rapid_values)
		self.loading = True
		self._refresh_controls()
		self.profile.set_label('Backing up the profile and saving the settings…')
		self.worker.submit(lambda: self._device_job(partial(self._write, observed, default, overrides, rapid_on, rapid_values)),
		                   self._saved, self._error)

	@staticmethod
	def _write(observed, default, overrides, rapid_on, rapid_values, dev):
		saved = storage.save_active(dev, observed, default, overrides, rapid_on, rapid_values)
		try:
			actuation_changed = (saved.default, saved.values) != (observed.default, observed.values)
			storage.activate(dev, saved, update_actuation=actuation_changed)
		except (OSError, hidpp.HidppError):
			return saved, False
		return saved, True

	def _saved(self, result):
		saved, active = result
		self._install_snapshot(saved)
		self._refresh_controls()
		self._restart_stream()
		if active:
			self.win.toast('Settings saved on the keyboard and verified by reading them back.')
		else:
			self.win.toast('Saved on the keyboard. Select the profile again using its Fn shortcut.')

	def _transform(self, width, height):
		x0, y0, x1, y1 = self.bounds
		scale = min(max(1, width - 16) / (x1 - x0), max(1, height - 16) / (y1 - y0))
		return scale, (width - (x1 - x0) * scale) / 2 - x0 * scale, (height - (y1 - y0) * scale) / 2 - y0 * scale

	def _click(self, gesture, _n, px, py):
		if self.snapshot is None:
			return
		scale, dx, dy = self._transform(self.map_area.get_width(), self.map_area.get_height())
		for key, _name, x, y, width, height in self.keys:
			if dx + x * scale <= px <= dx + (x + width) * scale and dy + y * scale <= py <= dy + (y + height) * scale:
				modifiers = gesture.get_current_event_state()
				multiple = modifiers & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK)
				self._select(self.selected ^ {key} if multiple else {key})
				break

	def _draw_keys(self, _area, cr, width, height):
		scale, dx, dy = self._transform(width, height)
		pressed, _depth = self.current
		for key, name, x, y, w, h in self.keys:
			left, top, ww, hh = dx + x * scale, dy + y * scale, w * scale, h * scale
			value = self.changed.get(key, self.new_default)
			fill = (.075, .34, .53) if key in self.selected else (.15, .18, .23)
			cr.set_source_rgb(*fill)
			cr.rectangle(left + 1, top + 1, max(1, ww - 3), max(1, hh - 3))
			cr.fill()
			if key == pressed:
				cr.set_source_rgb(*LIVE)
				cr.set_line_width(2)
				cr.rectangle(left + 2, top + 2, max(1, ww - 5), max(1, hh - 5))
				cr.stroke()
			if key in self.rapid_values:
				dot = (.71, .58, .99) if self.rapid_master.get_active() else (.44, .40, .51)
				cr.set_source_rgb(*dot)
				cr.arc(left + ww - 7, top + 7, 2.5, 0, 6.2832)
				cr.fill()
			cr.set_source_rgb(.94, .95, .97)
			cr.set_font_size(max(6, min(11, ww / (0.61 * len(name) + .3))))
			cr.move_to(left + 4, top + min(hh * .56, 15))
			cr.show_text(name)
			if key in self.changed and hh >= 23:
				cr.set_source_rgb(.69, .88, 1)
				cr.set_font_size(9)
				cr.move_to(left + 4, top + hh - 4)
				cr.show_text(_mm(value).split()[0])

	def _draw_meter(self, _area, cr, _width, height):
		trough = self.slider.get_range_rect()
		start, end = self.slider.get_slider_range()
		half_thumb = (end - start) / 2
		aligned, origin = self.slider.compute_point(self.meter, Graphene.Point().init(0, trough.y))
		if not aligned:
			return
		top = max(6, origin.y + half_thumb)
		bottom = min(height - 6, origin.y + trough.height - half_thumb)
		span = max(1, bottom - top)

		def y_at(depth):
			return top + (max(1, depth) - 1) * span / 39

		axis = 22
		cr.set_source_rgb(.22, .27, .32)
		cr.set_line_width(7)
		cr.set_line_cap(1)
		cr.move_to(axis, top)
		cr.line_to(axis, bottom)
		cr.stroke()
		cr.set_font_size(11)
		for depth in (1, 10, 20, 30, 40):
			y = y_at(depth)
			cr.set_source_rgb(.35, .40, .46)
			cr.set_line_width(1)
			cr.move_to(axis + 8, y)
			cr.line_to(axis + 15, y)
			cr.stroke()
			cr.set_source_rgb(.69, .72, .77)
			cr.move_to(axis + 20, y + 4)
			cr.show_text(_mm(depth))

		_key, depth = self._measured()
		if depth:
			cr.set_source_rgb(*LIVE)
			cr.set_line_width(7)
			cr.move_to(axis, top)
			cr.line_to(axis, max(top + .1, y_at(depth)))
			cr.stroke()
			cr.arc(axis, y_at(depth), 5, 0, 6.2832)
			cr.fill()
		threshold = self._threshold()
		if threshold is not None:
			y = y_at(threshold)
			cr.set_source_rgb(*THRESHOLD)
			cr.set_line_width(2)
			cr.move_to(3, y)
			cr.line_to(axis + 7, y)
			cr.stroke()

	def _draw_chart(self, _area, cr, width, height):
		left, top, bottom = 46, 12, height - 25
		span = max(1, width - left - 14)
		cr.set_font_size(10)
		for mm in range(5):
			y = bottom - mm * (bottom - top) / 4
			cr.set_source_rgb(.30, .34, .40)
			cr.move_to(left, y)
			cr.line_to(left + span, y)
			cr.stroke()
			cr.set_source_rgb(.56, .62, .68)
			cr.move_to(9, y + 3)
			cr.show_text(f'{mm} mm')
		threshold = self._selection_threshold() if self.selected or not self.changed else None
		if threshold is not None:
			y = bottom - threshold * (bottom - top) / 40
			cr.set_source_rgb(*THRESHOLD)
			cr.set_dash([4, 4])
			cr.move_to(left, y)
			cr.line_to(left + span, y)
			cr.stroke()
			cr.set_dash([])
		cr.set_source_rgb(*LIVE)
		for i, value in enumerate(self.samples):
			x = left + i * span / (SAMPLES - 1)
			y = bottom - value * (bottom - top) / 40
			(cr.move_to if i == 0 else cr.line_to)(x, y)
		cr.set_line_width(2)
		cr.stroke()
		cr.move_to(left, height - 7)
		cr.show_text(f'Current {_mm(self.samples[-1])}   ·   Peak {_mm(max(self.samples))}   ·   last 4 s')
