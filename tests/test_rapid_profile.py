import struct
import tempfile
import unittest
from unittest.mock import patch

import hidpp
import rapid_profile as rapid


class Flash:
	def __init__(self):
		first = bytearray(109)
		first[1] = 1
		first[91:101] = bytes.fromhex('0a 01 ff ff 00 04 ff ff ff ff')
		third = bytes(first)
		self.files = {8: bytes(first), 9: bytes(first), 10: third, 11: b'\x00\x01\x1d\x05'}
		entries = [rapid.Entry(i + 1, rapid.PROFILE, 109, 1, rapid._crc(self.files[i + 8]), i + 8) for i in range(3)]
		entries.append(rapid.Entry(4, rapid.ANALOG, 4, 1, rapid._crc(self.files[11]), 11))
		self.files[0] = rapid._directory(entries)
		self.active = 2
		self.buffer = b''
		self.committed = []
		self.fail_directory = False
		self.rapid_live = b''
		self.actuation_live = b''
		self.rapid_master = 0
		self.profile_reloads = 0

	def call(self, feature, function, payload=b''):
		if feature == rapid.ANALOG:
			if function == 2:
				self.rapid_master = payload[0]
			return bytes([self.rapid_master])
		assert feature == rapid.PROFILE
		if function == 6:
			return bytes([3, 0, self.active])
		if function == 8:
			address, length = struct.unpack('>HH', payload)
			if address not in self.files:
				raise hidpp.HidppError(4)
			self.buffer = self.files[address][:length]
		if function == 2:
			self.buffer = b''
		if function == 3:
			self.buffer += payload
		if function == 12:
			offset = struct.unpack('>H', payload)[0]
			return self.buffer[offset:offset + 16].ljust(16, b'\0')
		if function == 7:
			address, length, checksum = struct.unpack('>HHI', payload)
			data = self.buffer[:length]
			assert rapid._crc(data[4:] if address == 0 else data) == checksum
			assert all(not rapid._pages(address, length) & rapid._pages(sector, len(contents))
			           for sector, contents in self.files.items() if sector != address)
			self.files[address] = data
			self.committed.append(address)
			if address == 0 and self.fail_directory:
				self.fail_directory = False
				raise hidpp.HidppError(4)
		if function == 9:
			if payload[:2] == bytes.fromhex('1b 08') and payload[3] == 2:
				assert payload[2] in (0, 1)
				length = int.from_bytes(payload[4:7], 'big')
				data = self.buffer[:length]
				assert rapid._crc(data) == int.from_bytes(payload[7:], 'big')
				if payload[2] == 0:
					self.actuation_live = data
				else:
					self.rapid_live = data
				return b''
			feature, file, operation, active, length, checksum = struct.unpack('>HBBBHI', payload)
			if feature == rapid.ANALOG:
				assert operation == 0 and file == 0
				directory = self.files[0]
				records = (struct.unpack_from('>BHHIB', directory, i) for i in range(5, len(directory) - 1, 10))
				entry = next(row for row in records if row[0] == active)
				data = self.files[entry[4]]
				assert entry[1] == rapid.ANALOG and len(data) == length and rapid._crc(data) == checksum
				self.actuation_live = data
			else:
				assert (feature, file, operation, active, length) == (rapid.PROFILE, 1, 0, self.active, 109)
				assert checksum == rapid._crc(self.files[active + 7])
				self.profile_reloads += 1
		return b''


