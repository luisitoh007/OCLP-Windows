# OpenCore Legacy Patcher para Windows

Cria, a partir de um PC com Windows, um pendrive de boot para instalar o macOS em um Mac antigo
com o [OpenCore Legacy Patcher](https://github.com/dortania/OpenCore-Legacy-Patcher) (OCLP).

O que ele faz:

1. Monta o EFI do OpenCore para o **modelo de Mac que você escolher**, usando o código original
   do OCLP 3.0.0 (pasta `OpenCore-Legacy-Patcher-3.0.0-rc.5`), sem modificá-lo.
2. Baixa da Apple a **Recuperação do macOS** (BaseSystem, ~700 a 850 MB) e confere a assinatura digital.
3. Baixa da Apple o **instalador completo do macOS** (`InstallAssistant.pkg`, ~12 GB, o mesmo arquivo
   que o OCLP original baixa) e confere com o catálogo da Apple.
4. Leva no pendrive o **app do próprio OpenCore Legacy Patcher** (~1 GB, da página de versões do
   OCLP no GitHub, conferido por SHA-256) e dois scripts para **aplicar e desfazer os patches de
   sistema** com segurança, para a pós-instalação não depender de internet.
5. Formata o pendrive e grava tudo nele.

## Como usar

Dê dois cliques em **`Abrir OpenCore-Patcher.cmd`**.

1. Escolha o modelo do Mac (no Mac: menu Apple > Sobre Este Mac > Relatório do Sistema >
   *Identificador do Modelo*, por exemplo `MacBookAir6,2`).
2. Escolha a versão do macOS.
3. Escolha o pendrive (16 GB ou mais com o instalador completo; 4 GB sem ele) e clique em
   **Criar pendrive**. O Windows vai pedir permissão de administrador para formatar.
   **Tudo que estiver no pendrive é apagado.**

Só precisa do Python 3 ([python.org/downloads](https://www.python.org/downloads/) ou
`winget install Python.Python.3.12`); nenhum pacote extra é instalado.

### No Mac

> **macOS Sonoma ou mais novo:** a ferramenta grava o pendrive no [modo direto](#modo-direto-igual-ao-pendrive-do-oclp-original-sem-terminal)
> sozinha, e os passos no Mac são os daquela seção. A Recuperação do Sonoma não abre as partições
> FAT32 e exFAT que o Windows grava, então os passos abaixo valem só até o Ventura.

1. Conecte o pendrive, ligue segurando **Option (Alt)** e escolha **EFI Boot**.
2. No menu do OpenCore, escolha **OPENCORE (dmg)**: é a Recuperação do macOS.
3. No Utilitário de Disco, mostre todos os dispositivos e apague o disco interno em **APFS**, com
   **Mapa de Partição GUID** e o nome **Macintosh HD** (isso apaga o Mac inteiro).
4. Feche o Utilitário de Disco, abra **Utilitários > Terminal** e digite:

   ```
   sh /Volumes/OPENCORE/instalar.sh
   ```

   O script copia o instalador completo do pendrive para o disco interno (alguns minutos, sem barra
   de progresso) e abre a janela do instalador. Deixe o Terminal aberto e escolha **Macintosh HD**.

   Antes disso o script confere a **data do Mac**: com o relógio errado (comum em Mac antigo que
   ficou com a bateria zerada) o instalador diz que está **"danificado" ("damaged")**. Se a data estiver
   antes do dia em que o pendrive foi criado, ou depois da validade dos certificados do instalador
   (lida do `InstallAssistant.pkg` ao criar o pendrive), o script acerta o relógio. Para forçar uma
   data: `DATA=MMDDhhmmAAAA sh /Volumes/OPENCORE/instalar.sh` (UTC).
5. A cada reinício durante a instalação, segure Option, escolha **EFI Boot** e depois
   **macOS Installer** no menu do OpenCore.
6. Pós-instalação: veja a seção abaixo. Só depois dela o Mac inicia sem o pendrive e ganha
   aceleração de vídeo, Wi-Fi etc.

O `LEIA-ME.txt` gravado no pendrive traz os passos exatos para o que aquele pendrive carrega.

## Pós-instalação (patches e OpenCore no disco interno)

Instalar o macOS não termina o serviço: falta aplicar os patches de sistema (vídeo, Wi-Fi etc.) e
gravar o OpenCore no disco interno, para o Mac ligar sem o pendrive. Em Macs que precisam de patches,
o pendrive leva na partição `OPENCORE`:

- **`aplicar-patches.sh`**: com o macOS já instalado e ligado (pelo pendrive), no Terminal:

  ```
  sudo sh /Volumes/OPENCORE/aplicar-patches.sh
  ```

  Instala o app OpenCore-Patcher a partir do `OpenCore-Patcher.pkg` do pendrive (se ainda não
  estiver no Mac) e roda o mesmo patch do botão *Post-Install Root Patch*. Se o patch não chegar
  ao fim, tira de `/Library/Extensions` o que ele acabou de colocar ali (vai para uma pasta de
  reserva, nada é apagado) e o Mac continua ligando como antes. Os logs ficam em
  `diagnostico/patch-*` no pendrive.
- **`desfazer-patches.sh`**: para um Mac que trava na maçã depois dos patches. Na Recuperação
  (EFI Boot > OPENCORE (dmg) > Utilitários > Terminal): `sh /Volumes/OPENCORE/desfazer-patches.sh`.
  No Sonoma ou mais novo, use a cópia do volume do instalador (modo direto), por exemplo
  `sh "/Volumes/Image Volume/desfazer-patches.sh"` iniciando pela entrada **Install macOS ...**.
  Segue o procedimento do OCLP (volta ao último snapshot selado da Apple e limpa
  `/Library/Extensions`) e guarda logs e relatórios de pânico em `diagnostico/desfazer-*`.

Com os patches funcionando, abra o app OpenCore-Patcher e use *Build and Install OpenCore* no disco
interno. O `LEIA-ME.txt` do pendrive traz esses passos na ordem.

**Por que não é automático como no OCLP original.** O pendrive do OCLP original aplica os patches
dentro do instalador da Apple (`AutoPkgInstaller.kext` + `Library/Packages/AutoPkg-Assets.pkg`).
Num MacBookAir6,2 com Ventura 13.7.8, instalado com um pendrive desta ferramenta, esse caminho
falhou no último passo (`bless --create-snapshot`: *Operation not supported*). O kext de vídeo já
estava ativo, mas o resto do patch não entrou, e todo boot terminava em kernel panic no
`AppleIntelFramebufferAzul`. O mesmo patch, rodado com o macOS já ligado pelo `aplicar-patches.sh`,
funcionou. O caminho original continua disponível com `--auto-post-install`; num pendrive assim,
`SEM_OCLP=1 sh /Volumes/OPENCORE/instalar.sh` instala sem a parte automática.

O que não vai no pendrive: o KDK e o MetallibSupportPkg, que alguns Macs e versões do macOS exigem
para os patches. Nesses casos o OpenCore-Patcher baixa pelo próprio Mac (deixe-o na internet).

Modelos que não recebem patches levam só o `OpenCore-Patcher.pkg`, para o *Build and Install
OpenCore*. Para não levar o app: desmarque *Levar o app OpenCore Legacy Patcher no pendrive* ou use
`--no-patcher` (o `aplicar-patches.sh` então pede o app instalado no Mac).

## Dois jeitos de levar o instalador completo

O OCLP original transforma o `InstallAssistant.pkg` em um pendrive que inicia direto no instalador,
usando o `createinstallmedia` da Apple, que só existe no macOS e grava em HFS+, formato que o
Windows não escreve. Esta ferramenta tem dois modos:

### Modo Terminal (padrão; só até o macOS Ventura)

O `InstallAssistant.pkg` vai inteiro para uma segunda partição (exFAT), e o instalador é aberto
pela Recuperação com o comando `sh /Volumes/OPENCORE/instalar.sh`. O pkg também é uma imagem de
disco válida: o app "Install macOS" que já vem na Recuperação o usa quando ele é colocado em
`Contents/SharedSupport/SharedSupport.dmg`, que é o que o script faz.

**Não serve a partir do Sonoma.** No Sonoma a Apple passou o FAT32 e o exFAT para serviços fora do
kernel, e o 14.4 tirou os kexts antigos. A Recuperação dessas versões não monta as duas partições
do pendrive (`diskutil mount` falha; visto num MacBookAir7,2 com a Recuperação do Sonoma 14.8.9).
A do Ventura ainda monta, e foi assim que o MacBookAir6,2 instalou. Para Sonoma, Sequoia e
Tahoe, a ferramenta usa o modo direto sozinha e recusa `--installer-mode terminal`.

| Partição | Formato | Conteúdo |
| --- | --- | --- |
| `OPENCORE` (2 GB) | FAT32 | OpenCore, Recuperação do macOS, `instalar.sh`, `aplicar-patches.sh`, `desfazer-patches.sh`, `LEIA-ME.txt`, `OpenCore-Patcher.pkg` |
| `MACOS` (o resto) | exFAT | `InstallAssistant.pkg`, `instalar.sh` (e `Library/Packages/AutoPkg-Assets.pkg` com `--auto-post-install`) |

### Modo direto (igual ao pendrive do OCLP original, sem Terminal)

Testado num MacBookAir7,2 com Sonoma 14.8.9. É o modo a usar a partir do Sonoma.

A ferramenta grava ela mesma um volume HFS+ com o mesmo conteúdo que o `createinstallmedia`
produz, lendo tudo de dentro do `InstallAssistant.pkg`: o app do instalador, o
`SharedSupport.dmg` (que, como no pendrive da Apple, é o próprio `InstallAssistant.pkg` inteiro;
só a imagem de dentro dele faz o instalador dizer *"danificado"*), a Recuperação daquela versão
do macOS, o `boot.efi` da Apple e o marcador `.IAPhysicalMedia`. No Mac, o menu do OpenCore
mostra a entrada **Install macOS ...**, e o botão de instalar usa o que está no pendrive.

| Partição | Formato | Conteúdo |
| --- | --- | --- |
| `OPENCORE` (2 GB) | FAT32 | OpenCore, `LEIA-ME.txt`, `OpenCore-Patcher.pkg`, `aplicar-patches.sh`, `desfazer-patches.sh` e, como plano B, a Recuperação e o `instalar.sh` |
| `Install macOS ...` (o resto) | HFS+ | volume de boot do instalador (o Windows não mostra esta partição) e cópias do `instalar.sh` e do `desfazer-patches.sh`; com `--auto-post-install`, também `Library/Packages/AutoPkg-Assets.pkg` |

As cópias dos scripts no volume HFS+ existem porque a Recuperação do Sonoma em diante não abre a
partição `OPENCORE`. Iniciando pela entrada **Install macOS ...**, o volume aparece como
`/Volumes/Image Volume` (ali a `OPENCORE` também abre). Pela Recuperação **OPENCORE (dmg)**, ele
aparece com o próprio nome. Por exemplo: `sh "/Volumes/Image Volume/instalar.sh"`, com as aspas.

Com `--auto-post-install`, em pendrives de 16 GB o `AutoPkg-Assets.pkg` não cabe junto com a
partição de 2 GB do plano B; a ferramenta mantém o plano B e deixa o pacote de fora.

No Mac, neste modo:

1. Ligue segurando **Option** e escolha **EFI Boot** (o ícone do OpenCore). Não escolha direto o
   disco do instalador: sem o OpenCore ele não inicia em um Mac sem suporte oficial.
2. No menu do OpenCore, escolha **Install macOS ...**.
3. Apague o disco interno no Utilitário de Disco (APFS, Mapa de Partição GUID, `Macintosh HD`).
4. Escolha **Install macOS ...** na lista e instale. Não precisa de internet nem de Terminal.

Do Sonoma em diante a ferramenta usa este modo sozinha (na janela, a caixa *Pendrive inicia direto
no instalador* fica marcada). Até o Ventura, ative com essa caixa ou com `--installer-mode direct`.
Limites: só partições GPT, e não cobre Macs com chip T2 (faltam os manifestos de boot por modelo).

Sem a opção do instalador completo, o pendrive tem só a partição `OPENCORE`, e o `instalar.sh`
baixa o instalador da Apple pelo próprio Mac (precisa de internet lá). O botão "Reinstalar o macOS"
da Recuperação pode falhar em Macs sem suporte oficial com a mensagem *"Installation requires
downloading important content"*; o script contorna isso.

## Limitações importantes

- **Wi-Fi na Recuperação**: em muitos Macs sem suporte oficial o Wi-Fi só volta depois do
  Root Patch (placas antigas a partir do Monterey; placas BCM4360/BCM43602 a partir do Sonoma).
  Com o instalador completo no pendrive isso não atrapalha a instalação.
- O EFI é montado com os **padrões do OCLP para o modelo de fábrica**. Peças trocadas
  (placa de vídeo, Wi-Fi, SSD NVMe em Mac Pro/iMac) só são detectadas rodando o OCLP no próprio Mac.
- Os patches de sistema (Root Patch) são aplicados no Mac, pelo app original do OCLP que o
  pendrive leva, por meio do `aplicar-patches.sh` (testado num MacBookAir6,2 com Ventura 13.7.8 e
  num MacBookAir7,2 com Sonoma 14.8.9).
  A parte automática do OCLP original (`--auto-post-install`) falhou no MacBookAir6,2; veja
  *Pós-instalação*.

## Linha de comando

```
"Abrir OpenCore-Patcher.cmd" models                      lista os modelos suportados
"Abrir OpenCore-Patcher.cmd" releases                    lista as versões do macOS
"Abrir OpenCore-Patcher.cmd" disks                       lista os pendrives detectados
"Abrir OpenCore-Patcher.cmd" create --model MacBookAir6,2 --os ventura --disk 2 --full-installer
"Abrir OpenCore-Patcher.cmd" create --model MacBookAir6,2 --os ventura --disk 2 --installer-mode direct
"Abrir OpenCore-Patcher.cmd" create --model MacBookAir6,2 --os ventura --disk 2
"Abrir OpenCore-Patcher.cmd" create --model MacBookAir6,2 --os ventura --volume E
"Abrir OpenCore-Patcher.cmd" create --model MacBookAir6,2 --os ventura --folder C:\saida
"Abrir OpenCore-Patcher.cmd" selftest                    monta o EFI de todos os modelos
```

- `--disk N` formata o disco N (pede confirmação digitada).
- `--full-installer` (só com `--disk`) inclui o instalador completo na segunda partição.
- `--installer-mode direct` (só com `--disk`) grava o volume HFS+ que inicia direto no instalador.
  O padrão, `auto`, já faz isso do Sonoma em diante; `terminal` só serve até o Ventura.
- `--no-patcher` não leva o app do OpenCore Legacy Patcher (veja *Pós-instalação*).
- `--auto-post-install` aplica os patches dentro do instalador da Apple, como o OCLP original
  (leva também o `AutoPkg-Assets.pkg`). Não recomendado: veja *Pós-instalação*.
- `--volume E` usa um volume FAT32 que já existe no pendrive, **sem formatar**: só substitui
  `EFI\OC`, `System`, `boot.efi`, `com.apple.recovery.boot`, os scripts e os pacotes do OCLP.
- `--folder` só prepara os arquivos; copie o conteúdo para a raiz de um pendrive FAT32.
- `--os none` grava só o OpenCore.

Se o Mac não mostrar **EFI Boot**, recrie o pendrive com a opção *Lançador em EFI\BOOT\BOOTx64.efi*
(`--bootx64`) ou com partições **MBR** (`--scheme mbr`).

## Onde ficam os arquivos

- `%LOCALAPPDATA%\OCLP-Windows\Build-Folder`: último EFI montado.
- `%LOCALAPPDATA%\OCLP-Windows\Recovery`: Recuperações já baixadas (reaproveitadas na próxima vez).
- `%LOCALAPPDATA%\OCLP-Windows\Installers`: instaladores completos já baixados (~12 GB cada).
- `%LOCALAPPDATA%\OCLP-Windows\Packages`: pacotes do OpenCore Legacy Patcher já baixados. Um
  `OpenCore-Patcher.pkg` ou `AutoPkg-Assets.pkg` ao lado da pasta dos sources é usado sem baixar,
  se conferir com o SHA-256 publicado no GitHub.
- `%LOCALAPPDATA%\OCLP-Windows\oclp-windows.log`: registro.

## Como funciona por dentro

- `oclp_windows/compat.py` substitui os módulos exclusivos do macOS (PyObjC/IOKit, `py_sip_xnu`,
  `curses`) por versões inertes, para que o gerador de EFI original rode no Windows. O caminho usado
  é o mesmo do OCLP quando se escolhe outro modelo em *Settings > Target Model*.
- `oclp_windows/recovery.py` fala o mesmo protocolo da Recuperação pela Internet dos Macs,
  seguindo o `macrecovery.py` do OpenCorePkg (acidanthera, BSD-3-Clause).
- `oclp_windows/installer.py` acha o instalador completo no catálogo de atualizações da Apple
  (o mesmo que o OCLP consulta), baixa com retomada e gera o `instalar.sh`.
- `oclp_windows/containers.py` lê os formatos da Apple sem extrair nada para o disco: xar (pkg),
  dmg (UDIF), HFS+, pbzx, cpio e a imagem BXDIFF50 da Recuperação.
- `oclp_windows/hfsplus.py` grava um volume HFS+ do zero (o Windows não tem esse formato), e
  `oclp_windows/installmedia.py` monta com ele o volume de boot do instalador. Depois de gravar,
  o volume é relido por um leitor separado e cada arquivo é conferido por SHA-256.
- `oclp_windows/patcherpkg.py` acha no GitHub a versão do OCLP que corresponde aos sources em uso
  (os sources de um pré-lançamento dizem `3.0.0`, a versão publicada chama `3.0.0-rc.5`), baixa
  os pacotes com retomada e confere tamanho, SHA-256 e identificador de cada um.
- `oclp_windows/postinstall.py` gera o `aplicar-patches.sh` e o `desfazer-patches.sh` (ASCII,
  fim de linha LF, como o `/bin/sh` do Mac espera).
- `oclp_windows/usb.py` só oferece discos USB/SD, nunca o disco do Windows, e confere número,
  tamanho, serial e nome do disco de novo imediatamente antes de apagar. A gravação direta na
  partição HFS+ recusa qualquer posição fora dela.

OpenCore Legacy Patcher: Copyright (c) 2020-2025 Dhinak G, Mykola Grymalyuk e colaboradores
(veja `LICENSE.txt` na pasta dos sources). Esta ferramenta não é oficial nem mantida pela Dortania.
