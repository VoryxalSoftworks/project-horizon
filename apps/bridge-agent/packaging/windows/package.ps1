# The MSI, from the binary that packaging/build.sh made in <Folder>. Needs WiX Toolset 5.0.2 (`wix`).
#   packaging/windows/package.ps1 -Version 1.2.3 -Folder dist
# -Certificate is the thumbprint of a code-signing certificate in the Windows certificate store: it signs the binary and the
# MSI. Without it they have no Windows signature. -TimestampUrl keeps the signature valid after the certificate ends.
param(
    [Parameter(Mandatory)][string]$Version,
    [Parameter(Mandatory)][string]$Folder,
    [string]$Certificate,
    [string]$TimestampUrl
)
$ErrorActionPreference = 'Stop'

function Add-Signature([string]$Path) {
    if (-not $Certificate) { return }
    $kits = Join-Path ${env:ProgramFiles(x86)} 'Windows Kits\10\bin\*\x64\signtool.exe'
    $signtool = Get-Item $kits | Sort-Object { [version]$_.Directory.Parent.Name } | Select-Object -Last 1
    $options = @('sign', '/sha1', $Certificate, '/fd', 'SHA256')
    if ($TimestampUrl) { $options += @('/tr', $TimestampUrl, '/td', 'SHA256') }
    & $signtool.FullName @options $Path
    if ($LASTEXITCODE) { throw "signtool could not sign $Path" }
}

$binary = Join-Path $Folder 'horizon-agent-windows-amd64.exe'
$msi = Join-Path $Folder "horizon-agent-$Version-x64.msi"
Add-Signature $binary # before the manifest takes its SHA-256
& wix build (Join-Path $PSScriptRoot 'horizon-agent.wxs') -arch x64 -pdbtype none -o $msi `
    -d "Version=$Version" -d "Binary=$binary" -d "Notices=$(Join-Path $Folder 'THIRD_PARTY_NOTICES.txt')"
if ($LASTEXITCODE) { throw 'wix could not build the MSI' }
Add-Signature $msi
