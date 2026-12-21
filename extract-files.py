#!/usr/bin/env -S PYTHONPATH=../../../tools/extract-utils python3
#
# SPDX-FileCopyrightText: 2024 The LineageOS Project
# SPDX-License-Identifier: Apache-2.0
#

import xml.etree.ElementTree as ET
from pathlib import Path
from struct import iter_unpack, pack, pack_into, unpack_from

import extract_utils.tools

extract_utils.tools.DEFAULT_PATCHELF_VERSION = '0_17_2'

from extract_utils.main import (
    ExtractUtils,
    ExtractUtilsModule,
)
from extract_utils.fixups_blob import (
    BlobFixupCtx,
    File,
    blob_fixup,
    blob_fixups_user_type,
)

namespace_imports = [
    'hardware/qcom-caf/common/libqti-perfd-client',
    'hardware/xiaomi',
    'vendor/xiaomi/msm8998-common',
]

IMX386_LINE_LENGTH = 2256
IMX386_PIXEL_CLOCK = 318_000_000
IMX386_60FPS_LINES = round(IMX386_PIXEL_CLOCK / (IMX386_LINE_LENGTH * 60))
IMX386_WIDE_HEIGHT = 1440
IMX386_WIDE_LINES = round(396_000_000 / (4296 * 60))


def blob_fixup_imx386_aec(
    ctx: BlobFixupCtx, file: File, file_path: str, lines: int, *args, **kwargs
):
    path = Path(file_path)
    source = path.read_bytes()
    header = pack('<IIH', 444, 0, 444)
    if source.count(header) != 1:
        raise ValueError('Unexpected IMX386 HFR exposure table')
    cutoff = source.index(header) + len(header)
    start = cutoff + 2
    wide = lines == IMX386_WIDE_LINES
    # Normalize the same range when extracting from an existing build.
    last = 389 if wide else 403
    # Antibanding can halve the exposure time. Reserve one stop of gain
    # for that adjustment, including the entry just past the fixed range.
    fixed = 366 if wide else 380
    current = unpack_from('<H', source, cutoff)[0]
    if current not in (318, 365, fixed, last) and not (wide and current == 443):
        raise ValueError('Unexpected IMX386 HFR exposure cutoff')
    if current in (318, 443) and not source.startswith(
        pack('<II', 1000, 3125), start + 319 * 8
    ):
        raise ValueError('Unexpected IMX386 HFR exposure curve')
    following = (4083, 6224) if wide else (5212, 7373)
    if not source.startswith(pack('<II', *following), start + (last + 1) * 8):
        raise ValueError('Unexpected IMX386 HFR exposure curve')

    data = bytearray(source)
    pack_into('<H', data, cutoff, fixed)
    # Keep the integration margin and trade excess exposure time for gain.
    limit = lines - 10
    previous = 0
    for index in range(last + 1):
        offset = start + index * 8
        gain, exposure = unpack_from('<II', source, offset)
        level = gain * exposure
        max_gain = 32 if index <= fixed else 64
        if level <= previous or level > max_gain * 256 * limit or exposure > 7373:
            raise ValueError('Invalid IMX386 HFR exposure entry')
        previous = level
        if exposure > limit:
            pack_into('<II', data, offset, round(level / limit), limit)
    if data != source:
        path.write_bytes(data)


