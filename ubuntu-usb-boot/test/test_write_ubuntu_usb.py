"""检查参数、身份判断和写后核对。这些测试不打开物理磁盘。"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path


def load_module():
    path = Path(__file__).resolve().parents[1] / "write-ubuntu-usb.py"
    spec = importlib.util.spec_from_file_location("write_ubuntu_usb", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


MOD = load_module()


def good_info(**overrides):
    info = {
        "Number": 2,
        "FriendlyName": "USB DISK 3.0",
        "SerialNumber": "ABC123",
        "BusType": "USB",
        "IsSystem": False,
        "IsBoot": False,
        "IsReadOnly": False,
        "Size": 16 * 1024**3,
        "Path": r"\\?\usbstor#disk&ven_example",
        "UniqueId": r"USBSTOR\DISK&VEN_EXAMPLE",
        "PhysBusType": "USB",
        "PhysMediaType": "Unspecified",
        "PhysSerial": "ABC123",
        "WmiModel": "USB DISK 3.0",
        "WmiInterfaceType": "USB",
        "WmiMediaType": "Removable Media",
        "WmiSerial": "ABC123",
        "WmiDeviceID": r"\\.\PHYSICALDRIVE2",
        "WmiPNP": r"USBSTOR\DISK&VEN_EXAMPLE",
        "PartitionLetters": ["E"],
        "SystemDrive": "C:",
        "HostsSystemDrive": False,
    }
    info.update(overrides)
    return info


def good_spec(**overrides):
    values = {
        "disk_number": 2,
        "serial": None,
        "model": None,
        "size_min": 4 * 1024**3,
        "size_max": MOD.DEFAULT_SIZE_MAX,
        "iso_size": 4 * 1024**3,
    }
    values.update(overrides)
    return MOD.TargetSpec(**values)


def namespace(**overrides):
    values = {
        "iso": None,
        "sha256": None,
        "disk": 2,
        "serial": None,
        "model": None,
        "size_min": None,
        "size_max": None,
        "yes": False,
        "list": False,
        "dry_run": False,
        "verify_only": False,
        "log": None,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


class FakeOps:
    def __init__(self, info, *, fail_inventory_on=None, second_verify_ok=True, enable_error=None):
        self.info = info
        self.calls = []
        self.fail_inventory_on = fail_inventory_on
        self.second_verify_ok = second_verify_ok
        self.enable_error = enable_error
        self._inventory_count = 0
        self._verify_count = 0

    def list_disks(self):
        self.calls.append("list_disks")
        return [self.info]

    def inventory(self, disk_number):
        self.calls.append(("inventory", disk_number))
        self._inventory_count += 1
        if self.fail_inventory_on == self._inventory_count:
            raise MOD.SafetyError("盘已变化")
        return self.info

    def disable_automount(self):
        self.calls.append("disable_automount")

    def enable_automount(self):
        self.calls.append("enable_automount")
        if self.enable_error:
            raise MOD.SafetyError(self.enable_error)

    def lock_and_dismount(self, disk_number):
        self.calls.append(("lock_and_dismount", disk_number))

    def clear_disk(self, disk_number):
        self.calls.append(("clear_disk", disk_number))

    def write_image(self, disk_number, iso_path, iso_size):
        self.calls.append(("write_image", disk_number, iso_size))

    def verify_image(self, disk_number, iso_path, iso_size):
        self.calls.append(("verify_image", disk_number, iso_size))
        self._verify_count += 1
        if self._verify_count >= 2 and not self.second_verify_ok:
            return MOD.VerifyResult(False, True, False, True, False, "末尾 1 MiB 不一致")
        return MOD.VerifyResult(True, True, True, True, False, "模拟校验通过")

    def refresh_storage(self):
        self.calls.append("refresh_storage")

    def names(self):
        return [item[0] if isinstance(item, tuple) else item for item in self.calls]


class ParseTests(unittest.TestCase):
    def test_size_units(self):
        self.assertEqual(MOD.parse_size("1024"), 1024)
        self.assertEqual(MOD.parse_size("4K"), 4000)
        self.assertEqual(MOD.parse_size("4 KiB"), 4096)
        self.assertEqual(MOD.parse_size("1MiB"), 1024**2)
        self.assertEqual(MOD.parse_size("2TiB"), 2 * 1024**4)
        self.assertEqual(MOD.parse_size("120GB"), 120 * 1000**3)
        self.assertEqual(MOD.parse_size("120GiB"), 120 * 1024**3)
        self.assertEqual(MOD.parse_size("1.5GiB"), 3 * 2**29)
        for bad in ("0", "-1", "4.2.1GB", "GB", "约4G"):
            with self.assertRaises(ValueError):
                MOD.parse_size(bad)

    def test_list_has_no_target_defaults(self):
        args = MOD.parse_args(["--list"])
        self.assertTrue(args.list)
        self.assertIsNone(args.disk)
        self.assertIsNone(args.serial)
        self.assertIsNone(args.model)
        self.assertIsNone(args.sha256)
        self.assertFalse(args.yes)

    def test_write_requires_iso_and_disk(self):
        with self.assertRaises(SystemExit) as ctx:
            MOD.parse_args(["--disk", "2"])
        self.assertEqual(ctx.exception.code, 2)
        with self.assertRaises(SystemExit) as ctx:
            MOD.parse_args(["--iso", "image.iso"])
        self.assertEqual(ctx.exception.code, 2)

    def test_modes_are_exclusive_and_help_mentions_wipe(self):
        with self.assertRaises(SystemExit) as ctx:
            MOD.parse_args(["--list", "--dry-run"])
        self.assertEqual(ctx.exception.code, 2)
        help_text = MOD.build_parser().format_help()
        self.assertIn("清空", help_text)
        self.assertIn("--yes", help_text)
        with self.assertRaises(SystemExit) as ctx:
            MOD.parse_args(["--help"])
        self.assertEqual(ctx.exception.code, 0)

    def test_sha_and_confirm_alias(self):
        args = MOD.parse_args(
            ["--iso", "image.iso", "--disk", "2", "--sha256", "ab" * 32, "--confirm", "--dry-run"]
        )
        self.assertEqual(args.sha256, "ab" * 32)
        self.assertTrue(args.yes)
        self.assertTrue(args.dry_run)
        with self.assertRaises(SystemExit):
            MOD.parse_args(["--iso", "image.iso", "--disk", "2", "--sha256", "abc"])

    def test_linux_main_does_not_write(self):
        if sys.platform == "win32":
            self.skipTest("此检查只在非 Windows 上确认脚本会停住")
        self.assertEqual(MOD.main(["--list"]), 1)
        self.assertEqual(MOD.main(["--iso", "missing.iso", "--disk", "2", "--yes"]), 1)


class IdentityTests(unittest.TestCase):
    def test_accepts_optional_serial_and_model(self):
        MOD.validate_inventory(good_info(), good_spec())
        MOD.validate_inventory(good_info(), good_spec(serial="ab c123", model="usb disk"))

    def test_rejects_wrong_disk_bus_media_and_role(self):
        cases = [
            good_info(Number=3),
            good_info(BusType="SATA"),
            good_info(PhysBusType="RAID"),
            good_info(WmiInterfaceType="SCSI"),
            good_info(WmiMediaType="Fixed hard disk media"),
            good_info(IsSystem=True),
            good_info(IsBoot=True),
            good_info(IsReadOnly=True),
            good_info(HostsSystemDrive=True),
            good_info(PartitionLetters=["C"]),
            good_info(SystemDrive=""),
            good_info(WmiDeviceID=r"\\.\PHYSICALDRIVE9"),
            good_info(Path="PCI\\DISK", UniqueId="SCSI\\DISK", WmiPNP="PCI\\DISK"),
            good_info(Size=1024),
            good_info(Size=MOD.DEFAULT_SIZE_MAX + 1),
        ]
        for info in cases:
            with self.subTest(info=info):
                with self.assertRaises(MOD.SafetyError):
                    MOD.validate_inventory(info, good_spec())

    def test_optional_serial_and_model_must_match_when_given(self):
        with self.assertRaises(MOD.SafetyError):
            MOD.validate_inventory(good_info(), good_spec(serial="OTHER"))
        with self.assertRaises(MOD.SafetyError):
            MOD.validate_inventory(good_info(), good_spec(model="不存在的型号"))
        MOD.validate_inventory(good_info(SerialNumber="zzz", PhysSerial="abc123", WmiSerial=""), good_spec(serial="ABC123"))

    def test_system_volume_paths(self):
        self.assertTrue(MOD.is_system_volume_path("\\\\.\\C:", "C:"))
        self.assertTrue(MOD.is_system_volume_path("C:", "c"))
        self.assertFalse(MOD.is_system_volume_path("\\\\.\\E:", "C:"))
        self.assertFalse(MOD.is_system_volume_path("\\\\?\\Volume{1234}\\", "C:"))
        self.assertTrue(MOD.usable_volume_path("\\\\.\\E:"))
        self.assertTrue(MOD.usable_volume_path("\\\\?\\Volume{1234-abcd}\\"))
        self.assertFalse(MOD.usable_volume_path("E:"))
        self.assertFalse(MOD.usable_volume_path("E:\\"))

    def test_build_spec_uses_iso_size_and_default_max(self):
        spec = MOD.build_spec(namespace(disk=2, size_min=1024), 4 * 1024**3)
        self.assertEqual(spec.size_min, 4 * 1024**3)
        self.assertEqual(spec.size_max, MOD.DEFAULT_SIZE_MAX)
        self.assertIsNone(spec.serial)
        with self.assertRaises(MOD.SafetyError):
            MOD.build_spec(namespace(disk=2, size_max=1024), 4 * 1024**3)


class VerifyTests(unittest.TestCase):
    def head(self):
        buf = bytearray(MOD.MIB)
        buf[0:3] = b"\xeb\x63\x90"
        buf[510:512] = b"\x55\xaa"
        buf[512:520] = b"EFI PART"
        buf[528:532] = b"\x11\x22\x33\x44"
        return buf

    def test_exact_match(self):
        first = bytes(self.head())
        last = bytes([0x5A]) * MOD.MIB
        result = MOD.assess_verification(first, first, last, last)
        self.assertTrue(result.ok)
        self.assertTrue(result.mbr_match)
        self.assertTrue(result.last_match)
        self.assertTrue(result.first_mib_match)
        self.assertFalse(result.gpt_crc_only)

    def test_primary_gpt_crc_only_is_expected(self):
        iso = self.head()
        disk = bytearray(iso)
        disk[528:532] = b"\xaa\xbb\xcc\xdd"
        last = bytes(MOD.MIB)
        result = MOD.assess_verification(bytes(disk), bytes(iso), last, last)
        self.assertTrue(result.ok)
        self.assertTrue(result.mbr_match)
        self.assertTrue(result.gpt_crc_only)
        self.assertIn("528", result.message)

    def test_other_differences_fail(self):
        iso = self.head()
        last = bytes(MOD.MIB)
        mbr = bytearray(iso)
        mbr[0] = 0
        bad_mbr = MOD.assess_verification(bytes(mbr), bytes(iso), last, last)
        self.assertFalse(bad_mbr.ok)
        changed_last = bytearray(last)
        changed_last[-1] = 1
        bad_last = MOD.assess_verification(bytes(iso), bytes(iso), bytes(changed_last), last)
        self.assertFalse(bad_last.ok)
        neighbor = bytearray(iso)
        neighbor[527] = 9
        neighbor[528:532] = b"\xaa\xbb\xcc\xdd"
        bad_neighbor = MOD.assess_verification(bytes(neighbor), bytes(iso), last, last)
        self.assertFalse(bad_neighbor.ok)
        after = bytearray(iso)
        after[532] = 9
        bad_after = MOD.assess_verification(bytes(after), bytes(iso), last, last)
        self.assertFalse(bad_after.ok)

    def test_chunks_cover_aligned_image_and_reject_short_tail(self):
        payload = b"\x01" * 1024
        parts = list(MOD.iter_chunks(io.BytesIO(payload), 512))
        self.assertEqual(b"".join(parts), payload)
        with self.assertRaises(MOD.SafetyError):
            list(MOD.iter_chunks(io.BytesIO(b"\x02" * 100), 512))


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.iso = Path(self.tmp.name) / "ubuntu-24.04-live-server-amd64.iso"
        self.iso.write_bytes(b"\x00" * MOD.MIN_IMAGE_BYTES)

    def tearDown(self):
        self.tmp.cleanup()

    def run_write(self, ops, **overrides):
        payload = {"iso": str(self.iso), "disk": 2, "yes": True}
        payload.update(overrides)
        return MOD.run(namespace(**payload), ops, stdin_is_tty=False, read_confirm=lambda _prompt: "2")

    def test_yes_rechecks_immediately_before_write(self):
        ops = FakeOps(good_info())
        self.assertEqual(self.run_write(ops), 0)
        names = ops.names()
        self.assertEqual(
            names,
            [
                "inventory",
                "inventory",
                "disable_automount",
                "lock_and_dismount",
                "inventory",
                "clear_disk",
                "inventory",
                "write_image",
                "verify_image",
                "enable_automount",
                "refresh_storage",
                "verify_image",
            ],
        )
        self.assertEqual(names[names.index("write_image") - 1], "inventory")

    def test_noninteractive_without_yes_does_not_touch_disk(self):
        ops = FakeOps(good_info())

        def fail_prompt(_prompt):
            raise AssertionError("不应询问确认")

        with self.assertRaises(MOD.SafetyError):
            MOD.run(
                namespace(iso=str(self.iso), disk=2, yes=False),
                ops,
                stdin_is_tty=False,
                read_confirm=fail_prompt,
            )
        self.assertEqual(ops.names(), ["inventory"])

    def test_wrong_confirmation_does_not_write(self):
        ops = FakeOps(good_info())
        with self.assertRaises(MOD.SafetyError):
            MOD.run(
                namespace(iso=str(self.iso), disk=2, yes=False),
                ops,
                stdin_is_tty=True,
                read_confirm=lambda _prompt: "9",
            )
        self.assertNotIn("write_image", ops.names())
        self.assertNotIn("clear_disk", ops.names())

    def test_interactive_confirmation_must_echo_disk_number(self):
        ops = FakeOps(good_info())
        seen = {}

        def read_confirm(prompt):
            seen["prompt"] = prompt
            return "2"

        self.assertEqual(
            MOD.run(
                namespace(iso=str(self.iso), disk=2, yes=False),
                ops,
                stdin_is_tty=True,
                read_confirm=read_confirm,
            ),
            0,
        )
        self.assertIn("2", seen["prompt"])
        self.assertIn("删除", seen["prompt"])

    def test_identity_change_after_clear_does_not_write(self):
        ops = FakeOps(good_info(), fail_inventory_on=4)
        with self.assertRaises(MOD.SafetyError) as ctx:
            self.run_write(ops)
        self.assertIn("分区表已经清除", str(ctx.exception))
        self.assertIn("clear_disk", ops.names())
        self.assertNotIn("write_image", ops.names())
        self.assertIn("enable_automount", ops.names())

    def test_identity_change_before_any_wipe(self):
        ops = FakeOps(good_info(), fail_inventory_on=2)
        with self.assertRaises(MOD.SafetyError):
            self.run_write(ops)
        self.assertNotIn("clear_disk", ops.names())
        self.assertNotIn("write_image", ops.names())
        self.assertNotIn("disable_automount", ops.names())

    def test_dry_run_and_verify_only_do_not_write(self):
        dry = FakeOps(good_info())
        self.assertEqual(self.run_write(dry, dry_run=True, yes=False), 0)
        self.assertEqual(dry.names(), ["inventory"])
        verify = FakeOps(good_info())
        self.assertEqual(self.run_write(verify, verify_only=True, yes=False), 0)
        self.assertEqual(verify.names(), ["inventory", "verify_image"])

    def test_sha256_mismatch_happens_before_inventory(self):
        ops = FakeOps(good_info())
        digest = hashlib.sha256(self.iso.read_bytes()).hexdigest()
        self.assertEqual(MOD.sha256_file(str(self.iso)), digest)
        with self.assertRaises(MOD.SafetyError):
            self.run_write(ops, sha256="00" * 32)
        self.assertEqual(ops.names(), [])

    def test_second_verify_failure_and_automount_restore(self):
        bad = FakeOps(good_info(), second_verify_ok=False)
        with self.assertRaises(MOD.SafetyError):
            self.run_write(bad)
        self.assertIn("write_image", bad.names())
        restore = FakeOps(good_info(), enable_error="模拟失败")
        with self.assertRaises(MOD.SafetyError) as ctx:
            self.run_write(restore)
        self.assertIn("自动挂载没有恢复", str(ctx.exception))

    def test_list_and_tiny_iso(self):
        ops = FakeOps(good_info())
        self.assertEqual(MOD.run(namespace(list=True), ops, stdin_is_tty=False, read_confirm=lambda _p: ""), 0)
        self.assertIn("list_disks", ops.names())
        tiny = Path(self.tmp.name) / "tiny.iso"
        tiny.write_bytes(b"\0" * 100)
        with self.assertRaises(MOD.SafetyError):
            MOD.stat_iso(str(tiny))
        odd = Path(self.tmp.name) / "odd.iso"
        odd.write_bytes(b"\0" * (MOD.MIN_IMAGE_BYTES + 1))
        with self.assertRaises(MOD.SafetyError):
            MOD.stat_iso(str(odd))


class CommandTests(unittest.TestCase):
    def test_commands_use_the_given_disk_and_not_offline(self):
        inventory = MOD.inventory_command(3)
        volume = MOD.volume_command(3)
        clear = MOD.clear_command(3)
        listing = MOD.list_command()
        for command in (inventory, volume, clear, listing):
            self.assertNotIn("Set-Disk", command)
            self.assertNotIn("scrub", command)
        self.assertIn("$n = 3", inventory)
        self.assertIn("$n = 3", volume)
        self.assertIn("Clear-Disk -Number 3", clear)
        self.assertIn("$paths.Add('\\\\.\\' + $p.DriveLetter + ':')", volume)
        self.assertIn("Write-Output '[]'", listing)

    def test_json_parser_ignores_surrounding_text(self):
        self.assertEqual(MOD.parse_ps_json('log\n{"Number": 2}\n尾部'), {"Number": 2})
        self.assertEqual(MOD.parse_ps_json("[]"), [])


class RepositoryTests(unittest.TestCase):
    def test_sources_do_not_keep_a_fixed_target(self):
        script = (Path(__file__).resolve().parents[1] / "write-ubuntu-usb.py").read_text(encoding="utf-8")
        for needle in ("EXPECTED_SERIAL", "EXPECTED_DISK", "ISO_PATH =", "ISO_SHA256 =", "Set-Disk", "IsOffline", "PHYSICALDRIVE1"):
            self.assertNotIn(needle, script)
        listed = MOD.parse_args(["--list"])
        self.assertIsNone(listed.disk)
        self.assertIsNone(listed.serial)
        self.assertIsNone(listed.sha256)


if __name__ == "__main__":
    unittest.main()
