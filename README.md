# OCLP-Windows

**Crie no Windows um pendrive para instalar o macOS em Macs antigos sem suporte oficial**, usando o
[OpenCore Legacy Patcher](https://github.com/dortania/OpenCore-Legacy-Patcher) (OCLP).

O OCLP original só roda no macOS. Esta ferramenta faz o mesmo pendrive a partir de um PC com
Windows, útil quando o Mac está com o disco apagado, travado ou sem sistema e não há outro Mac por
perto.

> ⚠️ **Projeto não oficial.** Não é feito nem mantido pela Dortania. Use por sua conta e risco:
> o pendrive escolhido é **formatado** e a instalação **apaga o disco do Mac**.

*English: unofficial Windows front-end for OpenCore Legacy Patcher. It builds the OpenCore EFI for
the Mac model you pick (using the unmodified OCLP 3.0.0 sources), downloads macOS Recovery and the
full installer from Apple, and writes a bootable USB drive from Windows. The UI and docs are in
Brazilian Portuguese.*

## O que ele faz

1. Monta o EFI do OpenCore para o **modelo de Mac que você escolher**, com o código original do
   OCLP 3.0.0-rc.5 (incluído neste repositório, sem modificações).
2. Baixa da Apple a **Recuperação do macOS** e o **instalador completo** (`InstallAssistant.pkg`,
   ~12 GB) e confere as assinaturas.
3. Leva no pendrive o **app do OpenCore Legacy Patcher** e scripts para **aplicar e desfazer os
   patches de sistema** (vídeo, Wi-Fi etc.) depois da instalação.
4. Formata o pendrive e grava tudo. Só oferece discos USB/SD, nunca o disco do Windows.

## O que você precisa

- PC com **Windows 10 ou 11** e permissão de administrador (para formatar o pendrive).
- **Python 3** (testado com 3.12). Não precisa instalar nenhum pacote extra.
- **Pendrive de 16 GB ou mais** (4 GB se não levar o instalador completo).
- Internet no PC para os downloads (~13 GB na primeira vez; depois fica guardado).

## Como usar

1. Instale o Python 3 em [python.org/downloads](https://www.python.org/downloads/) ou, no
   PowerShell, com `winget install Python.Python.3.12`.
2. Baixe este repositório: botão verde **Code > Download ZIP**, e extraia. Mantenha as pastas
   `OpenCore-Patcher-Windows` e `OpenCore-Legacy-Patcher-3.0.0-rc.5` juntas, uma ao lado da outra.
3. Abra a pasta `OpenCore-Patcher-Windows` e dê dois cliques em **`Abrir OpenCore-Patcher.cmd`**.
4. Escolha o modelo do Mac (no Mac: menu Apple > Sobre Este Mac > Relatório do Sistema >
   *Identificador do Modelo*, por exemplo `MacBookAir6,2`), a versão do macOS e o pendrive, e
   clique em **Criar pendrive**.

No Mac, ligue segurando **Option (Alt)** e escolha **EFI Boot**. O passo a passo completo (instalação,
pós-instalação, patches, linha de comando e solução de problemas) está no
**[LEIA-ME da ferramenta](OpenCore-Patcher-Windows/LEIA-ME.md)** e no `LEIA-ME.txt` que vai gravado
no próprio pendrive.

## Testado em

| Mac | macOS | Resultado |
| --- | --- | --- |
| MacBook Air 2013 (`MacBookAir6,2`) | Ventura 13.7.8 | Instalação pelo modo Terminal e patch de vídeo (HD 5000) com `aplicar-patches.sh`: funcionando |
| MacBook Air 2017 (`MacBookAir7,2`) | Sonoma 14.8.9 | Instalação pelo modo direto (*Pendrive inicia direto no instalador*) e patches de vídeo (HD 6000) e Wi-Fi (BCM4360) com `aplicar-patches.sh`: funcionando |

**Sonoma ou mais novo: modo direto.** A Recuperação do Sonoma não abre as partições FAT32 e
exFAT que o Windows grava, então o modo Terminal (`sh /Volumes/OPENCORE/instalar.sh`) não funciona
nessas versões. Para elas, a ferramenta grava sozinha o pendrive que inicia direto no instalador. Detalhes no [LEIA-ME da ferramenta](OpenCore-Patcher-Windows/LEIA-ME.md#dois-jeitos-de-levar-o-instalador-completo).

Os outros modelos usam o mesmo gerador de EFI do OCLP original, mas ainda não foram testados com
esta ferramenta. **Se você usar, conte como foi** abrindo uma
[issue](../../issues) com o modelo do Mac, a versão do macOS e o que aconteceu. Isso ajuda a
próxima pessoa.

## Estrutura do repositório

| Pasta | Conteúdo |
| --- | --- |
| [`OpenCore-Patcher-Windows/`](OpenCore-Patcher-Windows) | A ferramenta para Windows (interface, linha de comando, gravação do pendrive) |
| [`OpenCore-Legacy-Patcher-3.0.0-rc.5/`](OpenCore-Legacy-Patcher-3.0.0-rc.5) | Sources originais do OCLP 3.0.0-rc.5, sem modificações, usados para montar o EFI |

## Créditos e licenças

- **OpenCore Legacy Patcher**: Copyright (c) 2020-2025 Dhinak G, Mykola Grymalyuk e colaboradores.
  *This product includes software developed by Dortania and OpenCore Legacy Patcher contributors.*
  Licença em [`OpenCore-Legacy-Patcher-3.0.0-rc.5/LICENSE.txt`](OpenCore-Legacy-Patcher-3.0.0-rc.5/LICENSE.txt).
- **OpenCore** e o protocolo de download da Recuperação (`macrecovery.py`):
  [acidanthera](https://github.com/acidanthera/OpenCorePkg), BSD-3-Clause.
- **A ferramenta para Windows** (`OpenCore-Patcher-Windows/`): licença BSD-3-Clause, veja
  [`LICENSE`](LICENSE). Esse arquivo vale só para a ferramenta; a pasta dos sources do OCLP
  mantém a licença própria.

macOS é marca registrada da Apple Inc. Este projeto não tem relação com a Apple nem com a Dortania.
