"""
oclp_windows: Windows front-end for OpenCore Legacy Patcher.

Reuses the upstream (unmodified) Python sources to build the OpenCore EFI for a
chosen Mac model, downloads the macOS Recovery image straight from Apple and
writes both onto a FAT32 USB drive, so a bootable macOS USB can be prepared
from a Windows PC.
"""

__version__ = "0.1.0"
