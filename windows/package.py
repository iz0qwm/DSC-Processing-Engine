"""Audit and document the complete bundle before passing it to ISCC."""
import ast
import base64
import csv
import hashlib
from importlib import metadata
from pathlib import Path
import shutil
import sys
import subprocess

from PyInstaller.archive.readers import CArchiveReader
import pefile

HERE = Path(__file__).resolve().parent
VERSION = "0.5.1"
PINS = {
    "PyInstaller": "6.22.3", "pyinstaller-hooks-contrib": "2026.10",
    "numpy": "2.4.4", "opencv-python-headless": "4.13.0.92", "Pillow": "12.2.0",
    "pycolmap": "4.2.1", "pefile": "2024.8.26",
}
PY = Path(sys.base_prefix).resolve()
SITE = (Path(sys.prefix) / "Lib/site-packages").resolve()


def check(valid, comment):
    if not valid:
        raise RuntimeError(comment)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256")


def write(path, content):
    path.write_text(content, encoding="utf-8-sig", newline="\r\n")


def check_tools():
    check(sys.version_info[:3] == (3, 14, 2) and sys.maxsize > 2**32 and sys.platform == "win32",
          "Richiesto CPython Windows x64 3.14.2")
    for package, version in PINS.items():
        check(metadata.version(package) == version, f"Verificare la versione di {package}")


def audit(work, bundle):
    # Include metadata only for the distributions the application actually uses.
    records = {}
    for package in ["numpy", "opencv-python-headless", "Pillow", "pycolmap"]:
        for item in metadata.files(package):
            if item.hash and item.hash.mode == "sha256":
                records[Path(item.locate()).resolve()] = item.hash.value
    toc = ast.literal_eval((work / "pyi/DSCProcessingEngine/COLLECT-00.toc").read_text(encoding="utf-8"))[0]
    origins = {}
    for name, src, kind in toc:
        p = Path(src).resolve()
        target = bundle / ("" if kind == "EXECUTABLE" else "_internal") / name
        lower = name.lower()
        check(not any(marker in lower for marker in (
            "ffmpeg", "windowsapps", "api-ms-win-",
            "ucrtbase", "service-account", "credential", "firebase", ".env", ".pem", ".pfx", ".sqlite", ".jpg",
        )), f"File estraneo: {name}")
        if p.is_relative_to(SITE):
            # A wheel's RECORD cannot contain its own digest.
            if p not in (SITE / "numpy-2.4.4.dist-info/RECORD", SITE / "pycolmap-4.2.1.dist-info/RECORD"):
                check(p in records, f"File non riconosciuto nella wheel: {name}")
                check(base64.urlsafe_b64encode(digest(p).digest()).decode().rstrip("=") == records[p],
                      f"RECORD non corrispondente: {name}")
            origin = "wheel/" + p.relative_to(SITE).parts[0]
        elif p.is_relative_to(PY) and not p.is_relative_to(PY / "Lib/site-packages"):
            origin = "CPython"
        elif p.is_relative_to(work / "pyi/DSCProcessingEngine") and name in ("DSCProcessingEngine.exe", "base_library.zip"):
            origin = "PyInstaller"
        else:
            raise RuntimeError(f"Provenienza non autorizzata: {name}")
        check(target.is_file() and digest(target).digest() == digest(p).digest(),
              f"File mancante o modificato: {name}")
        origins[target] = origin
    check(set(origins) == {p for p in bundle.rglob("*") if p.is_file()}, "Distinta COLLECT diversa dal bundle")
    archive = CArchiveReader(str(bundle / "DSCProcessingEngine.exe"))
    modules = archive.open_embedded_archive("PYZ.pyz").toc
    check(not any(k.startswith(("pip.", "firebase_admin")) for k in modules),
          "Modulo Python estraneo")
    for mod in ("pycolmap", "dsc_engine.reconstruction_worker", "dsc_engine.dense"):
        check(mod in modules, f"Missing module {mod}")
    for dll in ("spqr", "ceres", "cholmod"):
        check(any(p.stem.lower().split("-")[0] == dll for p in origins), f"Missing library {dll}")
    return origins


