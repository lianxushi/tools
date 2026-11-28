#!/usr/bin/env python3
"""在 Windows 上把 Ubuntu Server 的 live-server ISO 按原始映像写入可移动 USB。

写入与 dd 把混合 ISO 整段复制到物理磁盘相同：从偏移 0 覆盖到镜像末尾，并在结束时刷盘。
本脚本用 Win32 WriteFile 完成这件事，不调用某个固定路径下的 dd.exe，也不调用 Rufus。

不会把磁盘编号、序列号、型号、ISO 路径或 SHA256 写死。每次运行都由参数指定目标，
并在真正动磁盘之前再查一次编号、USB 总线、可移动介质、容量范围，以及可选的序列号和型号。
可移动磁盘通常不能被设为脱机，因此这里改为锁定并卸载该磁盘上的卷。
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Callable, Iterator


IS_WINDOWS = sys.platform == "win32"

CHUNK = 4 * 1024 * 1024
MIB = 1024 * 1024
MBR_LEN = 512
# 主 GPT 头从 LBA 1（字节 512）开始，头内 CRC32 在偏移 16，合起来是磁盘偏移 528。
GPT_CRC_OFFSET = 528
GPT_CRC_LEN = 4
MIN_IMAGE_BYTES = 2 * MIB
DEFAULT_SIZE_MAX = 2 * 1024**4
PROGRESS_BYTES = 64 * 1024 * 1024

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x80
FILE_FLAG_WRITE_THROUGH = 0x80000000
FILE_BEGIN = 0
FSCTL_LOCK_VOLUME = 0x00090018
FSCTL_DISMOUNT_VOLUME = 0x00090020
IOCTL_DISK_UPDATE_PROPERTIES = 0x00070140
MEM_COMMIT = 0x1000
MEM_RESERVE = 0x2000
MEM_RELEASE = 0x8000
PAGE_READWRITE = 0x04

_SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)([KMGT]I?B?)?$", re.IGNORECASE)
_UNITS = {
    "": 1,
    "B": 1,
    "K": 1000,
    "KB": 1000,
    "KIB": 1024,
    "M": 1000**2,
    "MB": 1000**2,
    "MIB": 1024**2,
    "G": 1000**3,
    "GB": 1000**3,
    "GIB": 1024**3,
    "T": 1000**4,
    "TB": 1000**4,
    "TIB": 1024**4,
}

kernel32 = None
_log_path: str | None = None
_log_failed = False


class SafetyError(Exception):
    """拒绝写入，或写入过程中必须停下来的错误。"""


@dataclass(frozen=True)
class TargetSpec:
    disk_number: int
    serial: str | None
    model: str | None
    size_min: int
    size_max: int
    iso_size: int


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    mbr_match: bool
    last_match: bool
    first_mib_match: bool
    gpt_crc_only: bool
    message: str


def configure_log(path: str | None) -> None:
    global _log_path, _log_failed
    _log_path = path
    _log_failed = False


def log(msg: str) -> None:
    global _log_failed
    line = time.strftime("%Y-%m-%d %H:%M:%S") + " " + msg
    print(line, flush=True)
    if not _log_path or _log_failed:
        return
    try:
        parent = os.path.dirname(_log_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(_log_path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError as exc:
        _log_failed = True
        print(f"无法写日志 {_log_path}：{exc}", flush=True)


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def parse_size(text: str) -> int:
    """把容量参数换成字节。纯数字是字节；KB/MB/GB/TB 按 1000 进位，KiB/MiB/GiB/TiB 按 1024。"""
    cleaned = text.strip().replace(" ", "").replace("_", "")
    match = _SIZE_RE.fullmatch(cleaned)
    if match is None:
        raise ValueError(f"无法解析容量：{text}")
    unit = (match.group(2) or "").upper()
    if unit not in _UNITS:
        raise ValueError(f"无法解析容量单位：{text}")
    value = (Decimal(match.group(1)) * Decimal(_UNITS[unit])).to_integral_value(rounding=ROUND_HALF_UP)
    if value <= 0 or value > 2**62:
        raise ValueError(f"容量超出允许范围：{text}")
    return int(value)


def _disk_arg(text: str) -> int:
    if not text.isdigit():
        raise argparse.ArgumentTypeError("磁盘编号必须是非负整数")
    value = int(text)
    if value > 255:
        raise argparse.ArgumentTypeError("磁盘编号必须在 0 到 255 之间")
    return value


def _size_arg(text: str) -> int:
    try:
        return parse_size(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _sha_arg(text: str) -> str:
    value = text.strip().lower()
    if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise argparse.ArgumentTypeError("--sha256 必须是 64 位十六进制，不要带空格或文件名")
    return value


def _non_empty(text: str) -> str:
    value = text.strip()
    if not value:
        raise argparse.ArgumentTypeError("不能是空白")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="write-ubuntu-usb.py",
        description=(
            "在 Windows 上把 Ubuntu Server live-server ISO 按原始映像写入一支可移动 USB。"
            "写入会清空目标盘上的全部分区。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例（先 --list，磁盘编号以当时输出为准；下面的 2 只是例子）：\n"
            "  py -3 write-ubuntu-usb.py --list\n"
            "  py -3 write-ubuntu-usb.py --iso .\\ubuntu-24.04-live-server-amd64.iso --disk 2 --dry-run\n"
            "  py -3 write-ubuntu-usb.py --iso .\\ubuntu-24.04-live-server-amd64.iso "
            "--sha256 <64位十六进制> --disk 2 --serial <序列号> --model <型号片段>\n"
            "  py -3 write-ubuntu-usb.py --iso .\\ubuntu-24.04-live-server-amd64.iso --disk 2 --yes\n"
            "\n"
            "没有 --yes 时，必须在交互终端输入磁盘编号才会写入。写错盘会清空那块盘。\n"
            "若 Windows 弹出格式化对话框，选择取消。"
        ),
    )
    parser.add_argument("--iso", help="官方 Ubuntu Server live-server ISO 的路径")
    parser.add_argument("--sha256", type=_sha_arg, help="可选。与发布目录里 SHA256SUMS 的 64 位十六进制对照")
    parser.add_argument("--disk", type=_disk_arg, help="目标磁盘编号。先用 --list 查看，没有默认值")
    parser.add_argument("--serial", type=_non_empty, help="可选。与磁盘序列号比对，忽略大小写和空白")
    parser.add_argument("--model", type=_non_empty, help="可选。名称或型号里必须包含的一段文字，忽略大小写")
    parser.add_argument("--size-min", type=_size_arg, help="容量下限，默认是 ISO 大小。例如 100GiB 或 100GB")
    parser.add_argument("--size-max", type=_size_arg, help="容量上限，默认 2 TiB。例如 128GiB")
    parser.add_argument(
        "--yes",
        "--confirm",
        action="store_true",
        dest="yes",
        help="确认清空目标 USB 并写入。不加时，必须在交互终端输入磁盘编号",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--list", action="store_true", help="列出磁盘后退出，不写入")
    mode.add_argument("--dry-run", action="store_true", help="只做身份检查，不清空、不写入")
    mode.add_argument("--verify-only", action="store_true", help="不写入，只把磁盘上的映像与 ISO 核对")
    parser.add_argument("--log", help="日志路径。默认写到系统临时目录的 ubuntu-usb-boot.log")
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.list:
        if not args.iso:
            parser.error("除 --list 外必须用 --iso 指定镜像")
        if args.disk is None:
            parser.error("除 --list 外必须用 --disk 指定目标磁盘编号（先运行 --list）")
    if args.size_min is not None and args.size_max is not None and args.size_min > args.size_max:
        parser.error("--size-min 不能大于 --size-max")
    return args


def require_disk_number(disk_number: int) -> None:
    if isinstance(disk_number, bool) or not isinstance(disk_number, int):
        raise SafetyError("磁盘编号必须是整数。")
    if disk_number < 0 or disk_number > 255:
        raise SafetyError("磁盘编号必须在 0 到 255 之间。")


def physical_drive_path(disk_number: int) -> str:
    require_disk_number(disk_number)
    return f"\\\\.\\PHYSICALDRIVE{disk_number}"


def format_bytes(size: int) -> str:
    size = int(size)
    if size < 1024:
        return f"{size} 字节"
    gib = size / (1024**3)
    return f"{size} 字节（约 {gib:.2f} GiB）"


def normalize_drive(drive: str) -> str:
    text = str(drive).strip().upper().rstrip("\\")
    if text.endswith(":"):
        text = text[:-1]
    if len(text) == 1 and text.isalpha():
        return text
    return ""


def is_system_volume_path(path: str, system_drive: str) -> bool:
    letter = normalize_drive(system_drive)
    if not letter:
        return False
    compact = path.strip().upper().replace("/", "\\").rstrip("\\")
    drive = letter + ":"
    if compact == drive:
        return True
    prefix, separator, tail = compact.rpartition("\\")
    if separator and tail == drive and prefix in {"\\\\.", "\\\\?"}:
        return True
    return False


def assert_partitions_not_system(letters: list[Any], system_drive: str) -> None:
    system = normalize_drive(system_drive)
    if not system:
        raise SafetyError("没能识别系统盘符，拒绝写入。")
    found = {normalize_drive(str(item)) for item in letters}
    if system in found:
        raise SafetyError(f"目标磁盘含有系统盘符 {system}:，拒绝写入。")


def as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().casefold() in {"true", "1", "yes"}
    return bool(value)


def as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _norm_serial(value: Any) -> str:
    return "".join(str(value or "").split()).casefold()


def serial_matches(info: dict[str, Any], serial: str) -> bool:
    wanted = _norm_serial(serial)
    if not wanted:
        return False
    found = {
        _norm_serial(info.get("SerialNumber")),
        _norm_serial(info.get("PhysSerial")),
        _norm_serial(info.get("WmiSerial")),
    }
    return wanted in found


def model_matches(info: dict[str, Any], model: str) -> bool:
    haystack = " ".join(
        [
            str(info.get("FriendlyName") or ""),
            str(info.get("WmiModel") or ""),
        ]
    ).casefold()
    return model.casefold() in haystack


def validate_inventory(info: dict[str, Any], spec: TargetSpec) -> None:
    """写入前的身份检查。任何一项不符都拒绝，不改磁盘。"""
    try:
        number = int(info.get("Number"))
        size = int(info.get("Size") or 0)
    except (TypeError, ValueError) as exc:
        raise SafetyError(f"磁盘清单缺少编号或容量：{exc}") from exc
    if number != spec.disk_number:
        raise SafetyError(f"磁盘编号是 {number}，与指定的 {spec.disk_number} 不一致。")
    for name in ("BusType", "PhysBusType", "WmiInterfaceType"):
        value = str(info.get(name) or "")
        if value.upper() != "USB":
            raise SafetyError(f"{name} 不是 USB（实际为 {value or '空'}）。只允许写入 USB 磁盘。")
    media = str(info.get("WmiMediaType") or "")
    if "REMOVABLE" not in media.upper():
        raise SafetyError(
            f"介质类型是「{media or '空'}」，不是可移动介质。"
            "U 盘盒中的固定硬盘会被拒绝。Win32_DiskDrive.MediaType 需要包含 Removable。"
        )
    blob = " ".join(
        [
            str(info.get("Path") or ""),
            str(info.get("UniqueId") or ""),
            str(info.get("WmiPNP") or ""),
        ]
    ).upper()
    if "USBSTOR" not in blob and "USB" not in blob:
        raise SafetyError("磁盘路径里没有 USB 或 USBSTOR，拒绝写入。")
    expected_id = physical_drive_path(spec.disk_number).upper()
    actual_id = str(info.get("WmiDeviceID") or "").upper().rstrip("\\")
    if actual_id != expected_id:
        raise SafetyError(f"设备路径是 {info.get('WmiDeviceID')}，与磁盘编号 {spec.disk_number} 不一致。")
    if as_bool(info.get("IsReadOnly")):
        raise SafetyError("磁盘是只读的，拒绝写入。")
    if as_bool(info.get("IsSystem")) or as_bool(info.get("IsBoot")):
        raise SafetyError("该磁盘是系统盘或启动盘，拒绝写入。")
    if as_bool(info.get("HostsSystemDrive")):
        raise SafetyError("该磁盘包含当前系统所在的分区，拒绝写入。")
    assert_partitions_not_system(as_list(info.get("PartitionLetters")), str(info.get("SystemDrive") or ""))
    if size < spec.iso_size:
        raise SafetyError(f"磁盘容量 {size} 字节小于 ISO {spec.iso_size} 字节，映像放不下。")
    if size < spec.size_min or size > spec.size_max:
        raise SafetyError(f"磁盘容量 {size} 字节不在允许范围 {spec.size_min} 至 {spec.size_max}。")
    if spec.serial and not serial_matches(info, spec.serial):
        raise SafetyError(
            "序列号不匹配。要求 "
            f"{spec.serial}，磁盘报告 "
            f"{info.get('SerialNumber')} / {info.get('PhysSerial')} / {info.get('WmiSerial')}。"
        )
    if spec.model and not model_matches(info, spec.model):
        raise SafetyError(
            f"型号不匹配。要求包含「{spec.model}」，"
            f"实际名称「{info.get('FriendlyName')}」，WMI 型号「{info.get('WmiModel')}」。"
        )


def build_spec(args: argparse.Namespace, iso_size: int) -> TargetSpec:
    size_min = iso_size if args.size_min is None else args.size_min
    size_max = DEFAULT_SIZE_MAX if args.size_max is None else args.size_max
    if args.size_min is not None and args.size_min < iso_size:
        log(f"给出的容量下限小于 ISO（{iso_size} 字节），实际下限按 ISO 大小计算。")
        size_min = iso_size
    if size_min > size_max:
        raise SafetyError(f"容量下限 {size_min} 大于上限 {size_max}。请调整 --size-min 和 --size-max。")
    if iso_size > size_max:
        raise SafetyError(f"ISO 大小 {iso_size} 超过允许的磁盘上限 {size_max}。请提高 --size-max。")
    return TargetSpec(
        disk_number=args.disk,
        serial=args.serial,
        model=args.model,
        size_min=size_min,
        size_max=size_max,
        iso_size=iso_size,
    )


def stat_iso(path: str) -> int:
    if not os.path.isfile(path):
        raise SafetyError(f"找不到 ISO 文件：{path}")
    size = os.path.getsize(path)
    if size < MIN_IMAGE_BYTES:
        raise SafetyError(f"ISO 只有 {size} 字节，至少需要 {MIN_IMAGE_BYTES} 字节才能核对开头和末尾各 1 MiB。")
    if size % 512 != 0:
        raise SafetyError(f"ISO 大小 {size} 不是 512 字节的整数倍，不能按扇区原样写入。")
    return size


def warn_iso_name(path: str) -> None:
    name = os.path.basename(path).lower()
    if "ubuntu" in name and "live-server" in name:
        return
    log("警告：文件名不像 Ubuntu Server 的 live-server 镜像。仍会按原始映像写入你指定的文件。")


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    total = os.path.getsize(path)
    read = 0
    with open(path, "rb") as handle:
        while True:
            block = handle.read(MIB)
            if not block:
                break
            digest.update(block)
            read += len(block)
            if read == total or read % (256 * MIB) == 0:
                log(f"SHA256 已读取 {read}/{total} 字节")
    return digest.hexdigest()


def iter_chunks(source: Any, chunk_size: int = CHUNK) -> Iterator[bytes]:
    while True:
        data = source.read(chunk_size)
        if not data:
            break
        if len(data) % 512 != 0:
            raise SafetyError(f"读到长度为 {len(data)} 的块，不是 512 字节的整数倍，已停止。")
        yield data


def format_target_summary(info: dict[str, Any]) -> str:
    return (
        f"磁盘 {info.get('Number')}：{info.get('FriendlyName') or '（无名称）'}，"
        f"序列号 {info.get('SerialNumber') or '（空）'}，"
        f"总线 {info.get('BusType')}，介质 {info.get('WmiMediaType')}，"
        f"容量 {format_bytes(int(info.get('Size') or 0))}，"
        f"设备 {info.get('WmiDeviceID')}"
    )


def format_disk_table(disks: list[dict[str, Any]]) -> str:
    if not disks:
        return "没有枚举到磁盘。"
    lines = ["编号  总线  介质  容量  系统/启动  名称  序列号"]
    for disk in disks:
        flags = []
        if as_bool(disk.get("IsSystem")):
            flags.append("系统")
        if as_bool(disk.get("IsBoot")):
            flags.append("启动")
        lines.append(
            "  ".join(
                [
                    str(disk.get("Number")),
                    str(disk.get("BusType") or ""),
                    str(disk.get("WmiMediaType") or ""),
                    format_bytes(int(disk.get("Size") or 0)),
                    ",".join(flags) if flags else "-",
                    str(disk.get("FriendlyName") or ""),
                    str(disk.get("SerialNumber") or ""),
                ]
            )
        )
    return "\n".join(lines)


def confirmation_prompt(info: dict[str, Any]) -> str:
    number = int(info["Number"])
    return (
        f"即将清空并覆写 {info.get('WmiDeviceID')}（{info.get('FriendlyName') or '（无名称）'}，"
        f"{format_bytes(int(info.get('Size') or 0))}）。该 USB 上的数据会被全部删除。\n"
        f"要继续，请输入磁盘编号 {number} 后回车："
    )


def ensure_confirmed(
    info: dict[str, Any],
    *,
    assume_yes: bool,
    stdin_is_tty: bool,
    read_confirm: Callable[[str], str],
) -> None:
    disk_number = int(info["Number"])
    if assume_yes:
        log(f"已指定 --yes，将清空磁盘 {disk_number}（{info.get('WmiDeviceID')}）并写入映像。")
        return
    if not stdin_is_tty:
        raise SafetyError("标准输入不是交互终端，无法询问确认。要写入必须显式加上 --yes。这次未写入。")
    answer = read_confirm(confirmation_prompt(info))
    if answer is None or answer.strip() != str(disk_number):
        raise SafetyError(f"未输入磁盘编号 {disk_number}，已中止。未写入。")
    log(f"已交互确认磁盘 {disk_number}。")


def mismatch_spans(left: bytes, right: bytes, limit: int = 8) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    index = 0
    length = min(len(left), len(right))
    while index < length and len(spans) < limit:
        if left[index] == right[index]:
            index += 1
            continue
        start = index
        while index < length and left[index] != right[index]:
            index += 1
        spans.append((start, index))
    if len(left) != len(right) and len(spans) < limit:
        spans.append((length, max(len(left), len(right))))
    return spans


def _span_text(disk: bytes, iso: bytes) -> str:
    parts = []
    for start, end in mismatch_spans(disk, iso):
        window = disk[start:min(end, start + 8)]
        iso_window = iso[start:min(end, start + 8)]
        parts.append(f"偏移 {start}-{end} 磁盘 {window.hex()} ISO {iso_window.hex()}")
    return "，".join(parts) if parts else "无差异明细"


def only_crc_difference(disk: bytes, iso: bytes) -> bool:
    if len(disk) != len(iso) or len(disk) < GPT_CRC_OFFSET + GPT_CRC_LEN:
        return False
    return mismatch_spans(disk, iso) == [(GPT_CRC_OFFSET, GPT_CRC_OFFSET + GPT_CRC_LEN)]


def assess_verification(first_disk: bytes, first_iso: bytes, last_disk: bytes, last_iso: bytes) -> VerifyResult:
    """核对开头 MBR 和镜像范围内最后 1 MiB。仅偏移 528 的 4 字节不同时视为 Windows 重写了主 GPT CRC。"""
    if len(first_disk) != len(first_iso) or len(first_disk) < MIB or len(last_disk) != MIB or len(last_iso) != MIB:
        return VerifyResult(False, False, False, False, False, "读取长度不足 1 MiB，无法核对。")
    mbr_match = first_disk[:MBR_LEN] == first_iso[:MBR_LEN]
    last_match = last_disk == last_iso
    first_match = first_disk == first_iso
    crc_only = (not first_match) and mbr_match and only_crc_difference(first_disk, first_iso)
    if mbr_match and last_match and (first_match or crc_only):
        if crc_only:
            message = (
                "开头 MBR 与末尾 1 MiB 与 ISO 一致。"
                "主 GPT 头 CRC（磁盘偏移 528 起的 4 字节）不同："
                f"磁盘 {first_disk[GPT_CRC_OFFSET:GPT_CRC_OFFSET + GPT_CRC_LEN].hex()}，"
                f"ISO {first_iso[GPT_CRC_OFFSET:GPT_CRC_OFFSET + GPT_CRC_LEN].hex()}。"
                "这是 Windows 枚举磁盘时重写主 GPT CRC 的预期现象。"
            )
        else:
            message = "开头 MBR、开头 1 MiB 与末尾 1 MiB 均与 ISO 一致。"
        return VerifyResult(True, True, True, first_match, crc_only, message)
    details = []
    if not mbr_match:
        details.append("开头 MBR 不一致 " + _span_text(first_disk[:MBR_LEN], first_iso[:MBR_LEN]))
    if not last_match:
        details.append("末尾 1 MiB 不一致 " + _span_text(last_disk, last_iso))
    if mbr_match and last_match and not first_match:
        details.append("开头 1 MiB 在 MBR 之外还有差异，不能当成仅主 GPT CRC 被改写 " + _span_text(first_disk, first_iso))
    return VerifyResult(False, mbr_match, last_match, first_match, False, "；".join(details))


def require_identity(ops: Any, spec: TargetSpec) -> dict[str, Any]:
    info = ops.inventory(spec.disk_number)
    validate_inventory(info, spec)
    return info


def run(
    args: argparse.Namespace,
    ops: Any,
    *,
    stdin_is_tty: bool,
    read_confirm: Callable[[str], str],
) -> int:
    if args.list:
        table = format_disk_table(ops.list_disks())
        log("已列出本机磁盘。编号会随插拔变化，写入前请再运行一次 --list。\n" + table)
        return 0

    iso_size = stat_iso(args.iso)
    warn_iso_name(args.iso)
    if args.sha256:
        log("开始计算 ISO 的 SHA256。")
        actual = sha256_file(args.iso)
        if actual != args.sha256:
            raise SafetyError(f"SHA256 不一致。实际 {actual}，期望 {args.sha256}。未写入。")
        log("SHA256 与期望值一致。")
    else:
        log("未提供 --sha256，跳过哈希校验。建议与 Ubuntu 发布的 SHA256SUMS 对照。")

    spec = build_spec(args, iso_size)
    info = require_identity(ops, spec)
    log(format_target_summary(info))
    log(
        f"容量范围：{format_bytes(spec.size_min)} 至 {format_bytes(spec.size_max)}。"
        f"可选序列号：{spec.serial or '未要求'}。可选型号：{spec.model or '未要求'}。"
    )
    if args.dry_run:
        log("演练通过：目标盘符合条件。未清空，也未写入。")
        return 0
    if args.verify_only:
        result = ops.verify_image(spec.disk_number, args.iso, spec.iso_size)
        log(result.message)
        if not result.ok:
            raise SafetyError("校验未通过。")
        return 0

    ensure_confirmed(info, assume_yes=args.yes, stdin_is_tty=stdin_is_tty, read_confirm=read_confirm)
    automount_off = False
    automount_error: Exception | None = None
    try:
        # 确认之后、以及清空和写入的前一刻都再查一次。此间如果换过 USB，编号可能被另一块盘占用。
        info = require_identity(ops, spec)
        log("开始动磁盘前复查通过：" + format_target_summary(info))
        if stat_iso(args.iso) != iso_size:
            raise SafetyError("ISO 大小在确认后发生了变化。未写入。")
        ops.disable_automount()
        automount_off = True
        ops.lock_and_dismount(spec.disk_number)
        require_identity(ops, spec)
        log("即将清除目标磁盘的分区表。")
        ops.clear_disk(spec.disk_number)
        try:
            require_identity(ops, spec)
        except SafetyError as exc:
            raise SafetyError(f"分区表已经清除，但写入前的复查没有通过，因此没有写入映像。原因：{exc}") from exc
        log("清空后、写入前再次复查通过。")
        if stat_iso(args.iso) != iso_size:
            raise SafetyError("ISO 大小在清空磁盘后发生了变化。磁盘分区表已清除，但映像未写入。")
        ops.write_image(spec.disk_number, args.iso, iso_size)
        result = ops.verify_image(spec.disk_number, args.iso, iso_size)
        log(result.message)
        if not result.ok:
            raise SafetyError("写入后校验失败。请不要格式化该磁盘，确认目标后重新运行。")
    finally:
        if automount_off:
            try:
                ops.enable_automount()
                log("已重新打开自动挂载。")
            except Exception as exc:
                automount_error = exc
                log(
                    "警告：未能重新打开自动挂载。"
                    "请在管理员终端执行 mountvol /E ，并在 diskpart 中执行 automount enable。"
                    f"详情：{exc}"
                )
    try:
        ops.refresh_storage()
    except Exception as exc:
        log(f"警告：刷新存储缓存失败：{exc}")
    try:
        again = ops.verify_image(spec.disk_number, args.iso, iso_size)
    except Exception as exc:
        log(f"警告：刷新后的第二次校验没能读盘：{exc}")
    else:
        log("刷新后再次校验：" + again.message)
        if not again.ok:
            raise SafetyError("刷新磁盘后的校验失败。开头 MBR 或末尾 1 MiB 与 ISO 不一致。")
    if automount_error is not None:
        raise SafetyError(
            "映像已写入并通过校验，但自动挂载没有恢复。"
            "请手动执行 mountvol /E ，并在 diskpart 中执行 automount enable。"
        )
    log("完成。若 Windows 弹出格式化磁盘的对话框，请选择取消。")
    return 0


def inventory_command(disk_number: int) -> str:
    require_disk_number(disk_number)
    return f"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$n = {disk_number}
$disk = Get-Disk -Number $n
$phys = Get-PhysicalDisk | Where-Object {{ $_.DeviceId -eq [string]$n }}
$wmi = Get-CimInstance Win32_DiskDrive | Where-Object {{ $_.Index -eq $n }}
$sysDrive = [string]$env:SystemDrive
$sysLetter = $sysDrive.TrimEnd('\\').TrimEnd(':')
$letters = @()
$parts = @(Get-Partition -DiskNumber $n -ErrorAction SilentlyContinue)
foreach ($p in $parts) {{
  if ($p.DriveLetter) {{ $letters += [string]$p.DriveLetter }}
}}
$hostsSystem = $false
if ($sysLetter -and ($letters -contains $sysLetter)) {{ $hostsSystem = $true }}
[pscustomobject]@{{
  Number = [int]$disk.Number
  FriendlyName = [string]$disk.FriendlyName
  SerialNumber = $(if ($disk.SerialNumber) {{ $disk.SerialNumber.Trim() }} else {{ '' }})
  BusType = [string]$disk.BusType
  IsSystem = [bool]$disk.IsSystem
  IsBoot = [bool]$disk.IsBoot
  IsReadOnly = [bool]$disk.IsReadOnly
  Size = [int64]$disk.Size
  Path = [string]$disk.Path
  UniqueId = [string]$disk.UniqueId
  PhysBusType = [string]$phys.BusType
  PhysMediaType = [string]$phys.MediaType
  PhysSerial = $(if ($phys.SerialNumber) {{ $phys.SerialNumber.Trim() }} else {{ '' }})
  WmiModel = [string]$wmi.Model
  WmiInterfaceType = [string]$wmi.InterfaceType
  WmiMediaType = [string]$wmi.MediaType
  WmiSerial = $(if ($wmi.SerialNumber) {{ $wmi.SerialNumber.Trim() }} else {{ '' }})
  WmiDeviceID = [string]$wmi.DeviceID
  WmiPNP = [string]$wmi.PNPDeviceID
  PartitionLetters = @($letters)
  SystemDrive = $sysDrive
  HostsSystemDrive = [bool]$hostsSystem
}} | ConvertTo-Json -Compress
"""


