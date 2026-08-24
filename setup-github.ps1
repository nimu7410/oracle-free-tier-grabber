# One-time setup: create the repo and push the six secrets.
# Run from this directory after `gh auth login`.
#
# Reads your OCIDs from "Config file.txt" and the keys from the .pem/.pub -
# all three are gitignored, so nothing sensitive is committed.
param([string]$Repo = "oracle-free-tier-grabber")

$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$env:PATH += ";$env:LOCALAPPDATA\gh\bin"
$gh = "$env:LOCALAPPDATA\gh\bin\gh.exe"

$conf    = "Config file.txt"
$apiKey  = "nimumeghwal7410@gmail.com-2026-08-24T03_44_18.834Z.pem"
$sshPub  = "ssh-key-2026-08-24.key.pub"

foreach ($f in @($conf, $apiKey, $sshPub)) {
    if (-not (Test-Path $f)) { throw "missing: $f" }
}

# pull key=value out of the OCI config snippet
function Get-Conf($key) {
    $line = Select-String -Path $conf -Pattern "^$key=" | Select-Object -First 1
    if (-not $line) { throw "no '$key' in $conf" }
    ($line.Line -split '=', 2)[1].Trim()
}

# public repo => unlimited Actions minutes (private is capped at 2000/month,
# which this schedule would exhaust in about two days)
& $gh repo create $Repo --public --source=. --remote=origin --push
if ($LASTEXITCODE -ne 0) { throw "repo create failed" }

& $gh secret set OCI_USER        --body (Get-Conf user)
& $gh secret set OCI_FINGERPRINT --body (Get-Conf fingerprint)
& $gh secret set OCI_TENANCY     --body (Get-Conf tenancy)
& $gh secret set OCI_REGION      --body (Get-Conf region)

# file contents - never printed to the terminal
Get-Content $apiKey -Raw | & $gh secret set OCI_KEY
Get-Content $sshPub -Raw | & $gh secret set SSH_PUB_KEY

Write-Host ""
Write-Host "Done. Watch it with:  gh run list --workflow=grab-free-instance"