def blob_fixup_imx386_chromatix(
    ctx: BlobFixupCtx, file: File, file_path: str, *args, **kwargs
):
    path = Path(file_path)
    xml = path.read_text(encoding='utf-8')

    def entry(mode, index):
        if mode.get('special_mode_mask') != '0' or len(mode) != 9:
            raise ValueError('Unexpected IMX386 tuning entry')
        mode.set('sensor_resolution_index', str(index))
        return ET.tostring(mode, encoding='unicode').strip()

    # Ignore the commented-out entries for modes 4 and 5.
    (table,) = ET.fromstring(xml).findall('ResolutionChromatixInfo')
    (preview,) = table.findall('ChromatixName[@sensor_resolution_index="1"]')
    (mode,) = table.findall('ChromatixName[@sensor_resolution_index="4"]')
    existing = table.findall('ChromatixName[@sensor_resolution_index="5"]')
    wide_entries = table.findall('ChromatixName[@sensor_resolution_index="6"]')
    for item in mode:
        if not item.text or '_hfr_120' not in item.text:
            raise ValueError(f'Unexpected IMX386 tuning for {item.tag}')
        item.text = item.text.replace('_hfr_120', '_hfr_60')

    # Move the preview tuning to slot 5, replacing the old 1080p60 entry
    # when extracting from a build that already has six modes.
    original = entry(preview, 1)
    fast = entry(mode, 1)
    default = 'chiron_imx386_semco_default_video'
    end = '  </ResolutionChromatixInfo>'
    if xml.count(end) != 1:
        raise ValueError('Unexpected IMX386 resolution table')
    if existing:
        (current,) = existing
        anchor = entry(current, 5)
        moved = original == fast and current.findtext('A3Video') == default
        if not moved and anchor != entry(mode, 5):
            raise ValueError('IMX386 tuning slot 5 is already in use')
    else:
        anchor = end
        moved = False

    if not moved:
        if preview.findtext('A3Video') != default:
            raise ValueError('Unexpected IMX386 preview tuning')
        if xml.count(original) != 1 or xml.count(anchor) != 1:
            raise ValueError('Unexpected IMX386 resolution table')
        slow = entry(preview, 5)
        xml = xml.replace(original, fast)
        xml = xml.replace(anchor, slow if existing else f'    {slow}\n{anchor}')

    # Use the unbinned ISP tuning and keep the wide exposure curve in
    # the otherwise unused 90 fps 3A library.
    for item in mode:
        if item.tag.startswith('ISP'):
            item.text = item.text.replace('_hfr_60', '_snapshot')
        elif item.tag.startswith('A3'):
            item.text = item.text.replace('_hfr_60_3a', '_hfr_90_3a')
    wide = entry(mode, 6)
    if wide_entries:
        (current,) = wide_entries
        if not moved or entry(current, 6) != wide:
            raise ValueError('IMX386 tuning slot 6 is already in use')
        return
    xml = xml.replace(end, f'    {wide}\n{end}')
    path.write_text(xml, encoding='utf-8', newline='\n')


def imx386_wide_registers(full, video):
    def read_regs(block, count):
        regs = dict(iter_unpack('<HH4x', block[:count * 8]))
        if len(regs) != count or 0 in regs or any(block[count * 8 : count * 8 + 8]):
            raise ValueError('Unexpected IMX386 register list')
        return regs

    values = read_regs(full, 130)
    binned = read_regs(video, 75)
    # Only the video list sets orientation. Only the full-resolution list
    # programs the PDAF windows.
    if binned.keys() - values.keys() != {0x0101} or (
        values.keys() - binned.keys() != set(range(0x3100, 0x3138))
    ):
        raise ValueError('Incompatible IMX386 register lists')
    if any(values[r] != binned[r] for r in range(0x0344, 0x034C)):
        raise ValueError('Unexpected IMX386 active array')
    pll = (0x0301, 0x0303, 0x0305, 0x0306, 0x0307, 0x030D, 0x030E, 0x030F, 0x0310)
    if tuple(values[r] for r in pll) != (6, 2, 4, 0, 198, 12, 2, 76, 1):
        raise ValueError('Unexpected IMX386 full-resolution PLL')

    # Keep the full-width PLL and line length. At 60 fps the frame has
    # 1536 lines, enough for a 1200-line preview with 20% EIS overscan.
    top = (3016 - IMX386_WIDE_HEIGHT) // 2
    for reg, value in (
        (0x0340, IMX386_WIDE_LINES),
        (0x0346, top),
        (0x034A, top + IMX386_WIDE_HEIGHT - 1),
        (0x040E, IMX386_WIDE_HEIGHT),
        (0x034E, IMX386_WIDE_HEIGHT),
        (0x0202, IMX386_WIDE_LINES - 10),
    ):
        values[reg], values[reg + 1] = divmod(value, 256)

    # Keep PDAF disabled as the focus windows extend outside the crop.
    wide = bytearray(video)
    for index, reg in enumerate(binned):
        if reg not in (0x0101, 0x3049, 0x30E6, 0x30E7):
            pack_into('<H', wide, 8 * index + 2, values[reg])
    return wide


