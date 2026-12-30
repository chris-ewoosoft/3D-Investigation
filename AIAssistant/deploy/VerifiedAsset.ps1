function Install-VerifiedAsset([string]$Url, [string]$Path, [string]$Sha256) {
    if (Test-Path -LiteralPath $Path) {
        if ((Get-FileHash -LiteralPath $Path).Hash -ne $Sha256) { throw "Existing artifact differs: $Path" }
        return
    }
    $tmp = "$Path.$([guid]::NewGuid().ToString('N')).part"
    try {
        Invoke-WebRequest -Uri $Url -OutFile $tmp -MaximumRetryCount 2 -TimeoutSec 1800
        if ((Get-FileHash -LiteralPath $tmp).Hash -ne $Sha256) { throw "Integrity check failed: $Path" }
        Move-Item -LiteralPath $tmp -Destination $Path
    } finally {
        if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp }
    }
}
