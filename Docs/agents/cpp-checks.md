# C++ checks

## Build and test

Use Qt Creator or an MSVC developer shell. Locally match qmake and runtime
PATH to the same kit. Plain CMake may select vcpkg Qt and fail at load with
`0xc0000139` or 127. CI uses vcpkg Qt throughout.

For offline configuration in PowerShell set VCPKG_ROOT, VCPKG_INSTALLED_DIR
and ONNXRUNTIME_DIR to provisioned paths. The last must directly contain
`include/` and `lib/` for the version in CMakeLists.txt. Set PATH for the
same kit and vcpkg triplet in this shell before running tests.

```powershell
$qt = 'C:/Qt/6.9.3/msvc2022_64/bin'
cmake -S . -B build -G "Visual Studio 17 2022" `
  "-DCMAKE_TOOLCHAIN_FILE=$env:VCPKG_ROOT/scripts/buildsystems/vcpkg.cmake" `
  "-DVCPKG_INSTALLED_DIR=$env:VCPKG_INSTALLED_DIR" -DVCPKG_MANIFEST_INSTALL=OFF `
  "-DQT_QMAKE_EXECUTABLE=$qt/qmake.exe" -DBUILD_TESTING=ON `
  "-DFETCHCONTENT_SOURCE_DIR_ONNXRUNTIME=$env:ONNXRUNTIME_DIR"
```

Configure and build affected targets and their tests. Set `$targets` to
their names and `$pattern` to a CTest regex from `tests/CMakeLists.txt`.
Check each exit code. Use a fresh build directory if switching Qt versions.

```powershell
cmake --build build --config Release --target $targets
ctest --test-dir build -C Release -R $pattern --no-tests=error --output-on-failure
```

Preserve /W4 /WX, SDK warning isolation, /utf-8 for Vietnamese literals and
QT_ASSUME_STDERR_HAS_CONSOLE=1 for Windows test failure output.

## Coverage and mutations

For guards in core, shell, plugins, settings, chat, services and workers,
build the full Release suite with PDBs, run CTest, then run both gates.

```powershell
cmake --build build --config Release
ctest --test-dir build -C Release --no-tests=error --output-on-failure
python tests/coverage_gate.py
python tests/mutation_check.py
```

- Mutation edits sources temporarily. Avoid concurrent edits or builds.
  Verify restoration against the starting diff. Investigate stale locks
  before retrying. A filtered run only diagnoses failures.
- Add a mutant and a test that kills it in the same change for new guards,
  inference entry points and changes to ReconstructionService, AIModelLoadService
  or AIServerProcessController (nonblocking stop, deferred start, kill fallback).
  Cover sibling decisions. Register header-only guards in PINNED_HEADERS.
- All src translation units need coverage or an explicit justified exemption.
  Keep unity builds off for app and source-under-test targets. Preserve
  `--cover_children` for TestPluginSmoke's isolated plugin processes.
  Never lower floors. Raise measured floors with their baseline via
  `python tests/coverage_gate.py --update-baseline` only when intended.
- Sync measured snapshots in `Docs/ARCHITECTURE_SRC.md` and `tests/README.md`
  with the gate. CTest changes require the section 6.1 N/N row. Run TestDocs
  for ABI surface, test counts, coverage, MIN_MUTANTS or PINNED_HEADERS changes.
