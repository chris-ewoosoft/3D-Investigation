#Requires -Version 7.2
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
. "$PSScriptRoot\VerifiedAsset.ps1"
$model = Join-Path $root 'Models\gpu\qwen35-08b\model'
New-Item -ItemType Directory -Path $model -Force | Out-Null
$base = 'https://huggingface.co/Qwen/Qwen3.5-0.8B/resolve/2fc06364715b967f1860aea9cf38778875588b17'
foreach ($line in Get-Content -LiteralPath "$PSScriptRoot\qwen35-08b.sha256") {
    if ($line -notmatch '^([a-f0-9]{64})  ([a-z0-9_.-]+)$') { throw 'Invalid model pin' }
    Install-VerifiedAsset "$base/$($Matches[2])" (Join-Path $model $Matches[2]) $Matches[1]
}
$runtime = Join-Path $root 'Models\.local-runtime\vllm-0.36.0'
$lock = Join-Path $PSScriptRoot 'vllm-linux.lock'
$digest = (Get-FileHash -LiteralPath $lock).Hash.ToLowerInvariant()
$tag = "qt-ai-vllm:0.36.0-$($digest.Substring(0,12))"
New-Item -ItemType Directory -Path $runtime -Force | Out-Null
docker build --file "$PSScriptRoot\Gpu.Dockerfile" --tag $tag $PSScriptRoot
if ($LASTEXITCODE) { throw 'GPU base image build failed' }
$mount = "type=bind,src=$runtime,dst=/runtime"
docker run --rm --mount $mount --env PYTHONPATH= --env UV_CONCURRENT_DOWNLOADS=3 --env UV_CONCURRENT_INSTALLS=2 --env UV_HTTP_TIMEOUT=180 --entrypoint uv $tag pip install --target /runtime/site --cache-dir /runtime/wheels --link-mode copy --require-hashes --only-binary :all: --no-deps -r /opt/vllm-linux.lock
if ($LASTEXITCODE) { throw 'CUDA dependencies failed validation or installation' }
docker run --rm --mount "$mount,readonly" --network none --gpus all --entrypoint python $tag -c "import torch,vllm; print(vllm.__version__, torch.cuda.get_device_name()); assert vllm.__version__=='0.36.0' and torch.cuda.is_available()"
if ($LASTEXITCODE) { throw 'CUDA device or vLLM unavailable' }
Set-Content -LiteralPath (Join-Path $runtime 'installed.sha256') -Value $digest -Encoding ascii
python "$PSScriptRoot\stage_gpu.py"
if ($LASTEXITCODE) { throw 'Linux package staging failed' }
foreach ($type in 'kernels','triton') {
    docker volume create "qt-ai-$type-$($digest.Substring(0,12))"
    if ($LASTEXITCODE) { throw 'GPU kernel cache unavailable' }
}
