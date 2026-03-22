#!/usr/bin/env python3
"""
DE1 Firmware Updater — Flash Decent Espresso DE1 firmware over BLE from macOS.

Usage:
    python de1_fw_update.py --address <BLE_ADDRESS>            # Download latest FW and flash
    python de1_fw_update.py --address <BLE_ADDRESS> --file fw.dat  # Flash a local firmware file
    python de1_fw_update.py --address <BLE_ADDRESS> --scan-only    # Just read machine info
    python de1_fw_update.py                                    # Auto-scan for DE1

Use ble_find_de1.py to discover your DE1's BLE address if auto-scan doesn't find it.
Protocol based on pyDE1 (github.com/jeffsf/pyDE1) by Jeff Kletsky.
"""

import argparse
import asyncio
import struct
import sys
import time
import urllib.request
from pathlib import Path

from bleak import BleakClient, BleakScanner

# --- Constants ---

DE1_SERVICE_UUID = "0000a000-0000-1000-8000-00805f9b34fb"
CUUID_VERSIONS = "0000a001-0000-1000-8000-00805f9b34fb"
CUUID_REQUESTED_STATE = "0000a002-0000-1000-8000-00805f9b34fb"
CUUID_READ_FROM_MMR = "0000a005-0000-1000-8000-00805f9b34fb"
CUUID_WRITE_TO_MMR = "0000a006-0000-1000-8000-00805f9b34fb"
CUUID_FW_MAP_REQUEST = "0000a009-0000-1000-8000-00805f9b34fb"
CUUID_STATE_INFO = "0000a00e-0000-1000-8000-00805f9b34fb"

FW_GITHUB_URL = (
    "https://raw.githubusercontent.com/decentespresso/de1app/"
    "main/de1plus/fw/bootfwupdate.dat"
)

BOARD_MARKER = 0xDE100001
CHUNK_SIZE = 16  # bytes per BLE write
ERASE_TIMEOUT = 30  # seconds
VERIFY_TIMEOUT = 30  # seconds
SCAN_TIMEOUT = 10  # seconds

FW_ERROR_IGNORE = 0x000000
FW_ERROR_REPORT_FIRST = 0xFFFFFF
FW_ERROR_NONE_FOUND = 0xFFFFFD


# --- Firmware File Parser ---

class FirmwareFile:
    """Parse and validate a DE1 firmware .dat file."""

    HEADER_SIZE = 64
    HEADER_FORMAT = "<IIIIIII32sI"  # little-endian

    def __init__(self, path: Path):
        self.path = path
        self.content = path.read_bytes()
        if len(self.content) < self.HEADER_SIZE:
            raise ValueError(f"Firmware file too small: {len(self.content)} bytes")
        self._parse_header()

    def _parse_header(self):
        header = self.content[: self.HEADER_SIZE]
        (
            self.checksum,
            self.board_marker,
            self.version,
            self.byte_count,
            self.cpu_bytes,
            self._unused,
            self.dc_sum,
            self.iv,
            self.header_checksum,
        ) = struct.unpack(self.HEADER_FORMAT, header)

        if self.board_marker != BOARD_MARKER:
            raise ValueError(
                f"Invalid board marker: 0x{self.board_marker:08X} "
                f"(expected 0x{BOARD_MARKER:08X}). Not a valid DE1 firmware file."
            )

    @property
    def version_str(self) -> str:
        major = (self.version >> 24) & 0xFF
        minor = (self.version >> 16) & 0xFF
        patch = (self.version >> 8) & 0xFF
        build = self.version & 0xFF
        return f"{major}.{minor}.{patch}.{build}"

    def summary(self) -> str:
        return (
            f"  File:          {self.path.name}\n"
            f"  Size:          {len(self.content):,} bytes\n"
            f"  Board marker:  0x{self.board_marker:08X}\n"
            f"  FW version:    v{self.version} ({self.version_str})\n"
            f"  Image bytes:   {self.byte_count:,}\n"
            f"  CPU bytes:     {self.cpu_bytes:,}"
        )


# --- BLE Packet Builders ---

def build_write_to_mmr(address: int, data: bytes) -> bytes:
    """Build a WriteToMMR packet: [len][addr_hi][addr_lo_16][data padded to 16]."""
    data_len = len(data)
    addr_hi = (address >> 16) & 0xFF
    addr_lo = address & 0xFFFF
    padded = data.ljust(CHUNK_SIZE, b"\x00")
    return struct.pack(">BBH", data_len, addr_hi, addr_lo) + padded[:CHUNK_SIZE]


def build_fw_map_request(erase: int, map_slot: int, first_error: int) -> bytes:
    """Build a FWMapRequest packet: [WindowIncrement][FWToErase][FWToMap][FirstError 24-bit]."""
    fe_hi = (first_error >> 16) & 0xFF
    fe_lo = first_error & 0xFFFF
    return struct.pack(">HBBBH", 0, erase, map_slot, fe_hi, fe_lo)


