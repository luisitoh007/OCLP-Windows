"""
postinstall.py: scripts for the root patches, to run on the Mac once macOS is installed.

Upstream applies the root patches inside Apple's installer (AutoPkg-Assets.pkg,
see patcherpkg.py). On a MacBookAir6,2 with Ventura 13.7.8 that run failed at
its very last step, 'bless --create-snapshot' ("Operation not supported"),
after the Auxiliary Kernel Collection with the graphics kexts had already been
forced: the Mac booted the sealed system plus half of the patches and every
boot ended in a kernel panic in AppleIntelFramebufferAzul. The same patch run
with macOS up and running went through. So the drive carries:

  aplicar-patches.sh   for the Terminal of the installed macOS (sudo): installs
                       the app from OpenCore-Patcher.pkg when needed, runs
                       'OpenCore-Patcher --patch_sys_vol' and, when it does not
                       end in "Patching complete", moves out of
                       /Library/Extensions what the run had put there, so the
                       Mac keeps booting as before
  desfazer-patches.sh  for the Terminal of the Recovery: OCLP's documented fix
                       for a Mac stuck after root patching (last sealed
                       snapshot, /Library/Extensions cleaned)

Both write their logs to 'diagnostico' next to themselves (on the drive) and
are plain ASCII with LF line endings.
"""

from pathlib import Path

APPLY_SCRIPT_NAME = "aplicar-patches.sh"
UNDO_SCRIPT_NAME = "desfazer-patches.sh"
LOG_FOLDER = "diagnostico"


_APPLY_SCRIPT = r"""#!/bin/sh
# Aplica os patches de sistema (Root Patch) do OpenCore Legacy Patcher com o
# macOS ja instalado e ligado, com protecao contra o Mac travar na maca.
#
# No Terminal do macOS (Aplicativos > Utilitarios > Terminal):
#     sudo sh /Volumes/@LABEL@/aplicar-patches.sh
#
# Se o patch nao terminar (ex.: falha ao criar o snapshot do sistema), o script
# tira de /Library/Extensions o que o patch acabou de colocar ali (vai para uma
# pasta de reserva, nada e apagado) e o Mac continua ligando como antes.

HERE="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="/Library/Application Support/Dortania/OpenCore-Patcher.app"
APP="$APP_DIR/Contents/MacOS/OpenCore-Patcher"
EXT="/Library/Extensions"
STAMP="$(date +%Y%m%d-%H%M%S)"
SPARE="/Library/Extensions-removidas-OCLP-$STAMP"
OUT="$HERE/@LOGS@/patch-$STAMP"

fail() {
    echo ""
    echo "ERRO: $*"
    exit 1
}

echo ""
echo "Aplicando os patches do OpenCore Legacy Patcher"
echo "-----------------------------------------------"

[ "$(id -u)" = "0" ] || fail "rode com sudo:  sudo sh $HERE/@APPLY@"
mkdir -p "$OUT" || fail "nao consegui criar $OUT"

# 1. App OpenCore-Patcher (instalado do pendrive se ainda nao estiver no Mac)
if [ ! -x "$APP" ]; then
    PKG=""
    for candidate in "$HERE/@PKG@" /Volumes/*/@PKG@; do
        if [ -f "$candidate" ]; then
            PKG="$candidate"
            break
        fi
    done
    [ -n "$PKG" ] || fail "o app OpenCore-Patcher nao esta instalado e nao achei @PKG@ no pendrive. Baixe o OpenCore Legacy Patcher no Mac e rode de novo."
    echo "1/3 Instalando o app OpenCore-Patcher ($PKG)..."
    installer -pkg "$PKG" -target / > "$OUT/instalar-app.txt" 2>&1 || fail "a instalacao do app falhou (veja $OUT/instalar-app.txt)."
    [ -x "$APP" ] || fail "o app foi instalado, mas nao achei $APP"
else
    echo "1/3 App OpenCore-Patcher ja instalado."
fi

# Estado antes, para diagnostico
{
    echo "== data";                 date
    echo "== sw_vers";              sw_vers
    echo "== csrutil";              csrutil status; csrutil authenticated-root status
    echo "== csr-active-config";    nvram csr-active-config
    echo "== boot-args";            sysctl -n kern.bootargs
    echo "== FileVault";            fdesetup status
    echo "== snapshots";            diskutil apfs listSnapshots /
    echo "== bless --info";         bless --info /
    echo "== diskutil info /";      diskutil info /
    echo "== mount";                mount
    echo "== /Library/Extensions";  ls -la "$EXT"
    echo "== KernelCollections";    ls -la /Library/KernelCollections
} > "$OUT/estado-antes.txt" 2>&1
ls "$EXT" > "$OUT/extensions-antes.lst" 2>/dev/null

# O OpenCore-Patcher nao aplica patches com o FileVault ligado
if ! fdesetup status 2>/dev/null | grep -q "FileVault is Off"; then
    fail "o FileVault esta ligado. Va em Ajustes do Sistema > Privacidade e Seguranca > FileVault > Desativar, espere terminar e rode de novo."
fi

# 2. Patch
echo "2/3 Aplicando os patches (leva alguns minutos, nao feche o Terminal)..."
echo ""
"$APP" --patch_sys_vol 2>&1 | tee "$OUT/saida.txt"
cp /Users/Shared/OpenCore-Patcher_*.log "$OUT/" 2>/dev/null
echo ""

if grep -q "Patching complete" "$OUT/saida.txt"; then
    ls -la "$EXT" > "$OUT/extensions-depois.txt" 2>&1
    diskutil apfs listSnapshots / > "$OUT/snapshots-depois.txt" 2>&1
    echo "3/3 Patches aplicados por completo."
    echo ""
    echo "PRONTO. Reinicie o Mac (menu Apple > Reiniciar). Enquanto o OpenCore nao estiver no"
    echo "disco interno, deixe o pendrive conectado."
    echo "Se depois de reiniciar o Mac travar na maca: ligue pelo pendrive, entre na Recuperacao,"
    echo "abra Utilitarios > Terminal e digite:  sh $HERE/@UNDO@"
    exit 0
fi

if grep -q "No Root Patches required" "$OUT/saida.txt"; then
    echo "O OpenCore-Patcher diz que este Mac nao precisa de patches. Nada foi alterado."
    exit 0
fi

# 3. Nao terminou: tira o que o patch colocou em /Library/Extensions
echo "3/3 O patch NAO terminou. Desfazendo para o Mac continuar ligando..."
ls "$EXT" 2>/dev/null | while read -r kext; do
    [ -n "$kext" ] || continue
    grep -qxF "$kext" "$OUT/extensions-antes.lst" && continue
    mkdir -p "$SPARE"
    mv "$EXT/$kext" "$SPARE/" && echo "    movida: $kext"
done
ls -la "$EXT" > "$OUT/extensions-depois.txt" 2>&1
echo ""
echo "Desfeito: o Mac continua ligando como antes, ainda sem os patches."
echo "Os logs estao no pendrive, em $OUT"
echo "Nao precisa ir para a Recuperacao."
exit 2
"""


