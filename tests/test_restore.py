"""Saved settings go back on when a device appears."""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import features  # noqa: E402
import headset  # noqa: E402
import hidpp  # noqa: E402
import lightsync  # noqa: E402
import perkey  # noqa: E402
import restore  # noqa: E402
import simulate  # noqa: E402
import store  # noqa: E402


class RestoreTest(unittest.TestCase):
	def setUp(self):
		directory = self.enterContext(tempfile.TemporaryDirectory())
		self.enterContext(mock.patch.object(lightsync, 'KEYBOARD_EFFECT_FILE', os.path.join(directory, 'keyboard_lighting.json')))

	def test_apply_saved(self):
		with tempfile.TemporaryDirectory() as d, mock.patch.object(store, 'CONFIG_DIR', d):
			self.assertFalse(restore.anything_saved())
			perkey.save_colors('g815', {'PERKEY_KEYBOARD:4': [255, 0, 0]})
			features.save_game_mode_keys('g815', [0xE3])
			self.assertTrue(restore.anything_saved())
			kb = simulate.FakeKeyboard()
			restore.apply_saved(hidpp.Device(kb), 'g815')
			self.assertEqual(kb.keys[1], (255, 0, 0))
			self.assertEqual(kb.disabled, {0xE3})

	def test_sidetone_goes_back_on(self):
		with tempfile.TemporaryDirectory() as d, mock.patch.object(store, 'CONFIG_DIR', d):
			headset.save_sidetone('pro_71_gaming_headset', 0)
			self.assertTrue(restore.anything_saved())                 # a level of 0 counts
			dev = mock.Mock()
			dev.has.side_effect = lambda f: f == headset.SIDETONE
			restore.apply_saved(dev, 'pro_71_gaming_headset')
			dev.call.assert_called_once_with(headset.SIDETONE, 1, bytes([0]))
			dev.reset_mock()
			restore.apply_saved(dev, 'g815')                         # nothing saved for it
			dev.call.assert_not_called()

	def test_check_restores_new_devices_once(self):
		kb = mock.Mock(id='usb:kb', model=mock.Mock(type='keyboard', key='g815'))
		kb.name = 'G815'
		kb.usb_address = '4'
		receiver = mock.Mock(id='usb:rx', model=mock.Mock(type='receiver'))
		behind = mock.Mock(id='rx#1', model=mock.Mock(type='mouse', key='g502'))
		behind.name = 'G502'
		behind.usb_address = ''
		devices = mock.Mock()
		devices.discover.return_value = [kb, receiver]
		devices.scan_receiver.return_value = [behind]
		busy = [behind]                                                         # the G502 is busy the first time

		def open_hidpp(d):
			if d in busy:
				busy.remove(d)
				raise OSError('busy')
			return mock.Mock()

		devices.open_hidpp.side_effect = open_hidpp
		with mock.patch('hotplug.Watch'), mock.patch('receiver_watch.Watch'):
			r = restore.Restorer()
		saved = {'g815': ({'k': [1, 2, 3]}, [], None), 'g502': ({}, [4], None)}
		with mock.patch.dict(sys.modules, {'devices': devices}), \
				mock.patch.object(restore, 'anything_saved', return_value=True), \
				mock.patch.object(restore, 'saved_for', lambda key: saved.get(key, ({}, [], None))), \
				mock.patch.object(restore, 'apply_saved') as apply_:
			r.check(1.0)
			self.assertEqual([c.args[1] for c in apply_.call_args_list], ['g815'])    # the G502 was busy
			self.assertEqual(r.present, {'usb:kb': '4', 'rx#1': ''})
			r.check(2.0)
			self.assertEqual(len(apply_.call_args_list), 1)                          # already there
			r.present.pop('rx#1')                                                  # it went away and came back
			r.check(3.0)
		self.assertEqual([c.args[1] for c in apply_.call_args_list], ['g815', 'g502'])
		r.wireless.follow.assert_called_with([receiver])

	def test_check_does_nothing_without_saved_settings(self):
		with mock.patch('hotplug.Watch'), mock.patch('receiver_watch.Watch'):
			r = restore.Restorer()
		r.present = {'x': '3'}
		with mock.patch.object(restore, 'anything_saved', return_value=False):
			r.check(1.0)
		self.assertEqual(r.present, {})
		r.hid.changed.return_value = False
		r.wireless.changed.return_value = False
		self.assertTrue(r.due(1.0 + restore.CHECK_EVERY))

	def test_restores_saved_zone_effect_on_each_usb_connection(self):
		model = lightsync.RAPID_KEYBOARD
		effect = {'zone': 0, 'index': 4, 'params': list(features.effect_params(features.WAVE_SMOOTH))}
		lightsync.save_keyboard_effect(model, effect)
		keyboard = mock.Mock(id='usb:keyboard', usb_address='5', model=mock.Mock(type='keyboard', key=model))
		keyboard.name = 'PRO X TKL RAPID'
		dev = mock.Mock()
		dev.has.side_effect = lambda feature: feature == features.RGB_EFFECTS
		dev.call.return_value = bytes(16)
		devices = mock.Mock()
		devices.discover.return_value = [keyboard]
		devices.open_hidpp.side_effect = [OSError('USB access pending'), dev, dev]
		with (tempfile.TemporaryDirectory() as directory,
		      mock.patch.object(store, 'CONFIG_DIR', directory),
		      mock.patch('hotplug.Watch'), mock.patch('receiver_watch.Watch'),
		      mock.patch.dict(sys.modules, {'devices': devices})):
			r = restore.Restorer()
			r.hid.changed.return_value = r.wireless.changed.return_value = False
			self.assertTrue(restore.anything_saved())
			r.check(1.0)
			self.assertFalse(r.due(2.0))
			self.assertTrue(r.due(3.0))
			r.check(3.0)
			r.check(4.0)
			keyboard.usb_address = '6'    # same port, removal occurred between checks
			r.check(5.0)
			keyboard.usb_address = '7'
			r.check(6.0, sync_rgb=True)
		payload = bytes([0, 4]) + bytes(effect['params']) + bytes([1])
		self.assertEqual(dev.call.call_args_list, [
			mock.call(features.RGB_EFFECTS, 5, bytes([0])),
			mock.call(features.RGB_EFFECTS, 5, bytes([1, 3, 0])),
			mock.call(features.RGB_EFFECTS, 1, payload),
		] * 2)
		self.assertEqual(devices.open_hidpp.call_count, 3)
		self.assertEqual(dev.close.call_count, 2)


if __name__ == '__main__':
	unittest.main()
