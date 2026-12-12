# Third-party notices and source locations

DSC Processing Engine 0.5.1 · Windows x64

Il codice DSC è distribuito con GPL-3.0-or-later. Il repository contiene sorgenti, test sintetici, ricette di build e avvisi. Le wheel, i runtime e le DLL non sono nel repository. Le relative licenze restano in vigore. I termini Microsoft e Intel si applicano ai rispettivi componenti. Chi ridistribuisce un binario deve verificare anche questi termini e mettere a disposizione il sorgente corrispondente delle dipendenze interessate.

The [engine license](LICENSE) covers DSC code only. Neither the separate DSC+ client nor third-party executables are part of this source tree. No warranty. Keep applicable copyright, attribution, disclaimer, license and modification notices with redistributions. See [license texts and references](licenses/SOURCES.md). The build adds package notices from the exact installed wheels and tools to `licenses`. The installed `MANIFEST.csv` records collected files, SHA-256, origin and PE imports. `requirements-windows.lock` pins wheel hashes. Source downloads below are upstream references, not an assertion that all binary redistribution rights have been cleared.

## Components

| Component | Origin and terms |
| --- | --- |
| [CPython 3.14.2](https://www.python.org/downloads/release/python-3142/) | PSF and bundled terms, including Tcl/Tk, SQLite, compression, cryptographic and Windows runtime notices. See Python.txt and Tcl-Tk.txt in a build. |
| [NumPy 2.4.4](https://github.com/numpy/numpy/tree/v2.4.4) | BSD-3-Clause and bundled dependencies. The build copies the wheel license directory including BLAS and compiler runtime terms. |
| [Pillow 12.2.0](https://github.com/python-pillow/Pillow/tree/12.2.0) | HPND-style license and included codec terms. See Pillow.txt. |
| [OpenCV 4.13.0](https://github.com/opencv/opencv/tree/4.13.0) and [opencv-python-headless 4.13.0.92](https://pypi.org/project/opencv-python-headless/4.13.0.92/) | Apache-2.0, MIT wrapper, third-party notices including Intel IPP. No separate FFmpeg video plugin is packaged. See OpenCV-wrapper.txt and OpenCV-third-party.txt. |
| [PyCOLMAP / COLMAP 4.2.1](https://github.com/colmap/colmap/tree/4.2.1) | BSD-3-Clause, ETH Zurich and UNC Chapel Hill. Includes pybind11 and separately licensed native dependencies. |
| [Ceres Solver 2.2.0](https://github.com/ceres-solver/ceres-solver/tree/2.2.0) | Google Inc. Preserve the full BSD and Apache notices in Ceres.txt. Eigen source [5.0.1](https://gitlab.com/libeigen/eigen/-/tree/5.0.1), MPL-2.0. |
| [SuiteSparse 7.13.0](https://github.com/DrTimothyAldenDavis/SuiteSparse/archive/refs/tags/v7.13.0.tar.gz) | See individual notices for SPQR, CHOLMOD, AMD, CAMD, COLAMD, CCOLAMD and SuiteSparse_config. SPQR enables CHOLMOD Supernodal, which has its own GPL-2.0-or-later terms. Do not rely solely on the port summary. |
| [GCC 15.2.0](https://ftp.gnu.org/gnu/gcc/gcc-15.2.0/gcc-15.2.0.tar.xz) | libgcc and libgfortran under GPL with applicable GCC Runtime Library Exception, libquadmath under LGPL-2.1-or-later. See GCC-exception.txt, quadmath.txt and winpthreads.txt. |
| Other native libraries | Boost, bzip2, curl, Expat, gflags, glog, Imath, libdeflate, libjpeg-turbo, libpng, libtiff, liblzma (0BSD), OpenBLAS, LAPACK, OpenColorIO, OpenEXR, OpenImageIO, OpenJPH, OpenSSL, SQLite (public domain), yaml-cpp, zlib, zstd (BSD option). Retain the accompanying texts in licenses. |
| [PyInstaller 6.22.3](https://github.com/pyinstaller/pyinstaller/tree/v6.22.3) and [hooks 2026.10](https://github.com/pyinstaller/pyinstaller-hooks-contrib/tree/v2026.10) | GPL with packaging exceptions, see PyInstaller.txt and PyInstaller-hooks.txt. The Windows bootloader is bundled. |
| [Inno Setup 7](https://jrsoftware.org/isinfo.php) | Installer only. Copyright Jordan Russell and Martijn Laan. See Inno-Setup.txt. |

This software is based in part on the work of the Independent JPEG Group.

**SPQR, Copyright 2008-2016 by Timothy A. Davis. All Rights Reserved.** GNU GPL version 2 or later. Used by permission. Availability [http://www.suitesparse.com](http://www.suitesparse.com). [Full notice](licenses/SPQR.txt). CHOLMOD/Supernodal module, Copyright (C) 2005-2022, Timothy A. Davis. See [CHOLMOD](licenses/CHOLMOD.txt) and [SuiteSparse](licenses/SuiteSparse.txt).

## Source and build recipes

For the DSC sources use the same release tag or exact commit as the binary, including `windows/` and the lock file. Follow [Build](README.md#build). The onedir build keeps the native libraries as separate files. Preserve the ability to replace LGPL libraries with compatible builds and to debug those changes. The corresponding source for a binary must cover applicable upstream sources, patches, configuration and build scripts. Keep equivalent access available alongside downloads as required by [GPLv3 section 6](https://www.gnu.org/licenses/gpl-3.0.html#section6).

The upstream [wheel workflow](https://github.com/colmap/colmap/blob/4.2.1/.github/workflows/build-pycolmap.yml) uses the `x64-windows-release` triplet, CMake, vcpkg and delvewheel. See [dependency selection](https://github.com/colmap/colmap/blob/4.2.1/vcpkg.json), [overlays](https://github.com/colmap/colmap/tree/4.2.1/cmake/vcpkg/ports), [registry pin](https://github.com/colmap/colmap/blob/4.2.1/vcpkg-configuration.json) and [vcpkg recipes and patches](https://github.com/microsoft/vcpkg/archive/127402f1c75bb3d5ff6bce04b285faa4930a5aca.tar.gz). The [Fortran selection](https://github.com/microsoft/vcpkg/blob/127402f1c75bb3d5ff6bce04b285faa4930a5aca/scripts/cmake/vcpkg_find_fortran.cmake) and [MSYS2 package list](https://github.com/microsoft/vcpkg/blob/127402f1c75bb3d5ff6bce04b285faa4930a5aca/scripts/cmake/vcpkg_acquire_msys.cmake) reference mingw-w64-x86_64 GCC 15.2.0-8. [MSYS2 source packages](https://repo.msys2.org/mingw/sources/).

Registry versions below describe the pinned upstream recipes. They are not independent measurements of every compiled DLL. Follow each port link for source hashes, patches and options.

| Port | Version and port revision | Registry license summary |
| --- | --- | --- |
| [suitesparse-spqr](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/suitesparse-spqr) | 4.3.6#2 | GPL-2.0-or-later |
| [suitesparse-cholmod](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/suitesparse-cholmod) | 5.3.5#1 | LGPL-2.1-or-later AND Apache-2.0 |
| [suitesparse-config](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/suitesparse-config) | 7.13.0#0 | BSD-3-Clause |
| [suitesparse-amd](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/suitesparse-amd) | 3.3.4#2 | BSD-3-Clause |
| [suitesparse-camd](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/suitesparse-camd) | 3.3.5#2 | BSD-3-Clause |
| [suitesparse-ccolamd](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/suitesparse-ccolamd) | 3.3.5#2 | BSD-3-Clause |
| [suitesparse-colamd](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/suitesparse-colamd) | 3.3.5#2 | BSD-3-Clause |
| [ceres](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/ceres) | 2.2.0#6 | Apache-2.0 |
| [eigen3](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/eigen3) | 5.0.1#0 | MPL-2.0 |
| [openblas](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/openblas) | 0.3.33#0 | BSD-3-Clause |
| [lapack-reference](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/lapack-reference) | 3.12.1#3 | BSD-3-Clause-Open-MPI |
| [openimageio](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/openimageio) | 3.1.14.0#1 | Apache-2.0 |
| [libjpeg-turbo](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/libjpeg-turbo) | 3.2.0#0 | BSD-3-Clause |
| [openexr](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/openexr) | 3.4.14#0 | BSD-3-Clause |
| [yaml-cpp](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/yaml-cpp) | 0.9.0#1 | MIT |
| [tiff](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/tiff) | 4.7.2#0 | libtiff |
| [libdeflate](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/libdeflate) | 1.25#0 | MIT |
| [liblzma](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/liblzma) | 5.8.3#0 | 0BSD for liblzma |
| [libpng](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/libpng) | 1.6.58#0 | libpng-2.0 |
| [zstd](https://github.com/microsoft/vcpkg/tree/127402f1c75bb3d5ff6bce04b285faa4930a5aca/ports/zstd) | 1.5.7#0 | BSD-3-Clause OR GPL-2.0-only |

## Binary distribution

The Microsoft VC++ DLLs in third-party wheels require a [redistribution rights check](https://learn.microsoft.com/en-us/cpp/windows/redistributing-visual-cpp-files). The OpenCV wheel also includes Intel binary-only terms, including restrictions on modification and reverse engineering. Verify the applicable version and compatibility before offering a combined executable. The DSC source license grants no additional rights over those files.

## Windows candidate 2

The final VC++ files (including aliases required by the wheel import tables) come from Microsoft VC++ 14.52.37025.0 x64 without binary modifications. See the [Microsoft distributable list](https://learn.microsoft.com/en-us/visualstudio/releases/2026/redistribution), [Community terms](https://visualstudio.microsoft.com/license-terms/vs2026-ga-community/) and [runtime terms](https://visualstudio.microsoft.com/license-terms/vs2026-ga-visualcpp-v14-redist-runtime/). These components remain subject to Microsoft terms only.

The Intel IPPICV version actually reported by this OpenCV build is 2022.2.0. See licenses/Intel-IPP-2022.2.0-EULA.rtf and licenses/Intel-IPP-2022.2.0-third-party-programs.txt in the installer. These files supplement the original wheel documentation. Intel Simplified Software License, October 2022. No additional permission to combine Intel binary code with GPL code is implied.
