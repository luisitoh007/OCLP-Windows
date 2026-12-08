"""
mediawriter.py: puts the bootable installer volume on a USB drive.

Writing a volume Windows has no driver for means writing raw sectors, which
needs administrator rights. So the whole job (erase, partition, write, read
back) runs in the elevated helper; this module starts it behind a UAC prompt
and relays its log lines, progress and cancellation through small files.
"""

import os
import json
import time
import logging
import tempfile

from pathlib import Path

from . import usb, installmedia


class MediaWriterError(Exception):
    pass


class Cancelled(MediaWriterError):
    pass


def boot_partition_mb(disk_size: int, media_bytes: int) -> int:
    """
    Size of the FAT32 partition in front of the installer volume: 2 GB when the
    drive has room (it also carries the fallback Recovery), 512 MB otherwise.
    Raises when not even that fits.
    """
    for size in (usb.MEDIA_BOOT_PARTITION_MB, usb.MEDIA_BOOT_PARTITION_SMALL_MB):
        if disk_size >= media_bytes + size * 2 ** 20 + usb.PARTITION_SLACK:
            return size
    needed = (media_bytes + usb.MEDIA_BOOT_PARTITION_SMALL_MB * 2 ** 20 + usb.PARTITION_SLACK) / 1000 ** 3
    raise MediaWriterError(f"O pendrive é pequeno para o instalador: são necessários {needed:.1f} GB.")


def run_job(job: dict, progress=None, cancel=None) -> dict:
    """
    The elevated part. 'job' holds: disk, size, serial, name (the confirmed
    drive), label, boot_mb, package, verify, extras ([[path on the volume,
    local file], ...]).

    Returns:
        dict: {'boot': FAT32 letter, 'volume': installer volume name, 'files': count}
    """
    def report(stage):
        if progress is None:
            return None
        return lambda done, total: progress(stage, done, total)

    try:
        # Read the package before touching the drive: a bad package must not cost the user their data
        media = installmedia.InstallMedia(Path(job["package"]), job.get("extras"))
        logging.info(f"- Volume a gravar: {media.title}")
        for target, _source, size in media.extras:
            logging.info(f"- Incluindo {target} ({size / 2 ** 20:.0f} MB)")

        layout = usb.format_install_media_now(job["disk"], job["size"], job["serial"], job["name"], job["label"], job["boot_mb"])
        logging.info(f"- Volume FAT32 criado em {layout['boot']}:; partição do instalador com {layout['size'] / 2 ** 30:.1f} GB")
        if layout["size"] < media.minimum_bytes():
            raise MediaWriterError("A partição criada ficou menor do que o instalador precisa.")

        partition = usb.RawPartition(job["disk"], layout["offset"], layout["size"], job["size"])
        try:
            # Windows may refuse raw writes inside an existing partition. Find out
            # with one harmless block (the area was blanked already); if refused,
            # write with the partition removed and put it back afterwards.
            removed = False
            try:
                partition.write_at(0, bytes(4096))
            except usb.UsbError as error:
                logging.info(f"- {error}")
                logging.info("- Gravando com a partição removida; ela é recriada no fim")
                usb.remove_media_partition(job["disk"], layout)
                removed = True

            logging.info(f"- Gravando o volume '{media.volume_name}' (HFS+) direto no pendrive")
            started = time.time()
            digests = media.write(partition, partition.size, report("copy"), cancel)
            partition.flush()
            logging.info(f"- {len(digests)} arquivos gravados em {time.time() - started:.0f} s")
            if removed:
                usb.recreate_media_partition(job["disk"], layout, job["size"])
                logging.info("- Partição do instalador recriada em volta do volume gravado")
            if job.get("verify", True):
                logging.info("- Relendo o volume gravado para conferir cada arquivo")
                installmedia.verify(partition, digests, report("verify"), cancel)
        finally:
            partition.close()
    except installmedia.Cancelled as error:
        raise Cancelled(str(error)) from error
    except (installmedia.MediaError, usb.UsbError) as error:
        raise MediaWriterError(str(error)) from error
    return {"boot": layout["boot"], "volume": media.volume_name, "files": len(digests)}


