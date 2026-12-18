"""Reapply app settings when devices appear, including lighting, game-mode keys and sidetone.

A device counts as appearing when it is plugged in, or when its receiver says it switched on
(receiver_watch.py), with a look every CHECK_EVERY seconds as a fallback while something is
saved; listening to the receiver rather than to 0x1D4B on each device is ours.
"""
from contextlib import closing
import time

import features
import headset
import hidpp
import hotplug
import lightsync
import perkey
import store

CHECK_EVERY = 60.0
FIRST_RGB_RETRY = 2.0
RGB_SOFTWARE_ID = 0x0B


def saved_for(model):
	"""(per-key colours, game-mode keys, sidetone level or None) saved for a model."""
	return perkey.load_colors(model), features.game_mode_keys(model), headset.saved_sidetone(model)


def _is_set(value):
	return value not in (None, {}, [])       # a sidetone level of 0 counts


def anything_saved():
	return bool(lightsync.keyboard_effect(lightsync.RAPID_KEYBOARD)) or any(
		_is_set(v) for name in (perkey.COLORS_FILE, features.GAME_MODE_FILE, headset.SIDETONE_FILE)
		for v in store._read_json(f'{store.CONFIG_DIR}/{name}', {}).values())


def apply_saved(dev, model, *, effect=None, lighting=True):
	"""Put app settings on an open device and report whether a zone effect was applied."""
	colors, keys, sidetone = saved_for(model)
	restore_effect = bool(lighting and effect and dev.has(features.RGB_EFFECTS))
	if restore_effect:
		lightsync.apply_keyboard_effect(dev, effect)
	elif lighting and colors and (dev.has(perkey.PERKEY) or dev.has(perkey.PERKEY_V1)):
		perkey.apply(dev, colors, persist=model != lightsync.RAPID_KEYBOARD, light_map=perkey.load_light_map(model))
	if keys and (dev.has(features.DISABLE_KEYS) or dev.has(features.DISABLE_KEYS_V1)):
		features.apply_game_mode(dev, keys)
	if sidetone is not None and dev.has(headset.SIDETONE):
		headset.set_sidetone(dev, sidetone)
	return restore_effect


class Restorer:
	"""Used by the engine."""

	def __init__(self):
		import receiver_watch
		self.hid = hotplug.Watch(hotplug.HID)
		self.wireless = receiver_watch.Watch()
		self.present = {}         # device id -> USB address of the last handled connection
		self.last = 0.0
		self.rgb_retry_at = None
		self.rgb_retry_delay = FIRST_RGB_RETRY

	def due(self, now):
		return (self.hid.changed() or self.wireless.changed() or now - self.last >= CHECK_EVERY or
		        (self.rgb_retry_at is not None and now >= self.rgb_retry_at))

	def check(self, now=None, *, sync_rgb=False):
		import devices
		self.last = now if now is not None else time.monotonic()
		if not anything_saved():
			self.present.clear()
			self.rgb_retry_at = None
			self.rgb_retry_delay = FIRST_RGB_RETRY
			return
		found = {}
		present = devices.discover()
		self.wireless.follow([d for d in present if d.model.type == 'receiver'])
		for d in present:
			if d.model.type != 'receiver':
				found[d.id] = d
				continue
			try:
				found.update({p.id: p for p in devices.scan_receiver(d)})
			except OSError:
				continue
		handled = {}
		retry_rgb = False
		for dev_id, d in found.items():
			if self.present.get(dev_id) != d.usb_address:
				model = d.model.key
				lighting = not (sync_rgb and model in lightsync.SYNC_MODELS)
				effect = lightsync.keyboard_effect(model) if lighting and model == lightsync.RAPID_KEYBOARD else None
				colors, keys, sidetone = saved_for(model)
				needs_restore = effect or (lighting and colors) or _is_set(keys) or _is_set(sidetone)
				try:
					if needs_restore:
						with closing(devices.open_hidpp(d)) as dev:
							if effect:
								dev.software_id = RGB_SOFTWARE_ID
							restored_rgb = apply_saved(dev, model, effect=effect, lighting=lighting)
						what = 'restored saved RGB effect on' if effect and restored_rgb else 'settings back on'
						print(f'engine: {what} {d.name}', flush=True)
				except (OSError, hidpp.HidppError) as e:
					print(f'engine: could not restore {d.name}: {e}', flush=True)
					if effect:
						retry_rgb = True
						continue
			handled[dev_id] = d.usb_address
		self.present = handled
		self.rgb_retry_at = self.last + self.rgb_retry_delay if retry_rgb else None
		self.rgb_retry_delay = min(CHECK_EVERY, self.rgb_retry_delay * 2) if retry_rgb else FIRST_RGB_RETRY
