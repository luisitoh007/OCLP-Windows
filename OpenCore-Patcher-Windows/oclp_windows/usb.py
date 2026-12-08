"""
usb.py: USB drive discovery and formatting on Windows.

Formatting erases a whole disk, so the rules are strict:
  - only disks on the USB/SD/MMC bus are ever offered
  - the Windows boot/system disk is never eligible
  - right before erasing, the disk is looked up again and must still match the
    number, size, serial and name the user confirmed
"""

import os
import sys
import json
import time
import base64
import ctypes
import logging
import tempfile
import subprocess

from pathlib import Path
from dataclasses import dataclass, field

REMOVABLE_BUS_TYPES = ("USB", "SD", "MMC")
FAT32_MAX_PARTITION_MB = 32000   # Windows refuses to format FAT32 volumes above 32 GB
MINIMUM_DISK_BYTES = 3 * 1000 ** 3
DEFAULT_LABEL = "OPENCORE"
DATA_LABEL = "MACOS"
BOOT_PARTITION_MB = 2048         # FAT32 partition size when an exFAT data partition follows

CREATE_NO_WINDOW = 0x08000000


class UsbError(Exception):
    pass


@dataclass
class Partition:
    letter: str
    filesystem: str
    label: str
    size: int
    free: int


@dataclass
class Disk:
    number: int
    name: str
    serial: str
    size: int
    partition_style: str
    bus_type: str
    is_boot: bool
    is_system: bool
    is_read_only: bool
    partitions: list = field(default_factory=list)

    @property
    def eligible(self) -> bool:
        """True when this disk may be offered for formatting."""
        system_letter = os.environ.get("SystemDrive", "C:")[:1].upper()
        return (
            self.bus_type in REMOVABLE_BUS_TYPES
            and not self.is_boot
            and not self.is_system
            and self.size > 0
            and all(partition.letter.upper() != system_letter for partition in self.partitions)
        )

    @property
    def size_text(self) -> str:
        return f"{self.size / 1000 ** 3:.1f} GB"

    def describe(self) -> str:
        letters = ", ".join(f"{p.letter}:" for p in self.partitions if p.letter)
        text = f"Disco {self.number}: {self.name.strip() or 'Sem nome'} - {self.size_text} ({self.bus_type})"
        return f"{text} [{letters}]" if letters else text