def parse_fw_map_response(data: bytes) -> int:
    """Parse FWMapRequest notification, return FirstError value."""
    if len(data) < 7:
        raise ValueError(f"FWMapRequest response too short: {len(data)} bytes")
    _win_inc, _erase, _map_slot, fe_hi, fe_lo = struct.unpack(">HBBBH", data[:7])
    return (fe_hi << 16) | fe_lo


def parse_versions(data: bytes) -> dict:
    """Parse the Versions characteristic (a001) for firmware info."""
    if len(data) < 8:
        return {"raw": data.hex()}
    ble_ver = struct.unpack(">B", data[0:1])[0]
    fw_ver = struct.unpack(">B", data[1:2])[0]
    fw_build = struct.unpack(">H", data[2:4])[0]
    hw_ver = struct.unpack(">I", data[4:8])[0]
    return {
        "ble_version": ble_ver,
        "fw_version": fw_ver,
        "fw_build": fw_build,
        "hw_version": hw_ver,
        "raw": data.hex(),
    }


# --- Progress Bar ---

def print_progress(current: int, total: int, width: int = 40):
    pct = current / total if total > 0 else 0
    filled = int(width * pct)
    bar = "█" * filled + "░" * (width - filled)
    sys.stdout.write(f"\r  [{bar}] {pct:6.1%}  ({current:,}/{total:,} bytes)")
    sys.stdout.flush()


# --- Main Logic ---

async def scan_for_de1(timeout: float = SCAN_TIMEOUT) -> object:
    """Scan for a DE1 device over BLE.

    The DE1 normally advertises as "DE1" but machines with very old firmware
    may advertise as "nRF5x" (the raw Nordic Semiconductor chip name).
    """
    print(f"Scanning for DE1 (timeout: {timeout}s)...")

    # Try scanning with the DE1 service UUID filter first
    devices = await BleakScanner.discover(
        timeout=timeout, service_uuids=[DE1_SERVICE_UUID]
    )
    for d in devices:
        print(f"  Found: {d.name or 'DE1'} [{d.address}]")
        return d

    # Fall back to name-based scan (checks for DE1 and nRF5x)
    devices = await BleakScanner.discover(timeout=timeout)
    for d in devices:
        if d.name and (d.name.startswith("DE1") or d.name == "nRF5x"):
            print(f"  Found: {d.name} [{d.address}]")
            return d

    return None


async def read_machine_info(client: BleakClient) -> dict:
    """Read current firmware version and state from the DE1."""
    info = {}
    try:
        ver_data = await client.read_gatt_char(CUUID_VERSIONS)
        info["versions"] = parse_versions(ver_data)
    except Exception as e:
        info["versions_error"] = str(e)
    try:
        state_data = await client.read_gatt_char(CUUID_STATE_INFO)
        if len(state_data) >= 2:
            info["state"] = state_data[0]
            info["substate"] = state_data[1]
    except Exception as e:
        info["state_error"] = str(e)
    return info


async def upload_firmware(client: BleakClient, fw: FirmwareFile, skip_confirm: bool = False):
    """Execute the full firmware upload sequence."""

    # Read current machine info
    print("\nReading machine info...")
    info = await read_machine_info(client)
    if "versions" in info:
        v = info["versions"]
        print(f"  Current FW build:  {v.get('fw_build', '?')}")
        print(f"  BLE version:       {v.get('ble_version', '?')}")
        print(f"  HW version:        0x{v.get('hw_version', 0):08X}")
    elif "versions_error" in info:
        print(f"  Could not read versions: {info['versions_error']}")

    # Show firmware file info
    print(f"\nFirmware to flash:")
    print(fw.summary())

    # Confirm
    if not skip_confirm:
        print()
        response = input("Proceed with firmware update? This will erase and reflash. [y/N] ")
        if response.lower() not in ("y", "yes"):
            print("Aborted.")
            return False

    # Set up notification handler for FWMapRequest responses
    fw_response_event = asyncio.Event()
    fw_response_data = bytearray()

    def on_fw_notification(_sender, data: bytearray):
        nonlocal fw_response_data
        fw_response_data[:] = data
        fw_response_event.set()

    await client.start_notify(CUUID_FW_MAP_REQUEST, on_fw_notification)

    # --- STEP 1: ERASE ---
    print("\n[1/3] Erasing firmware slot...")
    fw_response_event.clear()
    erase_packet = build_fw_map_request(erase=1, map_slot=1, first_error=FW_ERROR_IGNORE)
    await client.write_gatt_char(CUUID_FW_MAP_REQUEST, erase_packet)

    try:
        await asyncio.wait_for(fw_response_event.wait(), timeout=ERASE_TIMEOUT)
        print("  Erase complete.")
    except asyncio.TimeoutError:
        print(f"  WARNING: No erase confirmation received within {ERASE_TIMEOUT}s.")
        print("  Proceeding anyway (the DE1 may not send erase notifications on all FW versions).")

    # --- STEP 2: UPLOAD ---
    total = len(fw.content)
    offsets = range(0, total, CHUNK_SIZE)
    print(f"\n[2/3] Uploading firmware ({total:,} bytes in {len(offsets):,} chunks)...")

    start_time = time.monotonic()
    bytes_written = 0

    for offset in offsets:
        chunk = fw.content[offset : offset + CHUNK_SIZE]
        packet = build_write_to_mmr(address=offset, data=chunk)
        await client.write_gatt_char(CUUID_WRITE_TO_MMR, packet)
        bytes_written += len(chunk)
        if bytes_written % 1024 == 0 or bytes_written == total:
            print_progress(bytes_written, total)

    elapsed = time.monotonic() - start_time
    print(f"\n  Upload complete in {elapsed:.1f}s ({total / elapsed / 1024:.1f} KB/s)")

    # Brief pause before verification
    await asyncio.sleep(1)

    # --- STEP 3: VERIFY ---
    print("\n[3/3] Verifying firmware...")
    fw_response_event.clear()
    verify_packet = build_fw_map_request(
        erase=0, map_slot=1, first_error=FW_ERROR_REPORT_FIRST
    )
    await client.write_gatt_char(CUUID_FW_MAP_REQUEST, verify_packet)

    try:
        await asyncio.wait_for(fw_response_event.wait(), timeout=VERIFY_TIMEOUT)
    except asyncio.TimeoutError:
        print(f"  ERROR: No verification response within {VERIFY_TIMEOUT}s.")
        print("  The firmware may still be valid — try power cycling the DE1.")
        return False

    first_error = parse_fw_map_response(fw_response_data)
    if first_error == FW_ERROR_NONE_FOUND:
        print("  Verification PASSED — no errors detected.")
        print("\n  The DE1 should reboot with the new firmware.")
        print("  If it doesn't reboot automatically, power cycle via the rear switch.")
        return True
    else:
        print(f"  Verification FAILED — first error at address 0x{first_error:06X}")
        print("  The DE1 has dual-slot firmware and should fall back to the previous version.")
        print("  Try power cycling the machine and running this tool again.")
        return False