def blob_fixup_imx386_sensor(
    ctx: BlobFixupCtx, file: File, file_path: str, *args, **kwargs
):
    path = Path(file_path)
    source = path.read_bytes()
    data = bytearray(source)

    def reg16(addr, value):
        high, low = divmod(value, 256)
        return pack('<HH4xHH4x', addr, high, addr + 1, low)

    # Locate the 1080p120 mode by its timing and FRAME_LENGTH_LINES writes.
    timing = pack(
        '<4HII', 1920, 1080, IMX386_LINE_LENGTH, 1174, IMX386_PIXEL_CLOCK, 381_600_000
    )
    frame = reg16(0x0340, 1174)
    if data.count(timing) != 1 or data.count(frame) != 1:
        raise ValueError('Unexpected IMX386 1080p120 mode')

    # Mode 4 starts 16 register writes before FRAME_LENGTH_LINES.
    frame_offset = 16 * 8
    registers = data.index(frame) - frame_offset - 4 * 0x5DD0
    output = data.index(timing) - 4 * 0x60
    csi = output + 14 * 0x60 + 12
    crop = csi + 14 * 0x104 + 4

    # Each table has 14 slots followed by a count.
    tables = ((registers, 0x5DD0), (output, 0x60), (csi, 0x104), (crop, 8))
    if any(base < 0 or base + 14 * size >= len(data) for base, size in tables):
        raise ValueError('Invalid IMX386 mode table')
    (count,) = {data[base + 14 * size] for base, size in tables}
    full = pack('<4HII', 4032, 3016, 4296, 3072, 396_000_000, 470_400_000)
    if count not in (5, 6, 7):
        raise ValueError('Unexpected IMX386 mode count')
    if not data.startswith(full, output):
        raise ValueError('Unexpected IMX386 full-resolution mode')

    # The picker scans backwards. Keep the original binned preview in
    # slot 5 so it wins over slot 1 at lower frame rates.
    lines = IMX386_60FPS_LINES
    preview = pack(
        '<4HII', 2016, 1508, IMX386_LINE_LENGTH, 1692, 114_670_000, 137_600_000
    )
    moved = count >= 6 and data.startswith(preview, output + 5 * 0x60)
    legacy = count == 6 and data.startswith(pack('<HH', 1920, 1344), output + 5 * 0x60)
    if count == 7 and not moved:
        raise ValueError('Unexpected IMX386 mode order')
    if not moved and not data.startswith(preview, output + 0x60):
        raise ValueError('Unexpected IMX386 preview mode')

    # Restore the stock HFR range when extracting a fixed-rate HFR build.
    minimum = output + 4 * 0x60 + 24
    if moved and data.startswith(pack('<ddI', 120.06, 120.06, 2), minimum):
        pack_into('<d', data, minimum, 10)
    if not data.startswith(pack('<ddI', 10, 120.06, 2), minimum):
        raise ValueError('Unexpected IMX386 HFR range')

    for base, size in tables:
        start = base + 5 * size
        first = memoryview(data)[base + size : base + 2 * size]
        slot = memoryview(data)[start : start + size]
        slow = bytes(slot if moved else first)
        mode = data[start - size : start]
        if base == registers:
            mode = mode.replace(frame, reg16(0x0340, lines))
            if legacy:
                # The old 1344-line mode extends the binned crop at both ends.
                for addr, old, new in (
                    (0x0346, 380, 116),
                    (0x034A, 2635, 2899),
                    (0x040E, 1080, 1344),
                    (0x034E, 1080, 1344),
                ):
                    mode = mode.replace(reg16(addr, old), reg16(addr, new))
        elif base == output:
            pack_into('<H', mode, 6, lines)
            pack_into('<ddI', mode, 24, 60, 60, 1)
            if legacy:
                pack_into('<H', mode, 2, 1344)

        if not moved and slot != (mode if count == 6 else bytes(size)):
            raise ValueError('IMX386 sensor slot 5 is already in use')

        # Keep the HFR PLL and use the full 2016x1508 readout for the
        # simultaneous 1600x1200 preview and 1920x1080 video streams.
        if base == registers:
            if not slow.startswith(reg16(0x0340, 1692), frame_offset):
                raise ValueError('Unexpected IMX386 preview registers')
            end = frame_offset + len(frame)
            mode[end:] = slow[end:]
        elif base == output:
            mode[:4] = slow[:4]
        elif slow != mode:
            raise ValueError('Unexpected IMX386 CSI or crop table')
        if moved and first != mode:
            raise ValueError('Unexpected IMX386 60 fps mode')

        # Use the full width for streams that exceed the binned readout,
        # including the 2304-pixel input requested by 1080p EIS.
        wide = bytearray(mode)
        if base == registers:
            wide = imx386_wide_registers(data[base : base + size], mode)
        elif base == output:
            wide[:len(full)] = full
            pack_into('<H', wide, 2, IMX386_WIDE_HEIGHT)
            pack_into('<H', wide, 6, IMX386_WIDE_LINES)
        extra = memoryview(data)[start + size : start + 2 * size]
        if extra != (wide if count == 7 else bytes(size)):
            raise ValueError('IMX386 sensor slot 6 is already in use')

        first[:] = mode
        slot[:] = slow
        extra[:] = wide
        data[base + 14 * size] = 7

    if data != source:
        path.write_bytes(data)