_LIST_SCRIPT = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$ErrorActionPreference = 'Stop'
$disks = @(Get-Disk | ForEach-Object {
    $disk = $_
    $partitions = @(Get-Partition -DiskNumber $disk.Number -ErrorAction SilentlyContinue | Where-Object { $_.DriveLetter } | ForEach-Object {
        $volume = Get-Volume -DriveLetter $_.DriveLetter -ErrorAction SilentlyContinue
        [pscustomobject]@{
            Letter     = [string]$_.DriveLetter
            FileSystem = [string]$volume.FileSystem
            Label      = [string]$volume.FileSystemLabel
            Size       = [int64]$_.Size
            Free       = [int64]$volume.SizeRemaining
        }
    })
    [pscustomobject]@{
        Number         = [int]$disk.Number
        FriendlyName   = [string]$disk.FriendlyName
        SerialNumber   = [string]$disk.SerialNumber
        Size           = [int64]$disk.Size
        PartitionStyle = [string]$disk.PartitionStyle
        BusType        = [string]$disk.BusType
        IsBoot         = [bool]$disk.IsBoot
        IsSystem       = [bool]$disk.IsSystem
        IsReadOnly     = [bool]$disk.IsReadOnly
        Partitions     = $partitions
    }
})
ConvertTo-Json -InputObject $disks -Compress -Depth 4
"""


def _powershell(script: str, timeout: int = 60) -> str:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True, timeout=timeout, creationflags=CREATE_NO_WINDOW,
    )
    stdout = result.stdout.decode("utf-8", errors="replace").strip()
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise UsbError(f"O PowerShell falhou ao consultar os discos: {stderr or stdout}")
    return stdout


def list_disks() -> list:
    """Every disk Windows knows about (eligible or not)."""
    output = _powershell(_LIST_SCRIPT)
    start = output.find("[")
    raw = json.loads(output[start:]) if start >= 0 else []
    disks = []
    for entry in raw:
        partitions = entry.get("Partitions") or []
        if isinstance(partitions, dict):
            partitions = [partitions]
        disks.append(Disk(
            number=int(entry["Number"]),
            name=entry.get("FriendlyName") or "",
            serial=(entry.get("SerialNumber") or "").strip(),
            size=int(entry.get("Size") or 0),
            partition_style=entry.get("PartitionStyle") or "",
            bus_type=entry.get("BusType") or "",
            is_boot=bool(entry.get("IsBoot")),
            is_system=bool(entry.get("IsSystem")),
            is_read_only=bool(entry.get("IsReadOnly")),
            partitions=[Partition(p["Letter"], p.get("FileSystem") or "", p.get("Label") or "", int(p.get("Size") or 0), int(p.get("Free") or 0)) for p in partitions],
        ))
    return disks


def list_usb_disks() -> list:
    """Removable disks that may be formatted."""
    return [disk for disk in list_disks() if disk.eligible]


def list_fat32_volumes() -> list:
    """(disk, partition) pairs: FAT32 volumes on removable disks, usable without formatting."""
    volumes = []
    for disk in list_usb_disks():
        for partition in disk.partitions:
            if partition.letter and partition.filesystem.upper() == "FAT32":
                volumes.append((disk, partition))
    return volumes


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def partition_size_mb(disk_size: int, data_label: str = None):
    """Size of the FAT32 partition; None = use the whole disk."""
    if data_label:
        return BOOT_PARTITION_MB
    disk_mb = disk_size // (1024 * 1024)
    return FAT32_MAX_PARTITION_MB if disk_mb > FAT32_MAX_PARTITION_MB else None


def data_partition_bytes(disk_size: int) -> int:
    """Room left for the exFAT partition next to the FAT32 one (minus partition table slack)."""
    return disk_size - (BOOT_PARTITION_MB + 64) * 1024 * 1024


def _validate_format_arguments(scheme: str, label: str, data_label: str = None) -> None:
    if scheme not in ("gpt", "mbr"):
        raise UsbError(f"Esquema de partição inválido: {scheme}")
    for name in (label, data_label):
        if name is not None and (not name.isalnum() or len(name) > 11):
            raise UsbError("O rótulo do volume deve ter até 11 letras/números")


def diskpart_commands(disk_number: int, disk_size: int, scheme: str, label: str, current_style: str = None, data_label: str = None) -> tuple:
    """
    Two diskpart runs: wipe the disk, then partition and format it.

    'convert' is only issued when the wiped disk is not already in the wanted
    scheme. Windows leaves removable disks GPT-initialised after 'clean', and
    diskpart refuses 'convert gpt' on a disk that is already GPT.

    With 'data_label', a small FAT32 partition is followed by an exFAT one
    filling the disk (for files above FAT32's 4 GB limit).

    Returns:
        tuple: (wipe commands, layout commands)
    """
    _validate_format_arguments(scheme, label, data_label)
    select = f"select disk {int(disk_number)}"
    size_mb = partition_size_mb(disk_size, data_label)

    layout = [select]
    if (current_style or "").upper() != scheme.upper():
        layout.append(f"convert {scheme}")
    layout.append("create partition primary" + (f" size={size_mb}" if size_mb else ""))
    layout.append(f'format fs=fat32 quick label="{label}"')
    if data_label:
        layout.append("create partition primary")
        layout.append(f'format fs=exfat quick label="{data_label}"')
    return [select, "clean"], layout


def _run_diskpart(commands: list, action: str) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="ascii") as script_file:
        script_file.write("\n".join(commands + ["exit", ""]))
        script_path = script_file.name
    try:
        result = subprocess.run(["diskpart.exe", "/s", script_path], capture_output=True, timeout=600, creationflags=CREATE_NO_WINDOW)
    finally:
        os.unlink(script_path)

    lines = []
    for line in result.stdout.decode("oem", errors="replace").splitlines():
        line = line.strip()
        if line and (not lines or line != lines[-1]):   # the format progress repeats itself
            lines.append(line)
    for line in lines:
        logging.info(f"  diskpart: {line}")
    if result.returncode != 0:
        raise UsbError(f"O diskpart falhou ao {action} (código 0x{result.returncode & 0xFFFFFFFF:08X}): {' '.join(lines[-2:])}")


def _current_style(disk_number: int) -> str:
    """Partition style (GPT, MBR or RAW) as Windows sees it right now."""
    output = _powershell(
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
        "Update-HostStorageCache -ErrorAction SilentlyContinue; "
        f"[string](Get-Disk -Number {int(disk_number)}).PartitionStyle"
    )
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1].upper() if lines else ""


def _layout_with_powershell(disk_number: int, disk_size: int, scheme: str, label: str, data_label: str = None) -> None:
    """Second way to partition and format, used when diskpart refuses."""
    size_mb = partition_size_mb(disk_size, data_label)
    size = f"-Size {size_mb}MB" if size_mb else "-UseMaximumSize"
    script = f"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$ErrorActionPreference = 'Stop'
Update-HostStorageCache
if ((Get-Disk -Number {int(disk_number)}).PartitionStyle -eq 'RAW') {{
    Initialize-Disk -Number {int(disk_number)} -PartitionStyle {scheme.upper()}
}}
Get-Partition -DiskNumber {int(disk_number)} -ErrorAction SilentlyContinue | Remove-Partition -Confirm:$false
$partition = New-Partition -DiskNumber {int(disk_number)} {size} -AssignDriveLetter
Format-Volume -Partition $partition -FileSystem FAT32 -NewFileSystemLabel '{label}' -Confirm:$false | Out-Null
"""
    if data_label:
        script += f"""
$data = New-Partition -DiskNumber {int(disk_number)} -UseMaximumSize -AssignDriveLetter
Format-Volume -Partition $data -FileSystem exFAT -NewFileSystemLabel '{data_label}' -Confirm:$false | Out-Null
"""
    _powershell(script, timeout=600)


def _volume_letters(disk_number: int) -> dict:
    """Drive letters of the disk's volumes, by file system (ex. {'FAT32': 'E', 'EXFAT': 'F'})."""
    letters = {}
    for disk in list_disks():
        if disk.number == disk_number:
            for partition in disk.partitions:
                if partition.letter and partition.filesystem:
                    letters.setdefault(partition.filesystem.upper(), partition.letter)
    return letters


def _match_disk(number: int, expect_size: int, expect_serial: str, expect_name: str) -> Disk:
    for disk in list_disks():
        if disk.number != int(number):
            continue
        if not disk.eligible:
            raise UsbError(f"O disco {number} não é um disco removível elegível (barramento {disk.bus_type}); nada foi apagado.")
        if disk.is_read_only:
            raise UsbError(f"O disco {number} está protegido contra gravação.")
        if disk.size != int(expect_size) or disk.serial != expect_serial.strip() or disk.name != expect_name:
            raise UsbError(
                f"O disco {number} mudou desde a confirmação (agora é '{disk.name.strip()}', {disk.size_text}); nada foi apagado. "
                "Atualize a lista de discos e tente de novo."
            )
        if disk.size < MINIMUM_DISK_BYTES:
            raise UsbError(f"O disco {number} é pequeno demais ({disk.size_text}); use um pendrive de 4 GB ou mais.")
        return disk
    raise UsbError(f"O disco {number} não foi encontrado; nada foi apagado.")


def format_disk_now(number: int, expect_size: int, expect_serial: str, expect_name: str, scheme: str = "gpt", label: str = DEFAULT_LABEL, data_label: str = None) -> dict:
    """
    Erases the disk and creates a FAT32 volume, optionally followed by an exFAT
    one. Requires administrator rights.

    Returns:
        dict: drive letters, ex. {'boot': 'E', 'data': 'F'} ('data' is None without data_label)
    """
    disk = _match_disk(number, expect_size, expect_serial, expect_name)
    wipe, _ = diskpart_commands(disk.number, disk.size, scheme, label, None, data_label)

    logging.info(f"- Limpando o disco {disk.number} ({disk.name.strip()}, {disk.size_text})")
    _run_diskpart(wipe, "limpar o disco")
    time.sleep(2)

    style = _current_style(disk.number)
    logging.info(f"- Disco limpo; tabela de partições atual: {style or 'desconhecida'}")
    _, layout = diskpart_commands(disk.number, disk.size, scheme, label, style, data_label)
    try:
        _run_diskpart(layout, "particionar e formatar")
    except UsbError as error:
        logging.info(f"- {error}")
        logging.info("- Tentando particionar e formatar pelo PowerShell")
        try:
            _layout_with_powershell(disk.number, disk.size, scheme, label, data_label)
        except UsbError as fallback_error:
            raise UsbError(
                f"Não foi possível formatar o pendrive, que ficou sem partição. {fallback_error} "
                "Formate-o em FAT32 pelo Windows e use a opção de volume existente."
            ) from fallback_error

    def mounted():
        letters = _volume_letters(disk.number)
        if "FAT32" in letters and (not data_label or "EXFAT" in letters):
            return {"boot": letters["FAT32"], "data": letters.get("EXFAT") if data_label else None}
        return None

    # The new volumes take a moment to show up
    for _ in range(10):
        result = mounted()
        if result:
            return result
        time.sleep(1)

    logging.info("- O Windows não montou os volumes sozinho; atribuindo letras")
    _powershell(
        f"Get-Partition -DiskNumber {disk.number} | Where-Object {{ -not $_.DriveLetter -and $_.Type -ne 'Reserved' }} | "
        "ForEach-Object { Add-PartitionAccessPath -DiskNumber $_.DiskNumber -PartitionNumber $_.PartitionNumber -AssignDriveLetter }"
    )
    for _ in range(10):
        result = mounted()
        if result:
            return result
        time.sleep(1)
    raise UsbError("O disco foi formatado, mas o Windows não atribuiu letra aos novos volumes. Reconecte o pendrive e tente de novo.")


HFS_PARTITION_TYPE = "{48465300-0000-11AA-AA11-00306543ECAC}"   # GPT type of Apple HFS+ partitions
MEDIA_BOOT_PARTITION_MB = 2048
MEDIA_BOOT_PARTITION_SMALL_MB = 512
PARTITION_SLACK = 64 * 1024 * 1024      # partition table, alignment


def _powershell_json(script: str, failure: str) -> dict:
    """
    Runs a script whose last output line is one compressed JSON object.
    (The object may hold braces itself, such as a partition type GUID, so the
    line is taken whole rather than searched for a brace.)
    """
    try:
        output = _powershell("[Console]::OutputEncoding = [Text.Encoding]::UTF8\n$ErrorActionPreference = 'Stop'\n" + script, timeout=600)
    except UsbError as error:
        raise UsbError(f"{failure} {error}") from error
    lines = [line.strip() for line in output.splitlines() if line.strip().startswith("{")]
    try:
        return json.loads(lines[-1])
    except (IndexError, ValueError):
        raise UsbError(f"O PowerShell não devolveu um resultado legível ({output[-200:]!r}); o estado do pendrive é desconhecido.")


def _media_partition_script(disk_number: int, placement: str) -> str:
    return f"""
$media = New-Partition -DiskNumber {int(disk_number)} {placement} -GptType '{HFS_PARTITION_TYPE}'
$media = Get-Partition -DiskNumber {int(disk_number)} -PartitionNumber $media.PartitionNumber
ConvertTo-Json -Compress -InputObject ([pscustomobject]@{{
    Number = [int]$media.PartitionNumber
    Offset = [int64]$media.Offset
    Size   = [int64]$media.Size
    Type   = ([string]$media.GptType).Trim('{{}}')
    Letter = ([string]$media.DriveLetter).Trim([char]0, ' ')
}})
"""


def _check_media_partition(layout: dict, disk_size: int) -> dict:
    if HFS_PARTITION_TYPE.strip("{}").lower() != (layout.get("Type") or "").lower() or (layout.get("Letter") or "").strip("\x00 "):
        raise UsbError("A partição do instalador não foi criada como esperado; nada foi gravado nela.")
    if int(layout["Offset"]) <= 0 or int(layout["Offset"]) + int(layout["Size"]) > disk_size:
        raise UsbError("O Windows informou uma partição fora do disco; nada foi gravado nela.")
    return {"number": int(layout["Number"]), "offset": int(layout["Offset"]), "size": int(layout["Size"])}


def recreate_media_partition(disk_number: int, partition: dict, disk_size: int) -> dict:
    """
    Used when Windows refuses raw writes inside the installer partition: the
    caller removes the partition, writes the volume into the then unallocated
    space and calls this to put the same partition back around it.
    """
    layout = _powershell_json(
        _media_partition_script(disk_number, f"-Offset {int(partition['offset'])} -Size {int(partition['size'])}"),
        "Não foi possível recriar a partição do instalador.",
    )
    created = _check_media_partition(layout, disk_size)
    if created["offset"] != partition["offset"] or created["size"] != partition["size"]:
        raise UsbError("O Windows recriou a partição do instalador em outra posição; o volume gravado não está dentro dela.")
    return created


def remove_media_partition(disk_number: int, partition: dict) -> None:
    _powershell(
        "$ErrorActionPreference = 'Stop'; "
        f"$p = Get-Partition -DiskNumber {int(disk_number)} -PartitionNumber {int(partition['number'])}; "
        f"if ($p.Offset -ne {int(partition['offset'])} -or ([string]$p.GptType).Trim('{{}}') -ne '{HFS_PARTITION_TYPE.strip('{}').lower()}') {{ throw 'particao inesperada' }}; "
        "$p | Remove-Partition -Confirm:$false"
    )


def format_install_media_now(number: int, expect_size: int, expect_serial: str, expect_name: str, label: str = DEFAULT_LABEL, boot_mb: int = MEDIA_BOOT_PARTITION_MB) -> dict:
    """
    Erases the disk and creates a GPT layout with a FAT32 volume (OpenCore)
    followed by an unformatted partition of type Apple HFS+ filling the disk.
    Windows gives that partition no letter and never offers to format it; the
    installer volume is written to it raw. Requires administrator rights.

    Returns:
        dict: {'boot': FAT32 letter, 'number': partition number, 'offset': bytes, 'size': bytes}
    """
    _validate_format_arguments("gpt", label)
    disk = _match_disk(number, expect_size, expect_serial, expect_name)

    logging.info(f"- Limpando o disco {disk.number} ({disk.name.strip()}, {disk.size_text})")
    _run_diskpart([f"select disk {int(disk.number)}", "clean"], "limpar o disco")
    time.sleep(2)

    def run(script: str, failure: str) -> dict:
        return _powershell_json(script, failure)

    logging.info("- Criando a partição FAT32 do OpenCore")
    first = run(f"""
Update-HostStorageCache
$style = (Get-Disk -Number {int(disk.number)}).PartitionStyle
if ($style -eq 'RAW') {{
    Initialize-Disk -Number {int(disk.number)} -PartitionStyle GPT
}} elseif ($style -ne 'GPT') {{
    Set-Disk -Number {int(disk.number)} -PartitionStyle GPT
}}
Get-Partition -DiskNumber {int(disk.number)} -ErrorAction SilentlyContinue | Remove-Partition -Confirm:$false
$boot = New-Partition -DiskNumber {int(disk.number)} -Size {int(boot_mb)}MB -AssignDriveLetter
Format-Volume -Partition $boot -FileSystem FAT32 -NewFileSystemLabel '{label}' -Confirm:$false | Out-Null
$boot = Get-Partition -DiskNumber {int(disk.number)} -PartitionNumber $boot.PartitionNumber
ConvertTo-Json -Compress -InputObject ([pscustomobject]@{{
    Boot   = [string]$boot.DriveLetter
    Offset = [int64]$boot.Offset
    Size   = [int64]$boot.Size
}})
""", "Não foi possível particionar o pendrive, que ficou sem partição.")

    # The space after the FAT32 partition still holds whatever file system was
    # there before 'clean'. Blank its start while it belongs to no partition:
    # Windows could otherwise recognise the old volume in the new partition and
    # refuse the raw writes.
    megabyte = 1024 * 1024
    expected_offset = -(-(int(first["Offset"]) + int(first["Size"])) // megabyte) * megabyte
    wipe_bytes = 16 * megabyte
    if expected_offset + wipe_bytes < disk.size:
        logging.info("- Limpando o início do espaço que vai receber o instalador")
        blank = RawPartition(disk.number, expected_offset, wipe_bytes, disk.size)
        try:
            blank.write_at(0, bytes(wipe_bytes))
            blank.flush()
        finally:
            blank.close()

    logging.info("- Criando a partição HFS+ do instalador")
    layout = run(_media_partition_script(disk.number, "-UseMaximumSize"), "A partição FAT32 foi criada, mas não a do instalador.")
    if int(layout["Offset"]) != expected_offset:
        logging.info(f"- A partição do instalador começou em {layout['Offset']} (esperado {expected_offset})")

    boot = (first.get("Boot") or "").strip("\x00 ")
    if not boot:
        # same recovery as format_disk_now: ask for a letter explicitly
        for _ in range(10):
            letters = _volume_letters(disk.number)
            if "FAT32" in letters:
                boot = letters["FAT32"]
                break
            time.sleep(1)
    if not boot:
        raise UsbError("O disco foi particionado, mas o Windows não atribuiu letra ao volume FAT32. Reconecte o pendrive e tente de novo.")
    return {"boot": boot, **_check_media_partition(layout, disk.size)}


class RawPartition:
    """
    One partition of a physical disk, read and written by absolute position
    (needs administrator rights). It refuses anything outside the partition, and
    refuses to open at all when the disk is not the size the caller expects.
    """

    ALIGN = 4096
    IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C

    def __init__(self, disk_number: int, offset: int, size: int, expect_disk_size: int) -> None:
        if offset % self.ALIGN or offset <= 0 or size <= 0:
            raise UsbError("Partição com posição inesperada no disco; nada foi gravado.")
        self.base = offset
        self.size = size - size % self.ALIGN
        try:
            self.handle = open(rf"\\.\PhysicalDrive{int(disk_number)}", "r+b", buffering=0)
        except OSError as error:
            raise UsbError(f"Não foi possível abrir o disco {disk_number} para gravação direta: {error}") from error

        import msvcrt
        length = ctypes.c_longlong(0)
        returned = ctypes.c_ulong(0)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.DeviceIoControl.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p]
        ok = kernel32.DeviceIoControl(msvcrt.get_osfhandle(self.handle.fileno()), self.IOCTL_DISK_GET_LENGTH_INFO, None, 0, ctypes.byref(length), 8, ctypes.byref(returned), None)
        if not ok or length.value != int(expect_disk_size):
            self.handle.close()
            raise UsbError(f"O disco {disk_number} não é o pendrive confirmado (tamanho diferente); nada foi gravado.")
        if self.base + self.size > length.value:
            self.handle.close()
            raise UsbError("A partição do instalador passa do fim do disco; nada foi gravado.")

    def write_at(self, offset: int, data: bytes) -> None:
        if offset < 0 or offset % self.ALIGN or len(data) % self.ALIGN or offset + len(data) > self.size:
            raise UsbError("Erro interno: gravação fora da partição do instalador ou desalinhada.")
        try:
            self.handle.seek(self.base + offset)
            written = self.handle.write(data)
        except OSError as error:
            raise UsbError(f"O Windows recusou a gravação no pendrive: {error}") from error
        if written != len(data):
            raise UsbError("O pendrive aceitou menos dados do que o enviado.")

    def read_at(self, offset: int, length: int) -> bytes:
        length = max(0, min(length, self.size - offset))
        if not length:
            return b""
        start = offset - offset % self.ALIGN
        end = offset + length
        end += -end % self.ALIGN
        try:
            self.handle.seek(self.base + start)
            data = self.handle.read(end - start)
        except OSError as error:
            raise UsbError(f"Falha ao reler o pendrive: {error}") from error
        return data[offset - start:offset - start + length]

    def flush(self) -> None:
        try:
            os.fsync(self.handle.fileno())
        except OSError:
            pass

    def close(self) -> None:
        self.handle.close()


class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("fMask", ctypes.c_ulong),
        ("hwnd", ctypes.c_void_p),
        ("lpVerb", ctypes.c_wchar_p),
        ("lpFile", ctypes.c_wchar_p),
        ("lpParameters", ctypes.c_wchar_p),
        ("lpDirectory", ctypes.c_wchar_p),
        ("nShow", ctypes.c_int),
        ("hInstApp", ctypes.c_void_p),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", ctypes.c_wchar_p),
        ("hkeyClass", ctypes.c_void_p),
        ("dwHotKey", ctypes.c_ulong),
        ("hIconOrMonitor", ctypes.c_void_p),
        ("hProcess", ctypes.c_void_p),
    ]