def create(disk: usb.Disk, package: Path, boot_mb: int, label: str = usb.DEFAULT_LABEL, verify: bool = True, progress=None, cancel=None,
           extras: list = None) -> dict:
    """
    Erases 'disk' and writes OpenCore's FAT32 volume plus the installer volume.
    Asks for elevation (UAC) when the current process is not an administrator.

    Parameters:
        progress: callable(stage, done, total), stage 'copy' or 'verify'
        cancel:   threading.Event
        extras:   [(path on the installer volume, local file), ...]
    """
    if not disk.eligible:
        raise MediaWriterError("Este disco não pode ser formatado por esta ferramenta.")

    job = {
        "disk": disk.number, "size": disk.size, "serial": disk.serial, "name": disk.name,
        "label": label, "boot_mb": int(boot_mb), "package": str(package), "verify": bool(verify),
        "extras": [[str(target), str(source)] for target, source in extras or []],
    }

    if usb.is_admin():
        return run_job(job, progress, (lambda: cancel.is_set()) if cancel is not None else None)

    # Not tempfile.mkdtemp(): it locks the folder down to its owner, and files the
    # elevated helper creates there belong to the Administrators group, which
    # this (non-elevated) process then cannot read. A plain folder inherits the
    # normal access of %TEMP%, and the files the helper fills in are created here.
    folder = Path(tempfile.gettempdir()) / f"oclp-media-{os.getpid()}-{int(time.time())}"
    folder.mkdir()
    job_path = folder / "job.json"
    job.update({
        "result": str(folder / "result.json"),
        "log": str(folder / "log.txt"),
        "status": str(folder / "status.json"),
        "cancel": str(folder / "cancel.flag"),
    })
    for name in ("result", "log", "status"):
        Path(job[name]).write_bytes(b"")
    job_path.write_text(json.dumps(job), encoding="utf-8")

    state = {"log_offset": 0, "cancelled": False}

    def poll() -> None:
        try:
            with open(job["log"], "rb") as handle:
                handle.seek(state["log_offset"])
                data = handle.read()
            # only whole lines; the rest is picked up next time
            cut = data.rfind(b"\n") + 1
            state["log_offset"] += cut
            for line in data[:cut].decode("utf-8", errors="replace").splitlines():
                logging.info(line)
        except OSError:
            pass
        if progress is not None:
            try:
                status = json.loads(Path(job["status"]).read_text(encoding="utf-8"))
                progress(status["stage"], status["done"], status["total"])
            except (OSError, ValueError, KeyError):
                pass
        if cancel is not None and cancel.is_set() and not state["cancelled"]:
            state["cancelled"] = True
            try:
                Path(job["cancel"]).write_text("1", encoding="ascii")
            except OSError:
                pass

    try:
        helper = Path(__file__).with_name("format_helper.py")
        logging.info("- Pedindo permissão de administrador ao Windows para apagar o pendrive e gravar o instalador")
        try:
            usb._run_elevated([str(helper), "--media-job", str(job_path)], poll=poll)
        except usb.UsbError as error:
            raise MediaWriterError(str(error)) from error
        try:
            result = json.loads(Path(job["result"]).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise MediaWriterError(f"O gravador não devolveu resultado ({error!r}); o estado do pendrive é desconhecido.")
    finally:
        for name in ("job.json", "result.json", "log.txt", "status.json", "cancel.flag"):
            try:
                os.unlink(folder / name)
            except OSError:
                pass
        try:
            os.rmdir(folder)
        except OSError:
            pass

    if result.get("cancelled"):
        raise Cancelled("Operação cancelada; o pendrive ficou sem o instalador.")
    if not result.get("ok"):
        raise MediaWriterError(result.get("error") or "A gravação do instalador falhou.")
    return result["media"]
