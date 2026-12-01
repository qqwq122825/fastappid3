[CmdletBinding()]
param(
    [ValidateSet('CurrentUser', 'LocalMachine')]
    [string]$Scope = 'CurrentUser',
    [string]$CertificatePath = ''
)

$ErrorActionPreference = 'Stop'
$ExpectedSha256 = 'B0B1730ECBC7FF4505142C49F1295E6EDA6BCAED7E2C68C5BE91B5A11001F024'

if ([string]::IsNullOrWhiteSpace($CertificatePath)) {
    $CertificatePath = Join-Path $PSScriptRoot '..\fastcheck\assets\certificates\apple-root-ca.pem'
}

$resolved = (Resolve-Path -LiteralPath $CertificatePath).Path
$raw = [System.IO.File]::ReadAllBytes($resolved)
$text = [System.Text.Encoding]::ASCII.GetString($raw)
if ($text -match '-----BEGIN CERTIFICATE-----') {
    $base64 = (($text -split "`r?`n") | Where-Object {
        $_ -and $_ -notmatch '^-----'
    }) -join ''
    $raw = [System.Convert]::FromBase64String($base64)
}

$certificate = [System.Security.Cryptography.X509Certificates.X509Certificate2]::new($raw)
$sha256 = [System.Security.Cryptography.SHA256]::Create()
try {
    $actual = -join ($sha256.ComputeHash($certificate.RawData) | ForEach-Object {
        $_.ToString('X2')
    })
} finally {
    $sha256.Dispose()
}
if ($actual -ne $ExpectedSha256) {
    throw "Apple Root CA SHA-256 mismatch. Expected $ExpectedSha256, got $actual"
}
if ($certificate.Subject -notmatch 'CN=Apple Root CA(?:,|$)') {
    throw "Unexpected certificate subject: $($certificate.Subject)"
}
if ($certificate.Thumbprint.ToUpperInvariant() -eq '') {
    throw 'Certificate thumbprint is empty'
}

$storeLocation = if ($Scope -eq 'LocalMachine') {
    [System.Security.Cryptography.X509Certificates.StoreLocation]::LocalMachine
} else {
    [System.Security.Cryptography.X509Certificates.StoreLocation]::CurrentUser
}
$store = [System.Security.Cryptography.X509Certificates.X509Store]::new(
    [System.Security.Cryptography.X509Certificates.StoreName]::Root,
    $storeLocation
)
try {
    $store.Open([System.Security.Cryptography.X509Certificates.OpenFlags]::ReadWrite)
    $existing = $store.Certificates | Where-Object Thumbprint -eq $certificate.Thumbprint
    if (-not $existing) {
        $store.Add($certificate)
    }
} finally {
    $store.Close()
}

$check = [System.Security.Cryptography.X509Certificates.X509Store]::new(
    [System.Security.Cryptography.X509Certificates.StoreName]::Root,
    $storeLocation
)
try {
    $check.Open([System.Security.Cryptography.X509Certificates.OpenFlags]::ReadOnly)
    $installed = $check.Certificates | Where-Object Thumbprint -eq $certificate.Thumbprint
    if (-not $installed) {
        throw 'Certificate was not found after import'
    }
} finally {
    $check.Close()
}

Write-Host "Apple Root CA trusted in $Scope Root store."
Write-Host "SHA256: $actual"
Write-Host "Subject: $($certificate.Subject)"