def _run_elevated(arguments: list, verb: str = "runas", poll=None) -> int:
    """
    Runs this Python with the given arguments behind a UAC prompt; returns its
    exit code. 'poll' is called about twice a second while it runs.
    """
    SEE_MASK_NOCLOSEPROCESS = 0x00000040
    ERROR_CANCELLED = 1223
    WAIT_TIMEOUT = 0x00000102

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

    info = SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = SEE_MASK_NOCLOSEPROCESS
    info.lpVerb = verb
    info.lpFile = sys.executable
    info.lpParameters = subprocess.list2cmdline(arguments)
    info.nShow = 0  # SW_HIDE

    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        if ctypes.get_last_error() == ERROR_CANCELLED:
            raise UsbError("A permissão de administrador foi recusada; o pendrive não foi alterado.")
        raise UsbError(f"Não foi possível pedir permissão de administrador (erro {ctypes.get_last_error()}).")

    kernel32.WaitForSingleObject.restype = ctypes.c_ulong
    while kernel32.WaitForSingleObject(info.hProcess, 500 if poll else 0xFFFFFFFF) == WAIT_TIMEOUT:
        poll()
    if poll:
        poll()
    exit_code = ctypes.c_ulong()
    kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(exit_code))
    kernel32.CloseHandle(info.hProcess)
    return exit_code.value