blob_fixups: blob_fixups_user_type = {
    'vendor/etc/camera/chiron_imx386_semco_chromatix.xml': blob_fixup()
        .call(blob_fixup_imx386_chromatix, need_tmp_dir=False),
    'vendor/lib/libchromatix_chiron_imx386_semco_hfr_60_3a.so': blob_fixup()
        .call(blob_fixup_imx386_aec, IMX386_60FPS_LINES, need_tmp_dir=False),
    'vendor/lib/libchromatix_chiron_imx386_semco_hfr_90_3a.so': blob_fixup()
        .call(blob_fixup_imx386_aec, IMX386_WIDE_LINES, need_tmp_dir=False),
    'vendor/lib/libmmcamera_chiron_imx386_semco.so': blob_fixup()
        .call(blob_fixup_imx386_sensor, need_tmp_dir=False),
    'vendor/lib/libmmcamera_chiron_imx386_semco_eeprom.so': blob_fixup()
        .binary_regex_replace(b'/data/misc/camera/camera_lsc_caldata.txt', b'/data/vendor/camera/camera_lsc_calib.txt'),
    'vendor/lib64/libgf_hal.so': blob_fixup()
        .remove_needed('libpowermanager.so'),
    'vendor/lib64/sensors.elliptic.so': blob_fixup()
        .binary_regex_replace(b'/etc/elliptic_sensor.xml', b'/vendor/etc/elliptic.xml')
        .remove_needed('libandroid.so'),
}  # fmt: skip

module = ExtractUtilsModule(
    'chiron',
    'xiaomi',
    blob_fixups=blob_fixups,
    namespace_imports=namespace_imports,
)

if __name__ == '__main__':
    utils = ExtractUtils.device_with_common(
        module, 'msm8998-common', module.vendor
    )
    utils.run()
