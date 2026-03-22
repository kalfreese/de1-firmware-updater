#!/usr/bin/env python3
"""
Find the DE1 by trying to connect to every unnamed BLE device
and checking if it has the DE1 service UUID.

Also tries to retrieve the DE1 using CoreBluetooth's peripheral cache.
"""
import asyncio
import sys
from bleak import BleakClient, BleakScanner

DE1_SERVICE_UUID = "0000a000-0000-1000-8000-00805f9b34fb"

async def try_connect(address, name):
    """Try connecting to a device and check for DE1 service."""
    try:
        async with BleakClient(address, timeout=5.0) as client:
            services = client.services
            for service in services:
                if DE1_SERVICE_UUID in service.uuid.lower():
                    print(f"\n  *** FOUND DE1! ***")
                    print(f"  Name:    {name}")
                    print(f"  Address: {address}")
                    print(f"  Service: {service.uuid}")
                    return address
    except Exception:
        pass
    return None


async def main():
    # Step 1: Normal scan
    print("Step 1: Scanning for all BLE devices (15s)...")
    devices = await BleakScanner.discover(timeout=15)
    print(f"  Found {len(devices)} devices.")

    # Check if any have DE1 in name
    for d in devices:
        if d.name and "DE1" in d.name.upper():
            print(f"\n  *** FOUND DE1 by name: {d.name} [{d.address}] ***")
            return

    # Step 2: Try connecting to unnamed devices to check their services
    unnamed = [d for d in devices if not d.name or d.name == "(unnamed)"]
    print(f"\nStep 2: Probing {len(unnamed)} unnamed devices for DE1 service...")

    for i, d in enumerate(unnamed):
        sys.stdout.write(f"\r  Probing {i+1}/{len(unnamed)}: {d.address}...")
        sys.stdout.flush()
        result = await try_connect(d.address, d.name or "(unnamed)")
        if result:
            print(f"\n\nSave this address for the firmware updater:")
            print(f"  python ~/projects/de1-fw-update/de1_fw_update.py --address {result}")
            return

    # Step 3: Try connecting to ALL devices
    named = [d for d in devices if d.name and d.name != "(unnamed)"]
    print(f"\n\nStep 3: Probing {len(named)} named devices for DE1 service...")
    for i, d in enumerate(named):
        sys.stdout.write(f"\r  Probing {i+1}/{len(named)}: {d.name} [{d.address}]...")
        sys.stdout.flush()
        result = await try_connect(d.address, d.name)
        if result:
            print(f"\n\nSave this address for the firmware updater:")
            print(f"  python ~/projects/de1-fw-update/de1_fw_update.py --address {result}")
            return

    print("\n\nDE1 not found among any BLE devices.")
    print("The machine may not be advertising BLE at all.")
    print("Try: power cycle DE1 (rear switch), then run this again immediately.")

asyncio.run(main())