def volume_command(disk_number: int) -> str:
    require_disk_number(disk_number)
    return f"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$n = {disk_number}
$sysDrive = [string]$env:SystemDrive
$paths = New-Object System.Collections.Generic.List[string]
$letters = New-Object System.Collections.Generic.List[string]
$parts = @(Get-Partition -DiskNumber $n -ErrorAction SilentlyContinue)
foreach ($p in $parts) {{
  if ($p.DriveLetter) {{
    $letters.Add([string]$p.DriveLetter)
    $paths.Add('\\\\.\\' + $p.DriveLetter + ':')
  }}
  foreach ($ap in @($p.AccessPaths)) {{
    if ($ap) {{ $paths.Add($ap.TrimEnd('\\')) }}
  }}
}}
[pscustomobject]@{{
  SystemDrive = $sysDrive
  Letters = @($letters | Select-Object -Unique)
  Paths = @($paths | Select-Object -Unique)
}} | ConvertTo-Json -Compress
"""


def clear_command(disk_number: int) -> str:
    require_disk_number(disk_number)
    return f"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Clear-Disk -Number {disk_number} -RemoveData -RemoveOEM -Confirm:$false
Write-Output 'cleared'
"""


def list_command() -> str:
    return """
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$wmi = @(Get-CimInstance Win32_DiskDrive)
$rows = foreach ($d in @(Get-Disk)) {
  $w = $wmi | Where-Object { $_.Index -eq $d.Number }
  [pscustomobject]@{
    Number = [int]$d.Number
    FriendlyName = [string]$d.FriendlyName
    SerialNumber = $(if ($d.SerialNumber) { $d.SerialNumber.Trim() } else { '' })
    BusType = [string]$d.BusType
    WmiMediaType = [string]$w.MediaType
    Size = [int64]$d.Size
    IsSystem = [bool]$d.IsSystem
    IsBoot = [bool]$d.IsBoot
  }
}
if (-not $rows) {
  Write-Output '[]'
} else {
  @($rows) | ConvertTo-Json -Compress
}
"""


