#!/usr/bin/env python3
"""
OpenCore Legacy Patcher - Windows front-end.

Sem argumentos abre a janela; com argumentos funciona como linha de comando
(use --help para ver os comandos).
"""

import sys

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from oclp_windows.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
