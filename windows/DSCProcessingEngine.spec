from pathlib import Path
from PyInstaller.utils.win32.versioninfo import (
    VSVersionInfo, FixedFileInfo, StringFileInfo, StringTable, StringStruct, VarFileInfo, VarStruct
)

here = Path(SPECPATH)
root = here.parent
a = Analysis([str(here / 'run_engine.py')], pathex=[str(root)],
             hookspath=[str(here / 'hooks')], excludes=['PIL._avif', 'PIL._webp', 'PIL._imagingcms', 'PIL._imagingtk',
                       'PIL.AvifImagePlugin', 'PIL.WebPImagePlugin', 'PIL.ImageCms',
                       'pytest', 'pip', 'setuptools'])
# Only the separately loaded video plugin is omitted. Do not edit the OpenCV binary.
a.binaries = [entry for entry in a.binaries
              if not Path(entry[0]).name.lower().startswith('opencv_videoio_ffmpeg')]
version = VSVersionInfo(
    ffi=FixedFileInfo(filevers=(0,5,1,0), prodvers=(0,5,1,0), OS=0x40004, fileType=1),
    kids=[StringFileInfo([StringTable('041004B0', [StringStruct(k,v) for k,v in [
        ('CompanyName','Drone Sky Check'), ('FileDescription','DSC Processing Engine - Early Access'),
        ('FileVersion','0.5.1'), ('ProductName','DSC Processing Engine'), ('ProductVersion','0.5.1'),
        ('OriginalFilename','DSCProcessingEngine.exe')]])]),
        VarFileInfo([VarStruct('Translation', [1040,1200])])])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='DSCProcessingEngine',
          icon='NONE', console=False, upx=False,
          version=version)
coll = COLLECT(exe, a.binaries, a.datas, name='DSCProcessingEngine', upx=False)