def notices(bundle, inno):
    dest = bundle / "licenses"
    shutil.copytree(HERE.parent / "licenses", dest)
    files = {
        "Python.txt": PY / "LICENSE.txt",
        "Tcl-Tk.txt": PY / "tcl/tk8.6/license.terms",
        "Pillow.txt": SITE / "pillow-12.2.0.dist-info/licenses/LICENSE",
        "OpenCV-wrapper.txt": SITE / "opencv_python_headless-4.13.0.92.dist-info/LICENSE.txt",
        "OpenCV-third-party.txt": SITE / "opencv_python_headless-4.13.0.92.dist-info/LICENSE-3RD-PARTY.txt",
        "PyInstaller.txt": SITE / "pyinstaller-6.22.3.dist-info/licenses/COPYING.txt",
        "PyInstaller-hooks.txt": SITE / "pyinstaller_hooks_contrib-2026.10.dist-info/licenses/LICENSE",
        "Inno-Setup.txt": inno.parent / "license.txt",
    }
    for name, source in files.items():
        check(source.stat().st_size > 500, f"Testo mancante: {name}")
        shutil.copyfile(source, dest / name)
    shutil.copytree(SITE / "numpy-2.4.4.dist-info/licenses", dest / "numpy")
    terms = files["Python.txt"].read_text(encoding="utf-8")
    start = terms.index("Additional Conditions for this Windows binary build")
    end = terms.index("\n----------------------", start + 75)
    check("unlawful programs" in terms[start:end], "Termini Microsoft incompleti")
    write(dest / "Microsoft.txt",
          "DSC Processing Engine - Early Access gratuito\n\n"
          "Condizioni per il codice Microsoft incluso in Python e nelle librerie Visual C++ redistribuite.\n"
          "Le licenze degli altri componenti sono disponibili nella cartella licenses.\n\n"
          "Solo per i componenti Microsoft distribuiti con il programma valgono anche le condizioni "
          "Microsoft Visual C++ v14. Non modificare i file Microsoft o i relativi avvisi. "
          "La licenza GPL del motore non concede diritti sul codice Microsoft.\n"
          "https://visualstudio.microsoft.com/license-terms/vs2026-ga-visualcpp-v14-redist-runtime/\n\n"
          + terms[start:end].strip() + "\n")
    for name in ("README.md", "LICENSE", "THIRD-PARTY-NOTICES.md"):
        shutil.copyfile(HERE.parent / name, bundle / name)



def runtime(bundle, origins, work):
    """Use only the original signed Microsoft files, including under wheel aliases."""
    import os
    import struct
    import zipfile
    vendor = HERE.parent / "build" / "upstream"
    vc = vendor / "VC_redist.x64.exe"
    ipp = vendor / "ippicv_2022.2.0_win_intel64_20250730_general.zip"
    check(digest(vc).hexdigest() == "7aca0477c32519e54d888102ecf02495c8c05f83d61858a73bf75958ddc29835",
          "Expected Microsoft VC++ x64 14.52.37025.0")
    check(digest(ipp).hexdigest() == "56c7bada1067982afd5dd43636f8a9b5a5b80447ec452b754252168cde9d8be8",
          "Expected IPPICV 2022.2.0 archive")
    with zipfile.ZipFile(ipp) as archive:
        for name in ['EULA.rtf', 'third-party-programs.txt']:
            (bundle / 'licenses' / ('Intel-IPP-2022.2.0-'+name)).write_bytes(
                archive.read('ippicv_win/'+name))
    # Specific to the SHA-256 pinned Burn installer. Never run it on the build PC.
    folder = work / "redist"
    folder.mkdir()
    raw = vc.read_bytes()
    offset = 629944
    check(raw[offset:offset+4] == b"MSCF", "Expected signed distribution cabinet")
    size = struct.unpack_from("<I", raw, offset+8)[0]
    cab = folder / "runtime.cab"
    cab.write_bytes(raw[offset:offset+size])
    seven = Path(os.environ["ProgramFiles"]) / "7-Zip" / "7z.exe"
    for package, pattern in [(cab, "a4"), (folder / "a4", "*dll_amd64")]:
        subprocess.run([seven, "x", package, "-o"+str(folder), pattern, "-y"], check=True,
                       stdout=subprocess.DEVNULL)
    trusted = {
        'msvcp140_2.dll': '04F59EF26E5B13B0CACF3EB23B4CB31BB6EB6F82D488BB9621787F9FD291A95E',
        'msvcp140.dll': 'DC1A23807996FA7876A73DF67568E1D447E11C100BDCD55BD93C16102B342264',
        'vcomp140.dll': 'D5EF4BE381928612D118ADA9AA8700BD2E23D46ABE1124D7EC716897CF1B2012',
        'vcruntime140_1.dll': '6355AE86DA8AA1AE02ABD22DEC90EF1CF84157EB208312380674DFE056912A47',
        'vcruntime140.dll': '79FFF492268D30DD8A9B0D36AD40F9FB1128FE9C94F3B1FB5059F31A38584055',
    }
    # The unmodified Microsoft msvcp140_2 also needs msvcp140 under its original name.
    targets = {bundle / '_internal/msvcp140.dll':'msvcp140.dll'}
    for dest in origins:
        if dest.suffix.lower() == ".dll":
            name = dest.stem.lower().split("-")[0]+".dll"
            if name in trusted:
                targets[dest] = name
    check(len(targets) == 7 and set(targets.values()) == set(trusted), "Unexpected VC++ dependencies")
    for dest, key in targets.items():
        dll = folder / (key+'_amd64')
        check(digest(dll).hexdigest().upper() == trusted[key], "Bad upstream DLL "+key)
        shutil.copyfile(dll, dest)
        check(digest(dest).digest() == digest(dll).digest(), "Copy mismatch "+key)
        origins[dest] = 'Microsoft VC++ 14.52.37025.0/'+key


