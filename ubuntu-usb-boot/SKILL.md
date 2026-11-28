---
name: ubuntu-server-usb
description: Write an official Ubuntu Server live-server ISO to a removable USB on elevated Windows as a raw DD image. Use when making an Ubuntu Server boot disk, doing an unattended raw USB write, or when Rufus can preselect an ISO but cannot start the write unattended.
---

# Ubuntu Server USB 原始写入

给人看的步骤、参数和安装注意事项在同目录的 [README.md](README.md)。本文件只固定方法，避免把某一次的磁盘写进命令的默认值。

## 做什么

在提升权限的 Windows Python 里，把官方 Ubuntu Server live-server ISO 从偏移 0 写到一支可移动 USB 的物理磁盘。效果等同于对混合 ISO 做 `dd`，由 `ubuntu-usb-boot/write-ubuntu-usb.py` 用 Win32 写入完成。不要另写一个写死磁盘编号、序列号、型号、ISO 路径或 SHA256 的一次性脚本。

## 运行前

- 只在 Windows 上、用管理员 PowerShell 运行。
- ISO 从 Ubuntu 官方发布目录获取，需要时把 `SHA256SUMS` 里对应行传给 `--sha256`。
- 先 `--list`。磁盘编号会变，不能沿用上一次的编号。
- 目标必须是 USB 总线、可移动介质，并且不是系统盘或启动盘。容量下限默认是 ISO 大小，上限默认 2 TiB；知道 U 盘容量时用 `--size-min` 和 `--size-max` 收窄。
- `--serial` 和 `--model` 没有默认值。看过 `--list` 之后可以把它们传进去，让编号被其他 USB 占用时仍然对不上。

## 写入

1. 先 `--dry-run`。演练不要求 `--yes`。
2. 真正写入必须有 `--yes` / `--confirm`，或者在交互终端输入提示中的磁盘编号。两者都没有时，脚本拒绝写入。
3. 确认之后、清分区之前、写第一个字节之前，脚本都会再查编号、USB、可移动介质、容量范围和可选的序列号/型号。不要去掉这些复查。
4. 不要调用 `Set-Disk -IsOffline`。可移动磁盘通常会拒绝脱机。脚本改为关闭自动挂载，并只锁定、卸载这块盘上的卷。
5. 不要调用某个固定安装路径下的 dd 程序，也不要指望 Rufus 命令行在无人确认时开始写入。Rufus 可以预选 ISO，官方 CLI 不能把写入本身做成无人值守。

## 写完

- 至少核对开头 MBR（前 512 字节）和镜像范围内最后 1 MiB。
- Windows 枚举磁盘时可能重写主 GPT CRC。这是偏移 528 起的 4 字节。开头 MBR 和最后 1 MiB 仍与 ISO 一致，且开头 1 MiB 只有这 4 字节不同，才是预期现象。
- Windows 如果弹出格式化对话框，选择取消。
- 自动挂载若没有恢复，手动执行 `mountvol /E`，并在 diskpart 里执行 `automount enable`。不要用 `automount scrub` 去处理这次写入。

## 安装这支启动盘

- 固件里选这支 U 盘的 UEFI 项，关闭 CSM。
- Secure Boot 可以先保持开启。机器拒绝启动时再临时关闭。
- Ubuntu Server 安装程序里启用 OpenSSH，并配置网络。跳过网络时，装完后网卡可能保持 DOWN。
