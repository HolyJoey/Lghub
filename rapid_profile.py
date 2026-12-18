"""PRO X TKL RAPID analog settings in onboard user profiles (HID++ 0x8101)."""
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import struct
import zlib

import hidpp
import store

PROFILE = 0x8101
ANALOG = 0x1B08
MODEL = 'pro_x_tkl_rapid'
DEFAULT = 91
RAPID_ENABLED = 92
ACTUATION_REF = 93
RAPID_REF = 95
ANALOG_REFS = range(ACTUATION_REF, 101, 2)
PAIR_IDS = (*range(0x5D), *range(0x64, 0x6B), 0x6E, 0x6F)
# RigDeck's capture for C35B places a 206-byte actuation table at 0x10.
NEW_ANALOG_SECTORS = range(0x10, 0x14)
FLASH_PAGE_BYTES = 128
MAX_FILE_BYTES = 1024
PROFILE_SOFTWARE_ID = 0x0E


def _crc(data):
	return zlib.crc32(data)


def _pages(start, length):
	"""A file's start sector and any continuation sectors."""
	return set(range(start, start + (length + FLASH_PAGE_BYTES - 1) // FLASH_PAGE_BYTES))


@dataclass(frozen=True)
class Entry:
	id: int
	feature: int
	length: int
	flags: int
	crc: int
	sector: int

	def encode(self):
		return struct.pack('>BHHIB', self.id, self.feature, self.flags << 14 | self.length, self.crc, self.sector)


def _directory(entries):
	body = bytes([len(entries)]) + b''.join(e.encode() for e in entries) + b'\xff'
	return struct.pack('>I', _crc(body)) + body


def _buffer(dev, length):
	return b''.join(dev.call(PROFILE, 12, struct.pack('>H', offset))[:16]
	                for offset in range(0, length, 16))[:length]


def _read(dev, address, length):
	dev.call(PROFILE, 8, struct.pack('>HH', address, length))
	return _buffer(dev, length)


def _read_directory(dev):
	head = _read(dev, 0, 16)
	count = head[4]
	if not 3 <= count <= 24:
		raise OSError('Unexpected onboard directory size.')
	directory = _read(dev, 0, 6 + count * 10)
	entries = []
	for offset in range(5, 5 + count * 10, 10):
		id_, feature, size, crc, sector = struct.unpack_from('>BHHIB', directory, offset)
		entries.append(Entry(id_, feature, size & 0x3FFF, size >> 14, crc, sector))
	if (_directory(entries) != directory or len({e.id for e in entries}) != count
	    or any(not 0 < e.length <= MAX_FILE_BYTES or not e.sector for e in entries)):
		raise OSError('The onboard user directory did not pass validation.')
	occupied = _pages(0, len(directory))
	for entry in entries:
		pages = _pages(entry.sector, entry.length)
		if occupied & pages or max(pages) >= 0x100:
			raise OSError('The onboard user directory contains overlapping or invalid file addresses.')
		occupied.update(pages)
	return directory, entries


def _active(dev):
	mode, bank, index = dev.call(PROFILE, 6, b'\0')[:3]
	if bank != 0 or index not in (1, 2, 3) or not mode & 1:
		raise OSError('Select an onboard profile with Fn + F2, F3 or F4, then reload.')
	return index


def _pairs(data):
	count = int.from_bytes(data[:2], 'big')
	values = dict(zip(data[2::2], data[3::2]))
	if len(data) != 2 + 2 * count or len(values) != count or any(not 1 <= v <= 40 for v in values.values()):
		raise OSError('An analog switch table has an unknown format.')
	return values


def _table(raw, offset, entries, files):
	bank, file_id = raw[offset:offset + 2]
	if bank == 0xFF:
		return None, {}
	entry = next((e for e in entries if e.id == file_id and e.feature == ANALOG), None)
	if bank != 0 or entry is None:
		raise OSError('This profile refers to an analog table outside the writable user directory.')
	return entry, _pairs(files[file_id])


@dataclass
class Snapshot:
	active: int
	directory: bytes
	entries: list
	files: dict
	profile: Entry
	table: Entry | None
	default: int
	values: dict
	rapid_table: Entry | None
	rapid_enabled: bool
	rapid_values: dict


def read_active(dev):
	active = _active(dev)
	directory, entries = _read_directory(dev)
	files = {entry.id: _read(dev, entry.sector, entry.length) for entry in entries}
	if any(_crc(files[entry.id]) != entry.crc for entry in entries):
		raise OSError('A file in the keyboard’s user storage has a mismatched checksum.')
	profile = next((e for e in entries if e.id == active and e.feature == PROFILE and e.length == 109), None)
	if profile is None or files[active][1] != 1:
		raise OSError('This onboard profile has an unknown format.')
	raw = files[active]
	default = raw[DEFAULT]
	if not 1 <= default <= 40:
		raise OSError('The keyboard returned an invalid actuation point.')
	table, values = _table(raw, ACTUATION_REF, entries, files)
	rapid_table, rapid_values = _table(raw, RAPID_REF, entries, files)
	if _active(dev) != active:
		raise OSError('The profile changed while reading it. Reload it before editing.')
	return Snapshot(active, directory, entries, files, profile, table, default, values,
	                rapid_table, bool(raw[RAPID_ENABLED]), rapid_values)


def _unused_page(dev, sector):
	"""The firmware rejects reads whose lengths don't match an existing file or continuation."""
	for length in range(1, MAX_FILE_BYTES + 1):
		try:
			dev.call(PROFILE, 8, struct.pack('>HH', sector, length))
		except hidpp.HidppError as error:
			if error.code != 4:
				raise
		else:
			return False
	return True


def _unused_pages(dev, entries, pages):
	if not pages.issubset(NEW_ANALOG_SECTORS):
		return False
	if any(pages & _pages(e.sector, e.length) for e in entries.values()):
		return False
	return all(_unused_page(dev, page) for page in sorted(pages))


def _free_sector(dev, entries, length):
	for sector in NEW_ANALOG_SECTORS:
		if _unused_pages(dev, entries, _pages(sector, length)):
			return sector
	raise OSError('No contiguous free space for the analog settings was found in user memory.')


def _stage(dev, data):
	dev.call(PROFILE, 2, struct.pack('>H', len(data)) + b'\0')
	for offset in range(0, len(data), 16):
		dev.call(PROFILE, 3, data[offset:offset + 16].ljust(16, b'\0'))
	if _buffer(dev, len(data)) != data:
		raise OSError('The staged file did not match the expected analog settings.')


def _write(dev, sector, data, checksum):
	if not 0 <= sector < 0x100:
		raise OSError('Only user storage can be written.')
	_stage(dev, data)
	dev.call(PROFILE, 7, struct.pack('>HHI', sector, len(data), checksum))
	if _read(dev, sector, len(data)) != data:
		raise OSError('The saved file did not match the data read back from the keyboard.')


def _backup(snapshot):
	base = Path(store.DATA_DIR) / 'backups' / 'rapid-actuation'
	directory = base / datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
	directory.mkdir(parents=True, mode=0o700)
	(directory / '00.bin').write_bytes(snapshot.directory)
	for entry in snapshot.entries:
		(directory / f'{entry.sector:02x}.bin').write_bytes(snapshot.files[entry.id])
	return directory


def _serialize(values):
	return struct.pack('>H', len(values)) + b''.join(bytes(pair) for pair in values.items())


def apply_rapid_live(dev, observed, enabled, values):
	"""Apply the Rapid Trigger table in RAM until the keyboard reloads its profile."""
	if any(k not in PAIR_IDS or not 1 <= v <= 40 for k, v in values.items()):
		raise ValueError('Rapid Trigger sensitivity must be between 0.1 and 4.0 mm.')
	current = read_active(dev)
	if (current.active, current.directory) != (observed.active, observed.directory):
		raise OSError('Das Geräteprofil wurde gewechselt. Lade es neu, bevor du den Entwurf anwendest.')
	data = _serialize(dict(sorted(values.items())))
	_stage(dev, data)
	if _active(dev) != observed.active:
		raise OSError('Das Geräteprofil wurde gewechselt. Lade es neu, bevor du den Entwurf anwendest.')
	previous = bool(dev.call(ANALOG, 1)[0] & 1)
	dev.call(ANALOG, 2, bytes([int(enabled)]))
	# File 1, operation 2 applies the staged 0x1B08 table without writing a flash sector.
	try:
		dev.call(PROFILE, 9, struct.pack('>HBB', ANALOG, 1, 2) + len(data).to_bytes(3, 'big') + struct.pack('>I', _crc(data)))
	except (OSError, hidpp.HidppError):
		if previous != enabled:
			dev.call(ANALOG, 2, bytes([int(previous)]))
		raise
	if bool(dev.call(ANALOG, 1)[0] & 1) != enabled:
		raise OSError('Die Tastatur hat den Rapid-Trigger-Hauptschalter nicht übernommen.')


def _plan_table(dev, snapshot, entries, raw, offset, table, data):
	"""Update a table in place when it has no other references, or plan a copy in free storage."""
	if table and data == snapshot.files[table.id]:
		return None
	shared = table and any(
		profile.feature == PROFILE and profile.length == 109 and
		any(snapshot.files[profile.id][pos:pos + 2] == bytes([0, table.id])
		    for pos in ANALOG_REFS if (profile.id, pos) != (snapshot.active, offset))
		for profile in snapshot.entries)
	reuse = table and not shared and _unused_pages(
		dev, entries, _pages(table.sector, len(data)) - _pages(table.sector, table.length))
	if not reuse:
		file_id = next((i for i in range(5, 0x80) if i not in entries), None)
		if file_id is None or len(entries) >= 24:
			raise OSError('The onboard directory has no free file entry.')
		entry = Entry(file_id, ANALOG, len(data), 0, _crc(data), _free_sector(dev, entries, len(data)))
		old, old_crc = None, None
	else:
		entry = Entry(table.id, ANALOG, len(data), table.flags, _crc(data), table.sector)
		old, old_crc = snapshot.files[table.id], table.crc
	entries[entry.id] = entry
	raw[offset:offset + 2] = bytes([0, entry.id])
	return entry.sector, data, entry.crc, old, old_crc


def save_active(dev, observed, default, overrides, rapid_enabled=None, rapid_values=None):
	"""Save analog settings, verifying staged data and flash readback for every changed file."""
	if not 1 <= default <= 40 or any(k not in PAIR_IDS or not 1 <= v <= 40 for k, v in overrides.items()):
		raise ValueError('Actuation values must be between 0.1 and 4.0 mm.')
	if rapid_values is not None and any(k not in PAIR_IDS or not 1 <= v <= 40 for k, v in rapid_values.items()):
		raise ValueError('Rapid Trigger sensitivity must be between 0.1 and 4.0 mm.')
	s = read_active(dev)
	if (s.active, s.directory) != (observed.active, observed.directory):
		raise OSError('The stored profile changed. Reload it before saving.')
	entries = {e.id: e for e in s.entries}
	raw = bytearray(s.files[s.active])
	raw[DEFAULT] = default
	if rapid_enabled is not None and rapid_enabled != s.rapid_enabled:
		raw[RAPID_ENABLED] = int(rapid_enabled)
	writes = []                # (sector, bytes, checksum, previous bytes, previous checksum)
	actuation_changed = default != s.default or overrides != {k: v for k, v in s.values.items() if v != s.default}
	if actuation_changed and (overrides or s.table):
		ids = dict.fromkeys((*PAIR_IDS, *s.values))
		data = _serialize({k: overrides.get(k, default) for k in ids})
		if plan := _plan_table(dev, s, entries, raw, ACTUATION_REF, s.table, data):
			writes.append(plan)
	if rapid_values is not None and rapid_values != s.rapid_values:
		data = _serialize(dict(sorted(rapid_values.items())))
		if plan := _plan_table(dev, s, entries, raw, RAPID_REF, s.rapid_table, data):
			writes.append(plan)
	if raw != s.files[s.active]:
		p = s.profile
		entries[p.id] = Entry(p.id, p.feature, p.length, p.flags, _crc(raw), p.sector)
		writes.append((p.sector, bytes(raw), _crc(raw), s.files[p.id], p.crc))
	new_directory = _directory(entries.values())
	if new_directory != s.directory:
		writes.append((0, new_directory, _crc(new_directory[4:]), s.directory, _crc(s.directory[4:])))
	if not writes:
		return s
	if _active(dev) != s.active or _read_directory(dev)[0] != s.directory:
		raise OSError('The stored profile changed. Reload it before saving.')
	backup = _backup(s)
	started = []
	try:
		for sector, data, crc, old, old_crc in writes:
			started.append((sector, old, old_crc))
			_write(dev, sector, data, crc)
		verified = read_active(dev)
		if verified.active != s.active or verified.directory != new_directory or verified.default != default:
			raise OSError('The saved profile failed verification.')
		if any(verified.values.get(k, verified.default) != overrides.get(k, default)
		       for k in verified.values.keys() | overrides.keys()):
			raise OSError('The saved key values failed verification.')
		if rapid_enabled is not None and verified.rapid_enabled != rapid_enabled:
			raise OSError('The saved Rapid Trigger switch failed verification.')
		if rapid_values is not None and verified.rapid_values != rapid_values:
			raise OSError('The saved Rapid Trigger values failed verification.')
	except (OSError, hidpp.HidppError) as error:
		try:
			for sector, old, old_crc in sorted(started, key=lambda entry: entry[0] == 0):
				if old is not None:
					_write(dev, sector, old, old_crc)
		except (OSError, hidpp.HidppError) as rollback:
			raise OSError(f'Save and rollback failed. Profile backup: {backup}. {rollback}') from error
		raise OSError(f'Save failed and the previous profile was restored. {error}') from error
	return verified


def activate(dev, snapshot, *, update_actuation=True):
	"""Apply the saved analog settings in the active profile."""
	if _active(dev) != snapshot.active:
		raise OSError('The profile changed. Select it with its Fn shortcut to load the saved values.')
	# Reloading the whole profile resets its lighting and key travel stream.
	if update_actuation:
		if entry := snapshot.table:
			dev.call(PROFILE, 9, struct.pack('>HBBBHI', ANALOG, 0, 0, entry.id, entry.length, entry.crc))
		else:
			data = _serialize(dict.fromkeys(PAIR_IDS, snapshot.default))
			_stage(dev, data)
			if _active(dev) != snapshot.active:
				raise OSError('The profile changed while preparing the actuation settings.')
			dev.call(PROFILE, 9, struct.pack('>HBB', ANALOG, 0, 2) + len(data).to_bytes(3, 'big') + struct.pack('>I', _crc(data)))
	# This firmware accepts a small Rapid Trigger file via the live buffer.
	apply_rapid_live(dev, snapshot, snapshot.rapid_enabled, snapshot.rapid_values)
