param(
    [string]$CertPath = ".\runtime\certs\dr2server-cert.pem"
)

$ErrorActionPreference = "Stop"
$candidate = $CertPath
if (-not [System.IO.Path]::IsPathRooted($candidate)) {
    $candidate = Join-Path (Get-Location) $candidate
}
$resolved = Resolve-Path -LiteralPath $candidate

# generate_dev_cert.py used to make a 10-year CA. Never trust one of those again.
$cert = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2 $resolved.Path
$constraints = $cert.Extensions | Where-Object { $_.Oid.Value -eq "2.5.29.19" }
if (-not $constraints -or $constraints.CertificateAuthority) {
    throw "$($resolved.Path) is the old type that can vouch for any website. Run scripts\generate_dev_cert.py to replace it, then try again."
}

Import-Certificate -FilePath $resolved.Path -CertStoreLocation "Cert:\CurrentUser\Root" | Out-Null
Write-Host "Installed certificate into CurrentUser\Root: $($resolved.Path)"

# Drop earlier dev certs. Windows asks to confirm each one.
$stale = @(Get-ChildItem "Cert:\CurrentUser\Root" | Where-Object {
    $_.Subject -eq $_.Issuer -and
    $_.Subject -match "(^|, )O=DR2 Community Server(,|$)" -and
    $_.Thumbprint -ne $cert.Thumbprint
})
foreach ($old in $stale) {
    Remove-Item -LiteralPath "Cert:\CurrentUser\Root\$($old.Thumbprint)"
    Write-Host "Removed old dev certificate: $($old.Thumbprint)"
}
