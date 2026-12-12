"""
gui.py: tkinter window (standard library only, nothing to install).
"""

import queue
import ctypes
import logging
import threading
import tkinter as tk

from pathlib import Path
from tkinter import ttk, messagebox, filedialog
from tkinter.scrolledtext import ScrolledText

from . import __version__, recovery, usb, workflow
from .builder import Builder, BuildOptions

OPENCORE_ONLY = "Somente OpenCore (sem instalador do macOS)"
STAGE_LABELS = {"download": "Baixando", "verify": "Verificando", "copy": "Copiando para o pendrive"}

MONTEREY_KERNEL = 21
SONOMA_KERNEL = 23


class _QueueHandler(logging.Handler):
    def __init__(self, events: queue.Queue) -> None:
        super().__init__()
        self.events = events

    def emit(self, record: logging.LogRecord) -> None:
        self.events.put(("log", record.getMessage()))


class App:

    def __init__(self, root: tk.Tk, builder: Builder) -> None:
        self.root = root
        self.builder = builder
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.worker = None
        self.disks = []
        self.volumes = []

        self.models = builder.supported_models()
        self.model_labels = [f"{model}  -  {builder.marketing_name(model)}" for model in self.models]

        self.model_var = tk.StringVar()
        self.release_var = tk.StringVar(value=recovery.RELEASES[1].name)
        self.target_var = tk.StringVar(value="disk")
        self.disk_var = tk.StringVar()
        self.volume_var = tk.StringVar()
        self.folder_var = tk.StringVar()
        self.scheme_var = tk.StringVar(value="GPT (recomendado)")
        self.verbose_var = tk.BooleanVar(value=False)
        self.show_recovery_var = tk.BooleanVar(value=True)
        self.bootx64_var = tk.BooleanVar(value=False)
        self.full_installer_var = tk.BooleanVar(value=True)
        self.direct_var = tk.BooleanVar(value=False)
        self.direct_choice = False  # what the user ticked; from Sonoma on the box is forced on
        self.patcher_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value="Pronto.")

        self._build_window()
        self._sync_direct_box()

        handler = _QueueHandler(self.events)
        logging.getLogger().addHandler(handler)
        logging.getLogger().setLevel(logging.INFO)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._poll)
        self._refresh_disks()

    # Layout

    def _build_window(self) -> None:
        self.root.title(f"OpenCore Legacy Patcher para Windows {__version__}")
        self.root.minsize(760, 640)
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)

        # 1. Model
        frame = ttk.LabelFrame(outer, text=" 1. Mac que vai receber o macOS ", padding=10)
        frame.grid(row=0, column=0, sticky="ew")
        frame.columnconfigure(0, weight=1)
        self.model_box = ttk.Combobox(frame, textvariable=self.model_var, values=self.model_labels, state="readonly", height=20)
        self.model_box.grid(row=0, column=0, sticky="ew")
        self.model_box.bind("<<ComboboxSelected>>", lambda _event: self._update_hints())
        self.model_hint = ttk.Label(frame, wraplength=700, justify="left", foreground="#444444",
                                    text="No Mac: menu Apple > Sobre Este Mac > Relatório do Sistema > Identificador do Modelo.")
        self.model_hint.grid(row=1, column=0, sticky="w", pady=(6, 0))

        # 2. macOS
        frame = ttk.LabelFrame(outer, text=" 2. macOS ", padding=10)
        frame.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        frame.columnconfigure(0, weight=1)
        releases = [release.name for release in recovery.RELEASES] + [OPENCORE_ONLY]
        self.release_box = ttk.Combobox(frame, textvariable=self.release_var, values=releases, state="readonly")
        self.release_box.grid(row=0, column=0, sticky="ew")
        self.release_box.bind("<<ComboboxSelected>>", lambda _event: self._update_hints())
        self.release_hint = ttk.Label(frame, wraplength=700, justify="left", foreground="#444444",
                                      text="O pendrive leva a Recuperação oficial da Apple; o macOS completo é baixado pelo próprio Mac durante a instalação.")
        self.release_hint.grid(row=1, column=0, sticky="w", pady=(6, 0))

        # 3. Target
        frame = ttk.LabelFrame(outer, text=" 3. Destino ", padding=10)
        frame.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        frame.columnconfigure(1, weight=1)

        ttk.Radiobutton(frame, text="Formatar o pendrive (apaga tudo):", variable=self.target_var, value="disk").grid(row=0, column=0, sticky="w")
        self.disk_box = ttk.Combobox(frame, textvariable=self.disk_var, state="readonly")
        self.disk_box.grid(row=0, column=1, sticky="ew", padx=(8, 8))
        self.disk_box.bind("<<ComboboxSelected>>", lambda _event: self.target_var.set("disk"))
        self.refresh_button = ttk.Button(frame, text="Atualizar", command=self._refresh_disks)
        self.refresh_button.grid(row=0, column=2)

        ttk.Radiobutton(frame, text="Usar volume FAT32 existente (não formata):", variable=self.target_var, value="volume").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.volume_box = ttk.Combobox(frame, textvariable=self.volume_var, state="readonly")
        self.volume_box.grid(row=1, column=1, sticky="ew", padx=(8, 8), pady=(6, 0))
        self.volume_box.bind("<<ComboboxSelected>>", lambda _event: self.target_var.set("volume"))

        ttk.Radiobutton(frame, text="Só preparar os arquivos em uma pasta:", variable=self.target_var, value="folder").grid(row=2, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(frame, textvariable=self.folder_var).grid(row=2, column=1, sticky="ew", padx=(8, 8), pady=(6, 0))
        ttk.Button(frame, text="Procurar...", command=self._browse_folder).grid(row=2, column=2, pady=(6, 0))

        # Options
        frame = ttk.LabelFrame(outer, text=" Opções ", padding=10)
        frame.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        ttk.Checkbutton(frame, text="Incluir o instalador completo do macOS (baixa ~12 GB; o Mac instala sem internet; pendrive de 16 GB ou mais)",
                        variable=self.full_installer_var, command=self._update_hints).grid(row=0, column=0, columnspan=3, sticky="w")
        self.target_var.trace_add("write", lambda *_args: self._update_hints())
        self.direct_check = ttk.Checkbutton(frame, text="Pendrive inicia direto no instalador, como o do OCLP original, sem o passo do Terminal (sempre, a partir do Sonoma)",
                                            variable=self.direct_var, command=self._direct_toggled)
        self.direct_check.grid(row=1, column=0, columnspan=3, sticky="w")
        ttk.Checkbutton(frame, text="Levar o app OpenCore Legacy Patcher no pendrive, para os patches depois da instalação sem internet (baixa ~1 GB na primeira vez)",
                        variable=self.patcher_var).grid(row=2, column=0, columnspan=3, sticky="w")
        ttk.Checkbutton(frame, text="Mostrar a Recuperação direto no menu do OpenCore", variable=self.show_recovery_var).grid(row=3, column=0, sticky="w")
        ttk.Checkbutton(frame, text="Boot em modo texto (-v), para diagnosticar travamentos", variable=self.verbose_var).grid(row=4, column=0, sticky="w")
        ttk.Checkbutton(frame, text="Lançador em EFI\\BOOT\\BOOTx64.efi (só se o Mac não mostrar 'EFI Boot')", variable=self.bootx64_var).grid(row=5, column=0, sticky="w")
        ttk.Label(frame, text="Partições ao formatar:").grid(row=3, column=1, sticky="e", padx=(30, 6))
        ttk.Combobox(frame, textvariable=self.scheme_var, values=["GPT (recomendado)", "MBR"], state="readonly", width=18).grid(row=3, column=2, sticky="w")

        # Actions
        frame = ttk.Frame(outer)
        frame.grid(row=4, column=0, sticky="ew", pady=(12, 0))
        frame.columnconfigure(2, weight=1)
        self.start_button = ttk.Button(frame, text="Criar pendrive", command=self._start)
        self.start_button.grid(row=0, column=0)
        self.cancel_button = ttk.Button(frame, text="Cancelar", command=self._cancel, state="disabled")
        self.cancel_button.grid(row=0, column=1, padx=(8, 12))
        self.progress = ttk.Progressbar(frame, mode="determinate", maximum=1000)
        self.progress.grid(row=0, column=2, sticky="ew")
        ttk.Label(outer, textvariable=self.status_var).grid(row=5, column=0, sticky="w", pady=(6, 0))

        self.log = ScrolledText(outer, height=12, state="disabled", wrap="word", font=("Consolas", 9))
        self.log.grid(row=6, column=0, sticky="nsew", pady=(6, 0))
        outer.rowconfigure(6, weight=1)

    # Selections

    def _selected_model(self):
        index = self.model_box.current()
        return self.models[index] if index >= 0 else None

    def _selected_release(self):
        name = self.release_var.get()
        for release in recovery.RELEASES:
            if release.name == name:
                return release
        return None

    def _direct_toggled(self) -> None:
        self.direct_choice = self.direct_var.get()
        self._update_hints()

    def _sync_direct_box(self) -> None:
        # Sonoma's Recovery cannot open the drive's FAT32/exFAT partitions: no Terminal mode from there on
        direct_check = getattr(self, "direct_check", None)
        if direct_check is None:
            return
        if workflow.resolve_installer_mode(self._selected_release()) == "direct":
            self.direct_var.set(True)
            direct_check.configure(state="disabled")
        else:
            self.direct_var.set(self.direct_choice)
            direct_check.configure(state="normal")

    def _update_hints(self) -> None:
        model = self._selected_model()
        release = self._selected_release()
        self._sync_direct_box()
        if model is None:
            return
        summary = self.builder.model_summary(model)
        self.model_hint.configure(text=f"Processador {summary['cpu_generation']}  |  último macOS oficial deste modelo: {summary['max_native_os']}")

        if release is None:
            self.release_hint.configure(foreground="#444444", text="Grava só o OpenCore: use quando já tiver um instalador do macOS em outro pendrive ou no disco.")
            return

        wifi_needs_patches = (summary["legacy_wifi"] and release.kernel >= MONTEREY_KERNEL) or (summary["modern_wifi"] and release.kernel >= SONOMA_KERNEL)
        carries_installer = self.full_installer_var.get() and self.target_var.get() == "disk"
        if carries_installer:
            note = f" O Wi-Fi deste Mac só volta no {release.name} depois dos patches pós-instalação." if wifi_needs_patches else ""
            how = "O pendrive inicia direto no instalador completo da Apple" if self.direct_var.get() else "O pendrive leva a Recuperação e o instalador completo da Apple"
            self.release_hint.configure(
                foreground="#444444",
                text=how + "; o Mac não precisa de internet para instalar." + note,
            )
        elif wifi_needs_patches:
            self.release_hint.configure(
                foreground="#a04000",
                text=f"Atenção: o Wi-Fi deste Mac só funciona no {release.name} depois dos patches pós-instalação. "
                     "Para instalar, ligue o Mac à internet por cabo (Ethernet ou adaptador USB/Thunderbolt).",
            )
        else:
            self.release_hint.configure(
                foreground="#444444",
                text="O pendrive leva só a Recuperação da Apple; o macOS completo é baixado pelo próprio Mac durante a instalação (precisa de internet no Mac).",
            )

    def _browse_folder(self) -> None:
        folder = filedialog.askdirectory(title="Pasta onde preparar os arquivos")
        if folder:
            self.folder_var.set(folder)
            self.target_var.set("folder")

    # Disks

    def _refresh_disks(self) -> None:
        self.refresh_button.configure(state="disabled")
        self.status_var.set("Procurando pendrives...")

        def scan():
            try:
                self.events.put(("disks", usb.list_usb_disks()))
            except Exception as error:
                self.events.put(("disks_error", str(error)))

        threading.Thread(target=scan, daemon=True).start()

    def _show_disks(self, disks: list) -> None:
        self.disks = disks
        self.volumes = [(disk, partition) for disk in disks for partition in disk.partitions if partition.letter and partition.filesystem.upper() == "FAT32"]

        self.disk_box.configure(values=[disk.describe() for disk in disks])
        self.disk_var.set(disks[0].describe() if disks else "")
        labels = [f"{partition.letter}:  {partition.label or 'sem nome'}  -  {partition.size / 1000 ** 3:.1f} GB  (disco {disk.number}: {disk.name.strip()})" for disk, partition in self.volumes]
        self.volume_box.configure(values=labels)
        self.volume_var.set(labels[0] if labels else "")

        self.refresh_button.configure(state="normal")
        self.status_var.set(f"{len(disks)} pendrive(s) encontrado(s)." if disks else "Nenhum pendrive encontrado. Conecte um e clique em Atualizar.")

    # Run

    def _start(self) -> None:
        model = self._selected_model()
        if model is None:
            messagebox.showwarning("Modelo", "Escolha o modelo do Mac de destino.")
            return

        request = workflow.Request(
            model=model,
            release=self._selected_release(),
            options=BuildOptions(verbose=self.verbose_var.get(), bootx64=self.bootx64_var.get(), show_recovery=self.show_recovery_var.get()),
            scheme="mbr" if self.scheme_var.get().startswith("MBR") else "gpt",
            patcher_packages=self.patcher_var.get(),
        )

        target = self.target_var.get()
        if target == "disk":
            index = self.disk_box.current()
            if index < 0:
                messagebox.showwarning("Destino", "Nenhum pendrive selecionado. Conecte um e clique em Atualizar.")
                return
            request.disk = self.disks[index]
            request.full_installer = self.full_installer_var.get() and request.release is not None
            request.installer_mode = "direct" if request.full_installer and self.direct_var.get() else "auto"
            if not messagebox.askyesno(
                "Apagar o pendrive?",
                f"TODOS os dados deste disco serão APAGADOS:\n\n{request.disk.describe()}\n\nDeseja continuar?",
                icon="warning", default="no",
            ):
                return
        elif target == "volume":
            index = self.volume_box.current()
            if index < 0:
                messagebox.showwarning("Destino", "Nenhum volume FAT32 em pendrive foi encontrado.")
                return
            request.volume = self.volumes[index][1].letter
        else:
            if not self.folder_var.get().strip():
                messagebox.showwarning("Destino", "Informe a pasta de destino.")
                return
            request.folder = Path(self.folder_var.get().strip())

        self.cancel.clear()
        self._set_running(True)
        self.progress.configure(value=0)

        def work():
            try:
                root = workflow.run(request, self.builder, lambda stage, done, total: self.events.put(("progress", stage, done, total)), self.cancel)
                self.events.put(("done", str(root)))
            except workflow.Cancelled:
                self.events.put(("failed", "Operação cancelada."))
            except Exception as error:
                logging.exception("Falha")
                self.events.put(("failed", str(error)))

        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def _cancel(self) -> None:
        self.cancel.set()
        self.status_var.set("Cancelando...")

    def _set_running(self, running: bool) -> None:
        self.start_button.configure(state="disabled" if running else "normal")
        self.cancel_button.configure(state="normal" if running else "disabled")
        self.refresh_button.configure(state="disabled" if running else "normal")

    def _on_close(self) -> None:
        if self.worker is not None and self.worker.is_alive():
            if not messagebox.askyesno("Sair", "Há uma operação em andamento. Cancelar e sair?", default="no"):
                return
            self.cancel.set()
        self.root.destroy()

    def _append_log(self, text: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _poll(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]
                if kind == "log":
                    self._append_log(event[1])
                    if event[1].startswith("=="):
                        self.status_var.set(event[1].strip("= "))
                        self.progress.configure(value=0)
                elif kind == "progress":
                    _, stage, done, total = event
                    if total:
                        self.progress.configure(value=done * 1000 / total)
                        self.status_var.set(f"{STAGE_LABELS.get(stage, stage)}: {done / 2 ** 20:.0f} de {total / 2 ** 20:.0f} MB")
                elif kind == "disks":
                    self._show_disks(event[1])
                elif kind == "disks_error":
                    self.refresh_button.configure(state="normal")
                    self.status_var.set("Não foi possível listar os discos.")
                    self._append_log(event[1])
                elif kind == "done":
                    self._set_running(False)
                    self.progress.configure(value=1000)
                    self.status_var.set(f"Concluído: {event[1]}")
                    messagebox.showinfo(
                        "Concluído",
                        f"Arquivos gravados em {event[1]}\n\n"
                        "No Mac: ligue segurando a tecla Option (Alt), escolha 'EFI Boot' e depois 'OPENCORE (dmg)'.\n"
                        "As instruções completas estão no arquivo LEIA-ME.txt do pendrive.",
                    )
                    self._refresh_disks()
                elif kind == "failed":
                    self._set_running(False)
                    self.status_var.set("Falhou: " + event[1])
                    self._append_log("ERRO: " + event[1])
                    messagebox.showerror("Não foi possível concluir", event[1])
        except queue.Empty:
            pass
        self.root.after(100, self._poll)


def main(source: str = None, workdir: str = None) -> int:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    root = tk.Tk()
    try:
        builder = Builder(source, Path(workdir) if workdir else None)
    except Exception as error:
        root.withdraw()
        messagebox.showerror("OpenCore Legacy Patcher para Windows", str(error))
        return 1

    log_file = logging.FileHandler(builder.work_dir / "oclp-windows.log", encoding="utf-8")
    log_file.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logging.getLogger().addHandler(log_file)

    App(root, builder)
    root.mainloop()
    return 0