def usable_volume_path(path: str) -> bool:
    upper = path.strip().upper().rstrip("\\")
    if upper.startswith("\\\\.\\") and upper.endswith(":") and len(upper) >= 6:
        return True
    if upper.startswith("\\\\?\\VOLUME{"):
        return True
    return False


def parse_ps_json(text: str) -> Any:
    raw = text.strip().lstrip("\ufeff")
    starts = [index for index in (raw.find("{"), raw.find("[")) if index >= 0]
    if not starts:
        raise SafetyError("PowerShell 没有返回 JSON：" + raw[:400])
    try:
        data, _end = json.JSONDecoder().raw_decode(raw[min(starts) :])
    except json.JSONDecodeError as exc:
        raise SafetyError("无法解析 PowerShell 返回的 JSON：" + raw[:400]) from exc
    return data


def decode_output(blob: bytes, *, utf8_first: bool) -> str:
    if not blob:
        return ""
    encodings = ["utf-8", "mbcs"] if utf8_first else ["mbcs", "utf-8"]
    if not IS_WINDOWS:
        encodings = ["utf-8"]
    for encoding in encodings:
        try:
            return blob.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return blob.decode("utf-8", errors="replace")


def _setup_win32() -> None:
    global kernel32
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.WriteFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p,
    ]
    kernel32.WriteFile.restype = ctypes.c_int
    kernel32.ReadFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p,
    ]
    kernel32.ReadFile.restype = ctypes.c_int
    kernel32.SetFilePointerEx.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int64,
        ctypes.POINTER(ctypes.c_int64),
        ctypes.c_uint32,
    ]
    kernel32.SetFilePointerEx.restype = ctypes.c_int
    kernel32.FlushFileBuffers.argtypes = [ctypes.c_void_p]
    kernel32.FlushFileBuffers.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.DeviceIoControl.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p,
    ]
    kernel32.DeviceIoControl.restype = ctypes.c_int
    kernel32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_uint32]
    kernel32.VirtualAlloc.restype = ctypes.c_void_p
    kernel32.VirtualFree.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32]
    kernel32.VirtualFree.restype = ctypes.c_int