def manifest(bundle, origins):
    all_files = sorted(p for p in bundle.rglob("*") if p.is_file())
    names = {p.name.lower() for p in all_files}
    with (bundle / "MANIFEST.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream, delimiter=";")
        writer.writerow(["File", "Byte", "SHA256", "Origine", "Import inclusi", "Import Windows da verificare"])
        for p in all_files:
            deps = set()
            if p.suffix.lower() in (".dll", ".pyd", ".exe"):
                with pefile.PE(str(p), fast_load=True) as pe:
                    check(pe.FILE_HEADER.Machine == 0x8664, f"Binario non AMD64: {p.name}")
                    pe.parse_data_directories(directories=[1, 13])
                    deps = {d.dll.decode().lower() for table in ("DIRECTORY_ENTRY_IMPORT",
                            "DIRECTORY_ENTRY_DELAY_IMPORT") for d in getattr(pe, table, [])}
                check(not any(n.startswith(("msvcp", "vcruntime", "vcomp", "python3"))
                              for n in deps - names), f"Dipendenza runtime assente per {p.name}")
            writer.writerow([p.relative_to(bundle).as_posix(), p.stat().st_size, digest(p).hexdigest(),
                             origins.get(p, "Documentazione"), " | ".join(sorted(deps & names)),
                             " | ".join(sorted(deps - names))])


def package(work, inno):
    check_tools()
    bundle = work / "bundle/DSCProcessingEngine"
    origins = audit(work, bundle)
    notices(bundle, inno)
    runtime(bundle, origins, work)
    manifest(bundle, origins)
    subprocess.run([bundle / "DSCProcessingEngine.exe", "--self-test"], check=True, timeout=100, cwd=work)
    print("Verifica EXE superata, inclusi Quick, ORB, SIFT, PyCOLMAP e bridge HTTP.")
    output = work / "installer"
    output.mkdir()
    subprocess.run([inno, "/Q", f"/DBundle={bundle}", f"/DOutput={output}", HERE / "DSCProcessingEngine.iss"], check=True)
    setup = output / f"DSC-Processing-Engine-{VERSION}-Early-Access-x64.exe"
    checksum = digest(setup).hexdigest()
    setup.with_suffix(".exe.sha256").write_text(f"{checksum}  {setup.name}\n", encoding="ascii")
    print(setup, setup.stat().st_size, checksum)


if __name__ == "__main__":
    package(*(Path(param).resolve() for param in sys.argv[1:]))
