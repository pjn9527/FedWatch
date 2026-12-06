[CmdletBinding()]
param(
    [ValidateSet('all', 'current', 'conditional', 'aggregated', 'sofr_watch',
                 'cvol', 'dot_plot', 'estr_watch', 'sofr_daily')]
    [string]$Dataset = 'all',
    [switch]$UpdateCredential,
    [switch]$Headless
)

$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$entry = Join-Path $PSScriptRoot 'fedwatch_open.py'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'FedWatch Python was not found in .venv\Scripts.'
}
if ($Dataset -eq 'sofr_daily') {
    & $python $entry --dataset $Dataset
    exit $LASTEXITCODE
}

$authDir = $env:FEDWATCH_AUTH_DIR
if (-not $authDir) {
    $authDir = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'FedWatch\auth'
}
$null = [IO.Directory]::CreateDirectory($authDir)
$credentialFile = Join-Path $authDir 'credential.xml'
if ($UpdateCredential -or -not (Test-Path -LiteralPath $credentialFile -PathType Leaf)) {
    $credential = Get-Credential -Message 'CME Group email / user ID and password (saved encrypted for this Windows user)'
    if (-not $credential -or -not $credential.UserName -or $credential.Password.Length -eq 0) {
        throw 'CME credentials were not supplied.'
    }
    $tempFile = Join-Path $authDir ([IO.Path]::GetRandomFileName())
    try {
        $credential | Export-Clixml -LiteralPath $tempFile
        Move-Item -LiteralPath $tempFile -Destination $credentialFile -Force
    } finally {
        [IO.File]::Delete($tempFile)
    }
} else {
    $credential = Import-Clixml -LiteralPath $credentialFile
}

$priorUser = $env:FEDWATCH_CME_USERNAME
$priorPassword = $env:FEDWATCH_CME_PASSWORD
try {
    $env:FEDWATCH_CME_USERNAME = $credential.UserName
    $env:FEDWATCH_CME_PASSWORD = $credential.GetNetworkCredential().Password
    $arguments = @('--login', '--dataset', $Dataset)
    if ($Headless) { $arguments += '--headless' }
    & $python $entry @arguments
    $result = $LASTEXITCODE
} finally {
    $env:FEDWATCH_CME_USERNAME = $priorUser
    $env:FEDWATCH_CME_PASSWORD = $priorPassword
}
exit $result