def download_firmware(dest: Path) -> Path:
    """Download the latest firmware from the de1app GitHub repo."""
    print(f"Downloading latest firmware from GitHub...")
    try:
        urllib.request.urlretrieve(FW_GITHUB_URL, dest)
        print(f"  Saved to {dest} ({dest.stat().st_size:,} bytes)")
        return dest
    except Exception as e:
        print(f"  ERROR: Failed to download firmware: {e}")
        sys.exit(1)


async def main():
    parser = argparse.ArgumentParser(
        description="Flash Decent Espresso DE1 firmware over BLE"
    )
    parser.add_argument(
        "--file", "-f", type=Path, help="Path to firmware .dat file"
    )
    parser.add_argument(
        "--scan-only", action="store_true", help="Just scan for the DE1 and show info"
    )
    parser.add_argument(
        "--yes", "-y", action="store_true", help="Skip confirmation prompt"
    )
    parser.add_argument(
        "--timeout", type=float, default=SCAN_TIMEOUT,
        help=f"BLE scan timeout in seconds (default: {SCAN_TIMEOUT})"
    )
    parser.add_argument(
        "--address", "-a", type=str,
        help="BLE address/UUID of the DE1 (skip scanning)"
    )
    args = parser.parse_args()

    print("DE1 Firmware Updater")
    print("=" * 40)

    # Find DE1
    if args.address:
        address = args.address
        print(f"Using provided address: {address}")
    else:
        device = await scan_for_de1(timeout=args.timeout)
        if not device:
            print("\n  No DE1 found. Make sure:")
            print("  1. The DE1 is powered on (rear switch)")
            print("  2. No other device is connected to it (turn off old tablet)")
            print("  3. Bluetooth is enabled on this Mac")
            print("  4. This terminal has Bluetooth permission")
            print("     (System Settings → Privacy & Security → Bluetooth)")
            print("\n  TIP: Your DE1 may advertise as 'nRF5x' instead of 'DE1'.")
            print("  Run: python ble_find_de1.py  to find it, then use --address.")
            sys.exit(1)
        address = device

    # Connect
    print(f"\nConnecting...")
    async with BleakClient(address, timeout=20.0) as client:
        print(f"  Connected.")

        if args.scan_only:
            info = await read_machine_info(client)
            print("\nMachine info:")
            if "versions" in info:
                v = info["versions"]
                print(f"  BLE version:   {v.get('ble_version', '?')}")
                print(f"  FW version:    {v.get('fw_version', '?')}")
                print(f"  FW build:      {v.get('fw_build', '?')}")
                print(f"  HW version:    0x{v.get('hw_version', 0):08X}")
                print(f"  Raw:           {v.get('raw', '?')}")
            if "state" in info:
                print(f"  State:         {info['state']}")
                print(f"  Substate:      {info['substate']}")
            return

        # Get firmware file
        if args.file:
            fw_path = args.file
        else:
            fw_path = Path("/tmp/bootfwupdate.dat")
            download_firmware(fw_path)

        # Parse and validate
        try:
            fw = FirmwareFile(fw_path)
        except ValueError as e:
            print(f"\nERROR: {e}")
            sys.exit(1)

        # Upload
        success = await upload_firmware(client, fw, skip_confirm=args.yes)
        if not success:
            sys.exit(1)

    print("\nDone.")


if __name__ == "__main__":
    asyncio.run(main())
