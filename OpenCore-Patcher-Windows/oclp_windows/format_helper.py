"""
format_helper.py: elevated half of the USB writer.

Started through a UAC prompt by usb.format_disk() or mediawriter.create(). It
only ever touches a removable disk that still matches the size, serial and name
the user confirmed, and reports back through JSON files.

Two modes:
    --disk N ... --result FILE     format in FAT32 (optionally plus exFAT)
    --media-job FILE               erase, partition and write the installer volume
"""

import os
import sys
import json
import time
import logging
import argparse
import traceback

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from oclp_windows import usb  # noqa: E402


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


class _FileHandler(logging.Handler):
    """Appends every line to a file right away, so the parent can show it live."""

    def __init__(self, path: str) -> None:
        super().__init__()
        self.path = path

    def emit(self, record: logging.LogRecord) -> None:
        try:
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(record.getMessage() + "\n")
        except OSError:
            pass


def _format(args) -> int:
    handler = _ListHandler()
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.INFO)

    result = {"ok": False, "letters": None, "error": None}
    try:
        result["letters"] = usb.format_disk_now(args.disk, args.size, args.serial, args.name, args.scheme, args.label, args.data_label)
        result["ok"] = True
    except Exception as error:  # reported to the non-elevated parent
        result["error"] = str(error)
    result["log"] = handler.lines

    Path(args.result).write_text(json.dumps(result), encoding="utf-8")
    return 0 if result["ok"] else 1


def _media(job_path: str) -> int:
    from oclp_windows import mediawriter

    job = json.loads(Path(job_path).read_text(encoding="utf-8"))
    logging.getLogger().addHandler(_FileHandler(job["log"]))
    logging.getLogger().setLevel(logging.INFO)

    last = [0.0]

    def progress(stage: str, done: int, total: int) -> None:
        now = time.time()
        if now - last[0] < 0.5 and done < total:
            return
        last[0] = now
        try:
            # Rewritten in place (the parent created the file and must keep access
            # to it); a half-written read is simply skipped by the parent
            with open(job["status"], "w", encoding="utf-8") as handle:
                json.dump({"stage": stage, "done": done, "total": total}, handle)
        except OSError:
            pass

    def cancel() -> bool:
        return os.path.exists(job["cancel"])

    result = {"ok": False, "media": None, "error": None, "cancelled": False}
    try:
        result["media"] = mediawriter.run_job(job, progress, cancel)
        result["ok"] = True
    except mediawriter.Cancelled:
        result["cancelled"] = True
    except Exception as error:  # reported to the non-elevated parent
        result["error"] = str(error)
        if not isinstance(error, mediawriter.MediaWriterError):
            result["error"] = f"Erro inesperado ao gravar o instalador: {error!r}"
            logging.info(traceback.format_exc())

    Path(job["result"]).write_text(json.dumps(result), encoding="utf-8")
    return 0 if result["ok"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Formata e grava o pendrive com direitos de administrador (uso interno)")
    parser.add_argument("--media-job", default=None)
    parser.add_argument("--disk", type=int)
    parser.add_argument("--size", type=int)
    parser.add_argument("--serial", default="")
    parser.add_argument("--name", default="")
    parser.add_argument("--scheme", choices=["gpt", "mbr"], default="gpt")
    parser.add_argument("--label", default=usb.DEFAULT_LABEL)
    parser.add_argument("--data-label", default=None)
    parser.add_argument("--result")
    args = parser.parse_args()

    if args.media_job:
        return _media(args.media_job)
    if args.disk is None or args.size is None or not args.result:
        parser.error("--disk, --size e --result são obrigatórios")
    return _format(args)


if __name__ == "__main__":
    sys.exit(main())
