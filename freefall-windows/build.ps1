# Build freefall-windows into a self-contained Windows distribution.
#
#   powershell -ExecutionPolicy Bypass -File build.ps1
#
# Produces (next to this script):
#   dist\FreefallWindow\FreefallWindow.exe   windowed app (GUI + brain host)
#   dist\FreefallWindow\FreefallMcp.exe      console MCP companion (stdio)
#
# Requires: Windows, Python 3.11+ on PATH. No cargo/pwsh extras needed.

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

Write-Host "== freefall-windows build =="

# 1. Environment + package (editable deps: freefall, PySide6-Essentials, websockets)
$py = "python"
& $py -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw "pip upgrade failed" }
& $py -m pip install -e ".[dev]"
if ($LASTEXITCODE -ne 0) {
    # No [dev] extra: install the runtime deps directly.
    & $py -m pip install -e .
    if ($LASTEXITCODE -ne 0) { throw "pip install -e . failed" }
}
& $py -m pip install pyinstaller pillow pytest jsonschema
if ($LASTEXITCODE -ne 0) { throw "pyinstaller install failed" }

# 2. Sanity: the test suite (skips GUI tests only if Qt cannot load at all)
& $py -m pytest -q
if ($LASTEXITCODE -ne 0) { throw "tests failed; refusing to build" }

# 3. Entry shim: PyInstaller needs a top-level script; relative imports in
#    __main__.py only work through the package.
$shim = Join-Path $root "build_entry.py"
@'
from freefall_windows.__main__ import main
import sys
sys.exit(main())
'@ | Set-Content -Path $shim -Encoding ASCII

# 4. Windowed app.
& $py -m PyInstaller --noconfirm --clean --windowed `
    --name FreefallWindow `
    --paths (Join-Path $root "src") `
    --collect-all freefall `
    --collect-all sounddevice `
    --collect-submodules mcp `
    --collect-submodules PySide6 `
    --hidden-import freefall_windows `
    $shim
if ($LASTEXITCODE -ne 0) { throw "PyInstaller (windowed) failed" }

# 5. Console MCP companion: stdio needs a console; the GUI exe is windowed.
$mcpShim = Join-Path $root "build_entry_mcp.py"
@'
from freefall_windows.__main__ import main
import sys
sys.exit(main(["--mcp", *sys.argv[1:]]))
'@ | Set-Content -Path $mcpShim -Encoding ASCII

& $py -m PyInstaller --noconfirm --clean --console `
    --name FreefallMcp `
    --paths (Join-Path $root "src") `
    --collect-all freefall `
    --collect-submodules mcp `
    --hidden-import freefall_windows `
    $mcpShim
if ($LASTEXITCODE -ne 0) { throw "PyInstaller (mcp companion) failed" }

# 6. Ship both exes in one folder: mcp_command() looks for FreefallMcp.exe
#    next to the GUI exe.
$mcpExe = Join-Path $root "dist\FreefallMcp\FreefallMcp.exe"
$guiDir = Join-Path $root "dist\FreefallWindow"
if (-not (Test-Path $mcpExe)) { throw "missing $mcpExe" }
Copy-Item -Force $mcpExe $guiDir

Remove-Item -Force $shim, $mcpShim -ErrorAction SilentlyContinue
Write-Host "== done: $guiDir\FreefallWindow.exe (+ FreefallMcp.exe) =="