def format_disk(disk: Disk, scheme: str = "gpt", label: str = DEFAULT_LABEL, data_label: str = None) -> dict:
    """
    Erases 'disk' and returns the drive letters of the new volumes:
    {'boot': FAT32 letter, 'data': exFAT letter or None}.
    Asks for elevation (UAC) when the current process is not an administrator.
    """
    if not disk.eligible:
        raise UsbError("Este disco não pode ser formatado por esta ferramenta.")

    if is_admin():
        return format_disk_now(disk.number, disk.size, disk.serial, disk.name, scheme, label, data_label)

    _validate_format_arguments(scheme, label, data_label)  # before prompting

    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as result_file:
        result_path = result_file.name
    try:
        helper = Path(__file__).with_name("format_helper.py")
        logging.info("- Pedindo permissão de administrador ao Windows para formatar o pendrive")
        arguments = [
            str(helper),
            "--disk", str(disk.number),
            "--size", str(disk.size),
            "--serial", disk.serial,
            "--name", disk.name,
            "--scheme", scheme,
            "--label", label,
            "--result", result_path,
        ]
        if data_label:
            arguments += ["--data-label", data_label]
        _run_elevated(arguments)
        try:
            result = json.loads(Path(result_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise UsbError("O formatador não devolveu resultado; o estado do pendrive é desconhecido.")
    finally:
        try:
            os.unlink(result_path)
        except OSError:
            pass

    for line in result.get("log", []):
        logging.info(line)
    if not result.get("ok"):
        raise UsbError(result.get("error") or "A formatação falhou.")
    return result["letters"]