class RapidProfileTest(unittest.TestCase):
	def test_saves_selected_keys_and_preserves_other_profiles_and_rapid_trigger(self):
		flash = Flash()
		before = dict(flash.files)
		snap = rapid.read_active(flash)
		with tempfile.TemporaryDirectory() as tmp, patch.object(rapid.store, 'DATA_DIR', tmp):
			out = rapid.save_active(flash, snap, 10, {0x1D: 8, 0x23: 8})
			self.assertEqual(rapid.read_active(flash).values, out.values)
			self.assertEqual(out.values[0x1D], 8)
			self.assertEqual(out.values[0x23], 8)
			self.assertEqual(out.values[0x1E], 10)
			self.assertEqual(flash.files[9][95:], before[9][95:])
			self.assertEqual(flash.committed, [0x10, 9, 0])
			for sector in (8, 10, 11):
				self.assertEqual(flash.files[sector], before[sector])
			rapid.activate(flash, out)
			self.assertEqual(rapid._pairs(flash.actuation_live), out.values)
			self.assertEqual(rapid._pairs(flash.rapid_live), out.rapid_values)
			self.assertEqual(flash.rapid_master, 1)
			self.assertEqual(flash.profile_reloads, 0)
			again = rapid.save_active(flash, out, 10, {0x1D: 7})
			self.assertEqual(again.values[0x1D], 7)
			self.assertEqual(again.values[0x23], 10)

	def test_restores_the_old_profile_after_a_failed_directory_commit(self):
		flash = Flash()
		before = dict(flash.files)
		flash.fail_directory = True
		with tempfile.TemporaryDirectory() as tmp, patch.object(rapid.store, 'DATA_DIR', tmp):
			with self.assertRaisesRegex(OSError, 'previous profile was restored'):
				rapid.save_active(flash, rapid.read_active(flash), 10, {0x1D: 8})
		for sector in before:
			self.assertEqual(flash.files[sector], before[sector])

	def test_saves_rapid_trigger_separately_from_actuation_and_other_profiles(self):
		flash = Flash()
		before = dict(flash.files)
		snapshot = rapid.read_active(flash)
		self.assertTrue(snapshot.rapid_enabled)
		self.assertEqual(snapshot.rapid_values, {0x1D: 5})
		with tempfile.TemporaryDirectory() as tmp, patch.object(rapid.store, 'DATA_DIR', tmp):
			out = rapid.save_active(flash, snapshot, 10, {0x21: 9}, False, {0x1D: 3, 0x23: 6})
			self.assertFalse(out.rapid_enabled)
			self.assertEqual(out.rapid_values, {0x1D: 3, 0x23: 6})
			self.assertEqual(out.values[0x21], 9)
			self.assertEqual(flash.committed, [0x10, 0x12, 9, 0])
			for sector in (8, 10, 11):
				self.assertEqual(flash.files[sector], before[sector])
			grown = rapid.save_active(flash, out, 10, {0x21: 9}, True, dict.fromkeys(rapid.PAIR_IDS, 5))
			self.assertEqual(grown.rapid_table.sector, 0x12)
			self.assertEqual(rapid._pages(grown.rapid_table.sector, grown.rapid_table.length), {0x12, 0x13})
			again = rapid.save_active(flash, grown, 10, {0x21: 9}, True, {})
			self.assertTrue(again.rapid_enabled)
			self.assertEqual(again.rapid_values, {})
			self.assertEqual(again.values, out.values)

	def test_rejects_a_profile_switch_between_read_and_save(self):
		flash = Flash()
		snapshot = rapid.read_active(flash)
		flash.active = 3
		with self.assertRaisesRegex(OSError, 'stored profile changed'):
			rapid.save_active(flash, snapshot, 12, {})
		self.assertEqual(flash.committed, [])

	def test_applies_rapid_trigger_to_two_keys_without_writing_flash(self):
		flash = Flash()
		before = dict(flash.files)
		rapid.apply_rapid_live(flash, rapid.read_active(flash), True, {0x21: 3, 0x1D: 5})
		self.assertEqual(flash.rapid_live, bytes.fromhex('00 02 1d 05 21 03'))
		self.assertEqual(flash.rapid_master, 1)
		self.assertEqual(flash.files, before)
		self.assertEqual(flash.committed, [])

	def test_applies_profile_default_and_rapid_trigger_without_reloading_the_profile(self):
		flash = Flash()
		before = dict(flash.files)
		snapshot = rapid.read_active(flash)
		self.assertIsNone(snapshot.table)
		rapid.activate(flash, snapshot, update_actuation=False)
		self.assertEqual(flash.actuation_live, b'')
		self.assertEqual(rapid._pairs(flash.rapid_live), snapshot.rapid_values)
		rapid.activate(flash, snapshot)
		self.assertEqual(rapid._pairs(flash.actuation_live), dict.fromkeys(rapid.PAIR_IDS, snapshot.default))
		self.assertEqual(rapid._pairs(flash.rapid_live), snapshot.rapid_values)
		self.assertEqual(flash.profile_reloads, 0)
		self.assertEqual(flash.files, before)


if __name__ == '__main__':
	unittest.main()