def _invalid_handle(handle: Any) -> bool:
    if handle is None:
        return True
    try:
        value = int(handle)
    except (TypeError, ValueError):
        return True
    invalid = int(ctypes.c_void_p(-1).value)
    return value in {0, -1, invalid}


def winerr() -> str:
    err = ctypes.get_last_error()
    try:
        text = ctypes.FormatError(err)
    except Exception:
        text = ""
    return f"Win32 错误 {err}：{text}".rstrip("：")


class WindowsDiskIO:
    """只在 Windows 上使用。可移动盘不设为脱机，而是锁定并卸载它自己的卷。"""

    def _ps(self, command: str, timeout: int = 120) -> str:
        try:
            completed = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise SafetyError("PowerShell 超时。") from exc
        except FileNotFoundError as exc:
            raise SafetyError("找不到 powershell.exe。") from exc
        stdout = decode_output(completed.stdout or b"", utf8_first=True)
        stderr = decode_output(completed.stderr or b"", utf8_first=True)
        if completed.returncode != 0:
            raise SafetyError(f"PowerShell 退出码 {completed.returncode}。\n{stdout}\n{stderr}")
        return stdout

    def _native(self, args: list[str], timeout: int = 120) -> tuple[int, str, str]:
        try:
            completed = subprocess.run(args, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise SafetyError(f"{args[0]} 超时。") from exc
        except FileNotFoundError as exc:
            raise SafetyError(f"找不到 {args[0]}。") from exc
        stdout = decode_output(completed.stdout or b"", utf8_first=False)
        stderr = decode_output(completed.stderr or b"", utf8_first=False)
        return completed.returncode, stdout, stderr

    def list_disks(self) -> list[dict[str, Any]]:
        data = parse_ps_json(self._ps(list_command()))
        if isinstance(data, dict):
            return [data]
        if not isinstance(data, list):
            raise SafetyError("磁盘列表的格式无法识别。")
        return data

    def inventory(self, disk_number: int) -> dict[str, Any]:
        data = parse_ps_json(self._ps(inventory_command(disk_number)))
        if not isinstance(data, dict):
            raise SafetyError("磁盘清单的格式无法识别。")
        return data

    def _automount_script(self, enabled: bool) -> None:
        script = "automount enable\n" if enabled else "automount disable\n"
        path = None
        try:
            fd, path = tempfile.mkstemp(prefix="ubuntu-usb-automount-", suffix=".txt")
            os.close(fd)
            with open(path, "w", encoding="ascii", newline="\n") as handle:
                handle.write(script)
            code, stdout, stderr = self._native(["diskpart.exe", "/s", path])
            log("diskpart：\n" + stdout + stderr)
            if code != 0:
                raise SafetyError(f"diskpart 退出码 {code}。")
        finally:
            if path and os.path.exists(path):
                os.remove(path)

    def _mountvol(self, enabled: bool) -> None:
        arg = "/E" if enabled else "/N"
        code, stdout, stderr = self._native(["mountvol.exe", arg])
        log(f"mountvol {arg} 退出码 {code} {stdout.strip()} {stderr.strip()}")
        if code != 0:
            raise SafetyError(f"mountvol {arg} 失败。")

    def disable_automount(self) -> None:
        self._mountvol(False)
        try:
            self._automount_script(False)
        except Exception as original:
            log("关闭自动挂载未完成，正在尝试恢复。")
            try:
                self._mountvol(True)
                self._automount_script(True)
            except Exception as rollback:
                raise SafetyError(
                    "自动挂载可能仍处于关闭状态。请手动执行 mountvol /E ，"
                    "并在 diskpart 中执行 automount enable。"
                    f"关闭失败：{original}。回滚失败：{rollback}"
                ) from original
            raise

    def enable_automount(self) -> None:
        self._mountvol(True)
        self._automount_script(True)

    def lock_and_dismount(self, disk_number: int) -> None:
        # 可移动磁盘通常拒绝脱机。只锁定并卸载这一块盘上的卷，不碰系统盘符。
        payload = parse_ps_json(self._ps(volume_command(disk_number)))
        if not isinstance(payload, dict):
            raise SafetyError("卷列表的格式无法识别。")
        system_drive = str(payload.get("SystemDrive") or "")
        letters = [str(item) for item in as_list(payload.get("Letters"))]
        assert_partitions_not_system(letters, system_drive)
        paths: list[str] = []
        seen: set[str] = set()
        for item in as_list(payload.get("Paths")):
            path = str(item).strip()
            key = path.upper()
            if not path or key in seen or not usable_volume_path(path):
                continue
            seen.add(key)
            paths.append(path)
        if not paths:
            log("目标磁盘上没有需要卸载的卷，继续。")
            return
        log("准备锁定并卸载：" + "；".join(paths))
        opened: list[Any] = []
        locked_any = False
        try:
            for path in paths:
                if is_system_volume_path(path, system_drive):
                    raise SafetyError(f"拒绝卸载系统卷 {path}。")
                handle = self._open_path(path)
                if _invalid_handle(handle):
                    log(f"无法打开 {path}：{winerr()}")
                    continue
                opened.append(handle)
                locked = self._ioctl(handle, FSCTL_LOCK_VOLUME)
                lock_error = "" if locked else winerr()
                dismounted = self._ioctl(handle, FSCTL_DISMOUNT_VOLUME)
                dismount_error = "" if dismounted else winerr()
                log(
                    f"{path}：锁定{'成功' if locked else '失败 ' + lock_error}，"
                    f"卸载{'成功' if dismounted else '失败 ' + dismount_error}"
                )
                locked_any = locked_any or locked or dismounted
        finally:
            for handle in opened:
                kernel32.CloseHandle(handle)
        if not locked_any:
            raise SafetyError("没能锁定或卸载目标磁盘上的任何卷。请关闭正在使用该 USB 的程序后重试。不要格式化它。")

    def clear_disk(self, disk_number: int) -> None:
        log(self._ps(clear_command(disk_number), timeout=300).strip())

    def write_image(self, disk_number: int, iso_path: str, iso_size: int) -> None:
        path = physical_drive_path(disk_number)
        handle = self._open_drive(path, GENERIC_READ | GENERIC_WRITE, write_through=True, exclusive_first=True)
        buf = None
        try:
            buf = self._alloc(CHUNK)
            log(f"开始把映像写入 {path}。")
            _write_chunks(handle, buf, iso_path, iso_size)
            log(f"写入结束：{iso_size} 字节。")
        finally:
            if buf is not None:
                self._free(buf)
            kernel32.CloseHandle(handle)

    def verify_image(self, disk_number: int, iso_path: str, iso_size: int) -> VerifyResult:
        path = physical_drive_path(disk_number)
        handle = self._open_drive(path, GENERIC_READ, write_through=False, exclusive_first=False)
        buf = None
        try:
            buf = self._alloc(MIB)
            with open(iso_path, "rb") as source:
                first_iso = source.read(MIB)
                source.seek(iso_size - MIB)
                last_iso = source.read(MIB)
            first_disk = self._read_at(handle, buf, 0, MIB)
            last_disk = self._read_at(handle, buf, iso_size - MIB, MIB)
        finally:
            if buf is not None:
                self._free(buf)
            kernel32.CloseHandle(handle)
        return assess_verification(first_disk, first_iso, last_disk, last_iso)

    def refresh_storage(self) -> None:
        self._ps(
            """
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Update-HostStorageCache
Write-Output 'refreshed'
""",
            timeout=180,
        )
        time.sleep(2)

    def _open_path(self, path: str) -> Any:
        return kernel32.CreateFileW(
            path,
            GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            None,
        )

    def _open_drive(self, path: str, access: int, *, write_through: bool, exclusive_first: bool) -> Any:
        flags = FILE_FLAG_WRITE_THROUGH if write_through else FILE_ATTRIBUTE_NORMAL
        shares = [0, FILE_SHARE_READ | FILE_SHARE_WRITE] if exclusive_first else [FILE_SHARE_READ | FILE_SHARE_WRITE]
        last_error = ""
        for share in shares:
            handle = kernel32.CreateFileW(path, access, share, None, OPEN_EXISTING, flags, None)
            if not _invalid_handle(handle):
                if share != 0:
                    log(f"已用共享方式打开 {path}。")
                return handle
            last_error = winerr()
            log(f"打开 {path} 失败（共享模式 {share}）：{last_error}")
        raise SafetyError(f"打不开 {path}。{last_error}")

    def _ioctl(self, handle: Any, code: int) -> bool:
        returned = ctypes.c_uint32(0)
        return bool(kernel32.DeviceIoControl(handle, code, None, 0, None, 0, ctypes.byref(returned), None))

    def _alloc(self, size: int) -> int:
        buf = kernel32.VirtualAlloc(None, size, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE)
        if not buf:
            raise SafetyError("VirtualAlloc 失败：" + winerr())
        return int(buf)

    def _free(self, buf: int) -> None:
        kernel32.VirtualFree(ctypes.c_void_p(buf), 0, MEM_RELEASE)

    def _read_at(self, handle: Any, buf: int, pos: int, length: int) -> bytes:
        new_pos = ctypes.c_int64(0)
        if not kernel32.SetFilePointerEx(handle, pos, ctypes.byref(new_pos), FILE_BEGIN):
            raise SafetyError(f"无法定位到偏移 {pos}：" + winerr())
        got_n = 0
        while got_n < length:
            got = ctypes.c_uint32(0)
            ok = kernel32.ReadFile(
                handle,
                ctypes.c_void_p(buf + got_n),
                length - got_n,
                ctypes.byref(got),
                None,
            )
            if not ok or got.value == 0:
                raise SafetyError(f"读取偏移 {pos + got_n} 失败：" + winerr())
            got_n += got.value
        return ctypes.string_at(buf, length)


def _write_chunks(handle: Any, buf: int, iso_path: str, iso_size: int) -> None:
    written = 0
    start = time.time()
    with open(iso_path, "rb") as source:
        for data in iter_chunks(source, CHUNK):
            ctypes.memmove(buf, data, len(data))
            offset = 0
            while offset < len(data):
                got = ctypes.c_uint32(0)
                ok = kernel32.WriteFile(
                    handle,
                    ctypes.c_void_p(buf + offset),
                    len(data) - offset,
                    ctypes.byref(got),
                    None,
                )
                if not ok or got.value == 0:
                    raise SafetyError(f"写入失败，USB 上的内容可能已不完整。偏移 {written + offset}：" + winerr())
                offset += int(got.value)
            written += len(data)
            if written == iso_size or written % PROGRESS_BYTES == 0:
                elapsed = max(time.time() - start, 0.001)
                speed = (written / (1024 * 1024)) / elapsed
                log(f"已写入 {written}/{iso_size} 字节（{speed:.1f} MiB/s）")
    if written != iso_size:
        raise SafetyError(f"写入了 {written} 字节，与 ISO 的 {iso_size} 字节不一致。USB 上的内容可能已不完整。")
    if not kernel32.FlushFileBuffers(handle):
        log("警告：刷盘失败：" + winerr())
    returned = ctypes.c_uint32(0)
    kernel32.DeviceIoControl(handle, IOCTL_DISK_UPDATE_PROPERTIES, None, 0, None, 0, ctypes.byref(returned), None)


def is_admin() -> bool:
    if not IS_WINDOWS:
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    args = parse_args(argv)
    if args.log:
        configure_log(args.log)
    elif IS_WINDOWS:
        configure_log(os.path.join(tempfile.gettempdir(), "ubuntu-usb-boot.log"))
    try:
        if not IS_WINDOWS:
            log("错误：列出磁盘、演练、校验和写入只能在 Windows 上执行。")
            return 1
        if not is_admin():
            log("错误：请用管理员身份打开 PowerShell 后再运行。读取物理磁盘和原始写入都需要提升权限。")
            return 1
        return run(
            args,
            WindowsDiskIO(),
            stdin_is_tty=sys.stdin.isatty(),
            read_confirm=lambda prompt: input(prompt),
        )
    except SafetyError as exc:
        log("错误：" + str(exc))
        return 1
    except KeyboardInterrupt:
        log("已中断。如果已经开始写入，这支 USB 可能不完整。不要格式化，确认目标后可以重新写入。")
        return 1


if IS_WINDOWS:
    _setup_win32()


if __name__ == "__main__":
    sys.exit(main())
