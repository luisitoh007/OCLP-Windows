"""
cli.py: command line interface.
"""

import sys
import time
import logging
import argparse

from pathlib import Path

from . import __version__, installer, patcherpkg, recovery, usb, workflow
from .builder import Builder, BuildOptions


def _setup_logging(work_dir: Path = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(isinstance(handler, logging.StreamHandler) for handler in root.handlers):
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(logging.Formatter("%(message)s"))
        root.addHandler(console)
    if work_dir is not None:
        work_dir.mkdir(parents=True, exist_ok=True)
        log_file = logging.FileHandler(work_dir / "oclp-windows.log", encoding="utf-8")
        log_file.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        root.addHandler(log_file)


class _Progress:
    """One-line console progress, at most a few updates per second."""

    LABELS = {"download": "Baixando", "verify": "Verificando", "copy": "Copiando"}

    def __init__(self) -> None:
        self.last = 0.0
        self.stage = None

    def __call__(self, stage: str, done: int, total: int) -> None:
        now = time.monotonic()
        finished = total and done >= total
        if stage == self.stage and not finished and now - self.last < 0.5:
            return
        self.stage, self.last = stage, now
        percent = f"{done * 100 / total:5.1f}%" if total else ""
        sys.stdout.write(f"\r  {self.LABELS.get(stage, stage)}: {done / 2 ** 20:7.0f} MB {percent}   ")
        if finished:
            sys.stdout.write("\n")
        sys.stdout.flush()


def _build_options(args) -> BuildOptions:
    return BuildOptions(
        verbose=args.verbose,
        debug_opencore=args.debug_oc,
        debug_kexts=args.debug_kext,
        show_picker=not args.hide_picker,
        picker_timeout=args.timeout,
        bootx64=args.bootx64,
        show_recovery=not args.hide_recovery,
    )


def _add_build_arguments(parser) -> None:
    parser.add_argument("--model", required=True, help="Identificador do Mac de destino, ex. MacBookPro11,1")
    parser.add_argument("--verbose", action="store_true", help="Boot em modo texto (-v), útil para diagnosticar")
    parser.add_argument("--debug-oc", action="store_true", help="OpenCore em versão DEBUG")
    parser.add_argument("--debug-kext", action="store_true", help="Kexts em versão DEBUG")
    parser.add_argument("--hide-picker", action="store_true", help="Não mostrar o menu do OpenCore")
    parser.add_argument("--timeout", type=int, default=5, help="Segundos até o boot automático (padrão 5)")
    parser.add_argument("--bootx64", action="store_true", help="Usar EFI/BOOT/BOOTx64.efi em vez de System/Library/CoreServices/boot.efi")
    parser.add_argument("--hide-recovery", action="store_true", help="Manter a Recuperação oculta no menu (tecla Espaço mostra)")


def _command_models(args, builder: Builder) -> int:
    for model in builder.supported_models():
        summary = builder.model_summary(model)
        print(f"{model:<16} {summary.get('marketing_name', ''):<52} macOS nativo até {summary.get('max_native_os', '?')}")
    return 0


def _command_releases(args, builder: Builder) -> int:
    for release in recovery.RELEASES:
        print(f"{release.key:<10} {release.name}")
    return 0


def _command_disks(args, builder: Builder) -> int:
    disks = usb.list_disks()
    eligible = [disk for disk in disks if disk.eligible]
    if not eligible:
        print("Nenhum pendrive/disco removível com mídia foi encontrado.")
    for disk in eligible:
        print(disk.describe())
        for partition in disk.partitions:
            print(f"    {partition.letter}:  {partition.filesystem or '?':<6} {partition.size / 1000 ** 3:6.1f} GB  {partition.label}")
    if args.all:
        print("\nDemais discos (nunca são oferecidos para formatação):")
        for disk in disks:
            if not disk.eligible:
                print("  " + disk.describe())
    return 0


def _command_build(args, builder: Builder) -> int:
    result = builder.build(args.model, _build_options(args))
    if args.out:
        request = workflow.Request(model=args.model, options=_build_options(args), folder=Path(args.out))
        workflow.stage(Path(args.out), request, result, None)
        print(f"\nEFI copiado para {args.out}")
    return 0


def _command_recovery(args, builder: Builder) -> int:
    release = recovery.release_by_key(args.os)
    image = recovery.download_recovery(release, builder.work_dir / "Recovery", _Progress())
    print(f"\n{image.folder}")
    return 0


def _command_create(args, builder: Builder) -> int:
    release = None if args.os.lower() in ("none", "nenhum") else recovery.release_by_key(args.os)
    request = workflow.Request(
        model=args.model, release=release, options=_build_options(args), scheme=args.scheme,
        full_installer=args.full_installer or args.installer_mode == "direct", installer_mode=args.installer_mode,
        patcher_packages=not args.no_patcher, auto_post_install=args.auto_post_install, verify=not args.no_verify,
    )

    if args.disk is not None:
        matches = [disk for disk in usb.list_usb_disks() if disk.number == args.disk]
        if not matches:
            print(f"O disco {args.disk} não é um disco removível elegível. Use o comando 'disks' para listar.")
            return 2
        request.disk = matches[0]
        print(f"ATENÇÃO: TODOS os dados de '{request.disk.describe()}' serão APAGADOS.")
        if not args.yes:
            answer = input(f"Digite APAGAR {request.disk.number} para confirmar: ").strip()
            if answer != f"APAGAR {request.disk.number}":
                print("Cancelado; nada foi alterado.")
                return 1
    elif args.volume:
        request.volume = args.volume
    else:
        request.folder = Path(args.folder)

    root = workflow.run(request, builder, _Progress())
    print(f"\nPronto: {root}")
    return 0


def _command_selftest(args, builder: Builder) -> int:
    """Builds every supported model, as upstream's CI does, with default and flipped settings."""
    logging.getLogger().setLevel(logging.WARNING)
    models = [args.model] if args.model else builder.supported_models()
    variants = [
        ("padrão", BuildOptions(show_recovery=False)),
        ("opções invertidas", BuildOptions(verbose=True, debug_opencore=True, debug_kexts=True, show_picker=False, picker_timeout=10, show_recovery=True)),
    ]
    failures = []
    longest = 0
    started = time.monotonic()
    for label, options in variants:
        for model in models:
            try:
                result = builder.build(model, options)
                longest = max([longest] + [len(str(item)) for item in result.folder.rglob("*")])
            except Exception as error:  # report every failure, keep going
                failures.append((model, label, repr(error)))
                print(f"FALHOU  {model} ({label}): {error!r}")
    total = len(models) * len(variants)
    print(f"{total - len(failures)} de {total} montagens OK em {time.monotonic() - started:.0f}s; maior caminho gerado: {longest} caracteres")
    return 1 if failures else 0


def main(argv: list = None) -> int:
    parser = argparse.ArgumentParser(
        prog="OpenCore-Patcher-Windows",
        description="Cria no Windows um pendrive de boot para Mac com OpenCore Legacy Patcher e a Recuperação do macOS.",
    )
    parser.add_argument("--version", action="version", version=f"oclp-windows {__version__}")
    parser.add_argument("--source", help="Pasta dos sources do OpenCore Legacy Patcher (opencore_legacy_patcher + payloads)")
    parser.add_argument("--workdir", help="Pasta de trabalho (padrão: %%LOCALAPPDATA%%\\OCLP-Windows)")
    commands = parser.add_subparsers(dest="command")

    commands.add_parser("gui", help="Abre a janela (padrão quando nenhum comando é informado)")
    commands.add_parser("models", help="Lista os modelos de Mac suportados")
    commands.add_parser("releases", help="Lista as versões do macOS disponíveis")

    disks = commands.add_parser("disks", help="Lista os pendrives detectados")
    disks.add_argument("--all", action="store_true", help="Mostra também os discos que nunca são oferecidos")

    build = commands.add_parser("build", help="Só monta o EFI do OpenCore para um modelo")
    _add_build_arguments(build)
    build.add_argument("--out", help="Copia o EFI pronto para esta pasta")

    fetch = commands.add_parser("recovery", help="Só baixa a Recuperação do macOS")
    fetch.add_argument("--os", required=True, help="tahoe, sequoia, sonoma, ventura, monterey ou big_sur")

    create = commands.add_parser("create", help="Monta o EFI, baixa a Recuperação e grava no destino")
    _add_build_arguments(create)
    create.add_argument("--os", required=True, help="tahoe, sequoia, sonoma, ventura, monterey, big_sur ou none (só OpenCore)")
    target = create.add_mutually_exclusive_group(required=True)
    target.add_argument("--disk", type=int, help="Número do disco removível a FORMATAR (veja 'disks')")
    target.add_argument("--volume", help="Letra de um volume FAT32 já existente no pendrive (não formata)")
    target.add_argument("--folder", help="Apenas prepara os arquivos nesta pasta")
    create.add_argument("--full-installer", action="store_true",
                        help="Com --disk: baixa o instalador completo do macOS (~12 GB) e grava numa segunda partição; o Mac não precisa de internet")
    create.add_argument("--installer-mode", choices=list(workflow.INSTALLER_MODES), default="auto",
                        help="Como o instalador completo vai no pendrive: 'auto' (padrão: 'direct' a partir do Sonoma, 'terminal' antes), "
                             "'terminal' (pkg em exFAT, aberto por um comando na Recuperação; só até o Ventura) "
                             "ou 'direct' (volume HFS+ que inicia direto no instalador, como o do OCLP original; implica --full-installer)")
    create.add_argument("--no-patcher", action="store_true",
                        help="Não levar no pendrive o app do OpenCore Legacy Patcher (~1 GB, baixado do GitHub); os patches pedem baixá-lo no Mac")
    create.add_argument("--auto-post-install", action="store_true",
                        help="Como o OCLP original: aplicar os patches ainda dentro do instalador da Apple (AutoPkg-Assets.pkg, mais ~1 GB). "
                             "Desligado por padrão: num MacBookAir6,2 com Ventura o snapshot do sistema falhou e o Mac ficou em kernel panic; "
                             "sem esta opção os patches são aplicados com o macOS já ligado, pelo aplicar-patches.sh")
    create.add_argument("--scheme", choices=["gpt", "mbr"], default="gpt", help="Esquema de partição ao formatar (padrão gpt)")
    create.add_argument("--yes", action="store_true", help="Não pede a confirmação digitada antes de formatar")
    create.add_argument("--no-verify", action="store_true", help="Não relê os arquivos gravados")

    selftest = commands.add_parser("selftest", help="Monta o EFI de todos os modelos para validar a instalação")
    selftest.add_argument("--model", help="Testa só um modelo")

    args = parser.parse_args(argv)

    if args.command in (None, "gui"):
        from . import gui
        return gui.main(args.source, args.workdir)

    work_dir = Path(args.workdir) if args.workdir else None
    builder = Builder(args.source, work_dir)
    _setup_logging(builder.work_dir)

    handlers = {
        "models": _command_models,
        "releases": _command_releases,
        "disks": _command_disks,
        "build": _command_build,
        "recovery": _command_recovery,
        "create": _command_create,
        "selftest": _command_selftest,
    }
    try:
        return handlers[args.command](args, builder)
    except (workflow.WorkflowError, recovery.RecoveryError, installer.InstallerError, patcherpkg.PackageError, usb.UsbError, ValueError) as error:
        print(f"\nERRO: {error}")
        return 1
    except KeyboardInterrupt:
        print("\nInterrompido.")
        return 130
