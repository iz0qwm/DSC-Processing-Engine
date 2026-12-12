from PyInstaller.utils.hooks import collect_all, collect_delvewheel_libs_directory


datas, binaries, hiddenimports = collect_all("pycolmap")
datas, binaries = collect_delvewheel_libs_directory("pycolmap", datas=datas, binaries=binaries)
