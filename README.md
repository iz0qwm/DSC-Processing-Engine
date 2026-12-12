# DSC Processing Engine

[Italiano](#italiano) · [English](#english) · [Build](#build) · [Notices](THIRD-PARTY-NOTICES.md)

## Italiano

DSC Processing Engine 0.5.1 è il motore Windows per controllare un rilievo fotografico sul campo. Legge le immagini nella cartella scelta dall'operatore e conserva il catalogo sul PC. Il programma desktop offre Quick Check ed esportazione JSON e CSV. Le altre elaborazioni sono disponibili tramite l'interfaccia locale usata da Field Check.

| Elaborazione | Risultato |
| --- | --- |
| Quick Check | Integrità dei JPEG, metadati, duplicati e indicatori di qualità |
| Advanced Check | Corrispondenze tra immagini e verifica geometrica con ORB o SIFT |
| Reconstruction Check | Pose delle camere e nuvola sparsa con PyCOLMAP |
| Dense Reconstruction | Mappe di profondità e punti densi con DSC Plane Sweep CPU v1 |

### Avvio

Su Windows 11 x64, se disponibile in [Releases](https://github.com/iz0qwm/DSC-Processing-Engine/releases), verifica il file SHA-256 e avvia l'installer. Include il runtime Python. In alternativa usa le istruzioni di compilazione qui sotto. Chiudi altre istanze prima di aprire il programma. Scegli **Seleziona cartella** per iniziare. Per collegare la piattaforma apri **Collega DSC+** e inserisci in Field Check il codice temporaneo. Per terminare la sessione seleziona **Scollega tutte le schede** e chiudi la finestra.

Il servizio accetta il client Web da `https://mappa.droneskycheck.it` su `127.0.0.1:43847`, protocollo HTTP JSON v1. Non aprire la porta sulla rete. L'elaborazione avviene sul PC. Il client associato può leggere risultati, anteprime e dati della sessione. Conserva una copia del catalogo `%LOCALAPPDATA%\DroneSkyCheck\ProcessingEngine` prima di un aggiornamento. La disinstallazione non elimina il catalogo né le foto originali. DSC+ è un'applicazione separata e proprietaria. Questo repository non contiene il client Web.

## English

DSC Processing Engine checks drone surveys locally on Windows. The desktop app provides Quick Check for JPEG integrity, metadata, duplicates and image quality, with CSV and JSON export. Through the local API, Field Check can also run Advanced Check (ORB/SIFT matching and geometric verification), Reconstruction Check (sparse cameras and points via PyCOLMAP) and Dense Reconstruction (depth maps and dense points via DSC Plane Sweep CPU v1).

On Windows 11 x64, verify the SHA-256 checksum of the installer when available in [Releases](https://github.com/iz0qwm/DSC-Processing-Engine/releases) and run it. Python is bundled. Alternatively, build from source below. Close other instances first. Select **Seleziona cartella** to start a local check. Use **Collega DSC+** and enter the temporary code in Field Check to pair. **Scollega tutte le schede** disconnects clients. Close the window to stop the service.

Processing stays on your computer. The paired client can read results, previews and session data through the loopback JSON API v1 at `127.0.0.1:43847`. The allowed web origin is `https://mappa.droneskycheck.it`. Do not expose the port to the network. Back up `%LOCALAPPDATA%\DroneSkyCheck\ProcessingEngine` before updating. Uninstalling preserves the catalog and original images. The proprietary DSC+ web application runs separately and is outside this repository.

## Build

**Italiano** · Da PowerShell nella radice del progetto usa CPython 3.14.2 x64 con Tcl/Tk. Per l'installer usa Inno Setup 7 con la lingua italiana. Queste versioni riproducono il candidato Windows. Il lock include le wheel per Windows x64 e gli strumenti di build. Il primo blocco prepara l'ambiente ed esegue i test. Il secondo avvia il programma da sorgente. Chiudilo prima di compilare.

**English** · Run PowerShell from the project root using CPython 3.14.2 x64 with Tcl/Tk. To make the installer, use Inno Setup 7 with Italian language support. These are the Windows candidate build versions. The lock includes Windows x64 wheels and build tools. Set up and test first, then optionally start from source. Close the desktop app before packaging.

```powershell
py -3.14 -m venv .venv-build
.\.venv-build\Scripts\python.exe -m pip install --only-binary=:all: --require-hashes -r requirements-windows.lock
.\.venv-build\Scripts\python.exe -B -m unittest discover -s tests -v
```

```powershell
.\.venv-build\Scripts\python.exe -B -m dsc_engine
```

**Installer** · PyInstaller onedir + Inno Setup. Output in `build\full-*\installer`. Per specificare ISCC usa il parametro `-InnoSetup`. To override the ISCC location use `-InnoSetup`.

```powershell
.\windows\Build.ps1
```

La build controlla le origini dei binari, crea `MANIFEST.csv` e avvia `DSCProcessingEngine.exe --self-test` con un catalogo temporaneo. Il test non certifica una nuova installazione Windows. Prima di redistribuire il pacchetto verifica le condizioni e i sorgenti di terze parti.

The build checks binary origins, writes `MANIFEST.csv` and runs `DSCProcessingEngine.exe --self-test` in a temporary catalog. This does not certify a clean Windows installation. Review third-party terms and corresponding source before redistributing binaries.

## License

Copyright © 2026 Drone Sky Check. The engine sources, including DSC Plane Sweep CPU v1 and the packaging scripts, are free software under [GNU GPL version 3 or later](LICENSE) (SPDX `GPL-3.0-or-later`), without warranty. Le dipendenze conservano le proprie licenze. See [Third-party notices](THIRD-PARTY-NOTICES.md) and [upstream references](licenses/SOURCES.md).

SPQR, Copyright 2008-2016 by Timothy A. Davis. All Rights Reserved. GNU GPL version 2 or later. Used by permission. Availability [SuiteSparse](http://www.suitesparse.com). [Full notice](licenses/SPQR.txt).

### Windows 0.5.1 RC2

Prima della build su Windows occorrono 7-Zip x64 in Program Files e i due archivi originali in `build/upstream/`. Verificare che gli hash corrispondano a `windows/package.py`. I pacchetti non vanno eseguiti. Servono per estrarre le DLL Microsoft firmate e le condizioni Intel della versione effettiva.

Before building, install 7-Zip x64 under Program Files and place these two original archives in `build/upstream/`. Exact SHA-256 values are pinned in `windows/package.py`. Do not run these packages. The build extracts the signed, unmodified Microsoft DLLs and Intel license files.

- [VC_redist.x64.exe](https://aka.ms/vc14/vc_redist.x64.exe) 14.52.37025.0. The official download link tracks the latest version and may change.
- [ippicv_2022.2.0_win_intel64_20250730_general.zip](https://raw.githubusercontent.com/opencv/opencv_3rdparty/c934a2a15a6df020446ac3dfa07e3acf72b63a8f/ippicv/ippicv_2022.2.0_win_intel64_20250730_general.zip)