_UNDO_SCRIPT = r"""#!/bin/sh
# Desfaz os patches de sistema (Root Patch) do OpenCore Legacy Patcher e guarda
# os logs no pendrive para diagnostico. Para o Mac que trava na maca depois
# dos patches.
#
# No Terminal da Recuperacao (Option > EFI Boot > Recuperacao > Utilitarios > Terminal):
#     sh /Volumes/@LABEL@/desfazer-patches.sh
#
# Segue o procedimento do OCLP para "Stuck on boot after root patching":
#   mount -uw + bless --last-sealed-snapshot + limpar /Library/Extensions.
# As kexts de /Library/Extensions vao para uma pasta de reserva no disco
# (nada e apagado). Outro nome de disco:  SISTEMA="/Volumes/Nome" sh ...

HERE="$(cd "$(dirname "$0")" && pwd)"
STAMP="$(date +%Y%m%d-%H%M%S)"
OUT="$HERE/@LOGS@/desfazer-$STAMP"

fail() {
    echo ""
    echo "ERRO: $*"
    exit 1
}

echo ""
echo "Desfazendo os patches de sistema do OpenCore Legacy Patcher"
echo "------------------------------------------------------------"

# Volume do sistema: o que tem macOS e um volume "<nome> - Data" ao lado
SYS="$SISTEMA"
if [ -z "$SYS" ]; then
    for candidate in "/Volumes/Macintosh HD" /Volumes/*; do
        if [ -f "$candidate/System/Library/CoreServices/SystemVersion.plist" ] && [ -d "$candidate - Data" ]; then
            SYS="$candidate"
            break
        fi
    done
fi
[ -n "$SYS" ] || fail "nao achei o macOS instalado com o volume de dados montado. No Utilitario de Disco, selecione o volume '... - Data' do disco interno, clique em Montar e rode de novo. Se pedir, digite:  ls /Volumes  e mande uma foto da tela."
DATA="$SYS - Data"
[ -d "$DATA" ] || fail "nao achei '$DATA'. No Utilitario de Disco, monte esse volume e rode de novo."
echo "Sistema: $SYS"
mkdir -p "$OUT" || fail "nao consegui criar $OUT"

# 1. Diagnostico: logs do OpenCore-Patcher, relatorios de erro e estado do sistema
echo "1/3 Copiando logs e relatorios para o pendrive..."
[ -d "$DATA/private/var/root/Library/Logs" ] && cp -R "$DATA/private/var/root/Library/Logs" "$OUT/root-Library-Logs" 2>/dev/null
[ -d "$DATA/Library/Logs" ] && cp -R "$DATA/Library/Logs" "$OUT/Library-Logs" 2>/dev/null
[ -f "$DATA/Users/Shared/.com.dortania.opencore-legacy-patcher.plist" ] && \
    cp "$DATA/Users/Shared/.com.dortania.opencore-legacy-patcher.plist" "$OUT/oclp-settings.plist" 2>/dev/null
for log in "$DATA"/Users/Shared/*.log "$DATA"/Users/Shared/.OCLP*; do
    [ -f "$log" ] && cp "$log" "$OUT/" 2>/dev/null
done
{
    echo "== data (UTC)";            date -u
    echo "== snapshots";             diskutil apfs listSnapshots "$SYS"
    echo "== bless --info";          bless --info "$SYS" 2>&1
    echo "== volumes montados";      mount
    echo "== /System/Library/Extensions (graficos)"
    ls -la "$SYS/System/Library/Extensions" 2>&1 | grep -i -E "Graphics|Framebuffer|GPU|Accel|NVDA|AMD|ATI|GeForce|Radeon"
    echo "== /Library/Extensions";   ls -la "$DATA/Library/Extensions" 2>&1
    echo "== KernelCollections";     ls -la "$DATA/Library/KernelCollections" 2>&1
    echo "== Dortania";              ls -la "$DATA/Library/Application Support/Dortania" 2>&1
    echo "== LaunchAgents";          ls -la "$DATA/Library/LaunchAgents" 2>&1
    echo "== LaunchDaemons";         ls -la "$DATA/Library/LaunchDaemons" 2>&1
    echo "== SystemVersion";         cat "$SYS/System/Library/CoreServices/SystemVersion.plist" 2>&1
} > "$OUT/estado-antes.txt" 2>&1
echo "    Logs em $OUT"

# 2. Volta o sistema ao snapshot original da Apple (sem os patches)
echo "2/3 Voltando o sistema ao snapshot original da Apple..."
mount -uw "$SYS" || fail "nao consegui montar '$SYS' para gravacao."
bless --mount "$SYS" --bootefi --last-sealed-snapshot || fail "o comando bless falhou (veja a mensagem acima e mande uma foto)."

# 3. Kexts que os patches deixam em /Library/Extensions: vao para uma pasta de reserva
echo "3/3 Tirando as kexts dos patches de /Library/Extensions..."
EXT="$DATA/Library/Extensions"
SPARE="$DATA/Library/Extensions-removidas-OCLP-$STAMP"
if [ -d "$EXT" ]; then
    ls "$EXT" | grep -v "HighPoint\|SoftRAID" | while read -r kext; do
        [ -n "$kext" ] || continue
        mkdir -p "$SPARE"
        mv "$EXT/$kext" "$SPARE/" && echo "    movida: $kext"
    done
fi
{
    echo "== snapshots (depois)";    diskutil apfs listSnapshots "$SYS"
    echo "== /Library/Extensions (depois)"; ls -la "$EXT" 2>&1
} > "$OUT/estado-depois.txt" 2>&1

echo ""
echo "PRONTO. Os patches foram desfeitos."
echo "Reinicie segurando Option, escolha 'EFI Boot' e, no OpenCore, o disco do macOS."
echo "Se o OpenCore-Patcher oferecer os patches de novo, responda NAO e leve o pendrive"
echo "com a pasta '@LOGS@' para analisar."
"""


def _render(template: str, label: str, package_name: str) -> bytes:
    text = (template.replace("@LABEL@", label)
                    .replace("@LOGS@", LOG_FOLDER)
                    .replace("@APPLY@", APPLY_SCRIPT_NAME)
                    .replace("@UNDO@", UNDO_SCRIPT_NAME)
                    .replace("@PKG@", package_name))
    # Read by /bin/sh on the Mac: LF only, ASCII only (no locale surprises in the Recovery)
    return text.encode("ascii")


def apply_script(label: str, package_name: str = "OpenCore-Patcher.pkg") -> bytes:
    return _render(_APPLY_SCRIPT, label, package_name)


def undo_script(label: str) -> bytes:
    return _render(_UNDO_SCRIPT, label, "OpenCore-Patcher.pkg")


def write_scripts(root: Path, label: str, package_name: str = "OpenCore-Patcher.pkg") -> list:
    """Writes both scripts at the top of 'root'. Returns their names."""
    root = Path(root)
    (root / APPLY_SCRIPT_NAME).write_bytes(apply_script(label, package_name))
    (root / UNDO_SCRIPT_NAME).write_bytes(undo_script(label))
    return [APPLY_SCRIPT_NAME, UNDO_SCRIPT_NAME]
