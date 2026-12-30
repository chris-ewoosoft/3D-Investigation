#Requires -Version 7.2
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$runtime = Join-Path $root 'Models\.local-runtime'
$vision = Join-Path $runtime 'vision'
$venv = Join-Path $runtime 'gateway'
$python = Join-Path $venv 'Scripts\python.exe'
New-Item -ItemType Directory -Path $vision -Force | Out-Null

. "$PSScriptRoot\VerifiedAsset.ps1"

$revision = '614241f622f53c4eeff9890bdc4f31cfecc418b3'
$encoder = 'models--intfloat--multilingual-e5-small'
$encoderRoot = Join-Path $runtime "hf\hub\$encoder"
$snapshot = Join-Path $encoderRoot "snapshots\$revision"
New-Item -ItemType Directory -Force -Path "$snapshot\1_Pooling","$encoderRoot\refs" | Out-Null
foreach ($line in Get-Content -LiteralPath "$PSScriptRoot\e5-small.sha256") {
    if ($line -notmatch '^([a-f0-9]{64})  ((?:1_Pooling/)?[a-z0-9_.-]+)$') { throw 'Invalid encoder pin' }
    $sha, $relative = $Matches[1], $Matches[2]
    $source = Join-Path $HOME ".cache\huggingface\hub\$encoder\snapshots\$revision\$relative"
    $target = Join-Path $snapshot $relative
    if (-not (Test-Path -LiteralPath $target) -and (Test-Path -LiteralPath $source) -and (Get-FileHash -LiteralPath $source).Hash -eq $sha) {
        Copy-Item -LiteralPath $source -Destination $target
    }
    Install-VerifiedAsset "https://huggingface.co/intfloat/multilingual-e5-small/resolve/$revision/$relative" $target $sha
}
Set-Content -LiteralPath "$encoderRoot\refs\main" -Value $revision -NoNewline -Encoding ascii

$zip = Join-Path $runtime 'b13802.zip'
Install-VerifiedAsset 'https://github.com/ggml-org/llama.cpp/releases/download/b13802/llama-b13802-bin-win-cpu-x64.zip' $zip '55e3a2d2c357e6b5d44a55c1490e60f8792fc4b31145e370f10ee487d3410a41'
$binaryDir = Join-Path $runtime 'b13802'
if (-not (Test-Path -LiteralPath $binaryDir)) {
    Expand-Archive -LiteralPath $zip -DestinationPath $binaryDir
}
$base = 'https://huggingface.co/ggml-org/SmolVLM-500M-Instruct-GGUF/resolve/72e986006ef53e37cdd3f6d4241c90b0f01df376'
Install-VerifiedAsset "$base/SmolVLM-500M-Instruct-Q8_0.gguf" "$vision\SmolVLM-500M-Instruct-Q8_0.gguf" '9d4612de6a42214499e301494a3ecc2be0abdd9de44e663bda63f1152fad1bf4'
Install-VerifiedAsset "$base/mmproj-SmolVLM-500M-Instruct-Q8_0.gguf" "$vision\mmproj-SmolVLM-500M-Instruct-Q8_0.gguf" 'd1eb8b6b23979205fdf63703ed10f788131a3f812c7b1f72e0119d5d81295150'
$registry = Get-Content -LiteralPath "$root\config\models.toml" -Raw
$entry = ($registry -split '\[\[models\]\]')[1]
function Get-PinnedField([string]$Name) {
    if ($entry -notmatch "(?m)^$Name\s*=\s*\x22([^\x22]+)\x22") { throw "Missing $Name" }
    return $Matches[1]
}
$file = Get-PinnedField 'filename'
if ($file -ne 'Qwen3-8B-Q4_K_M.gguf') { throw 'The default desktop model changed. Requalify the profile.' }
Install-VerifiedAsset "https://huggingface.co/$(Get-PinnedField 'repo_id')/resolve/$(Get-PinnedField 'revision')/$file" "$root\Models\$file" (Get-PinnedField 'sha256')
$entry = ($registry -split '\[fallback\]')[1]
$file = Get-PinnedField 'filename'
if ($file -ne 'Qwen2.5-3B-Instruct-Q4_K_M.gguf') { throw 'Unexpected fallback model' }
Install-VerifiedAsset "https://huggingface.co/$(Get-PinnedField 'repo_id')/resolve/$(Get-PinnedField 'revision')/$file" "$root\Models\$file" (Get-PinnedField 'sha256')
if (-not (Test-Path -LiteralPath $python)) {
    uv venv --python 3.11 $venv
    if ($LASTEXITCODE) { throw 'Could not create isolated LiteLLM environment.' }
}
uv pip sync --python $python --require-hashes --only-binary :all: "$PSScriptRoot\gateway-win.lock"
if ($LASTEXITCODE) { throw 'Gateway dependency installation failed.' }
uv pip check --python $python
if ($LASTEXITCODE) { throw 'Gateway dependency conflict.' }
$app = Join-Path $runtime 'app'
$appPython = Join-Path $app 'Scripts\python.exe'
if (-not (Test-Path -LiteralPath $appPython)) {
    uv venv --python 3.11 $app
    if ($LASTEXITCODE) { throw 'Could not create application environment.' }
}
uv pip sync --python $appPython --require-hashes --only-binary :all: "$root\requirements.lock"
if ($LASTEXITCODE) { throw 'Application dependency installation failed.' }
uv pip check --python $appPython
if ($LASTEXITCODE) { throw 'Application dependency conflict.' }
