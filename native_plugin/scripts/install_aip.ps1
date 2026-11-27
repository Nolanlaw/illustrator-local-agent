[CmdletBinding(SupportsShouldProcess, DefaultParameterSetName = 'Install')]
param(
    [Parameter(Mandatory, ParameterSetName = 'Install')]
    [string] $AipPath,

    [Parameter(Mandatory, ParameterSetName = 'Rollback')]
    [string] $RollbackFile,

    [Parameter(Mandatory)]
    [ValidatePattern('^[a-fA-F0-9]{64}$')]
    [string] $ExpectedSha256,

    [Parameter(Mandatory)]
    [string] $PluginDirectory
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-PlainItem([string] $LiteralPath, [bool] $Directory) {
    $item = Get-Item -LiteralPath $LiteralPath
    if ($item.PSProvider.Name -ne 'FileSystem' -or $item.PSIsContainer -ne $Directory -or
        ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Expected a regular filesystem item at $LiteralPath"
    }
    return $item
}

function Get-Digest([string] $LiteralPath) {
    return (Get-FileHash -LiteralPath $LiteralPath -Algorithm SHA256).Hash.ToLowerInvariant()
}

$destinationDirectory = Get-PlainItem $PluginDirectory $true
$destination = Join-Path $destinationDirectory.FullName 'IllustratorLocalAgent.aip'
$approvedHash = $ExpectedSha256.ToLowerInvariant()
$rollback = $PSCmdlet.ParameterSetName -eq 'Rollback'
$incoming = Get-PlainItem $(if ($rollback) { $RollbackFile } else { $AipPath }) $false
if ($rollback) {
    if ($incoming.Directory.FullName -ne $destinationDirectory.FullName -or
        $incoming.Name -notmatch '^IllustratorLocalAgent\.aip\.rollback-[a-f0-9]{64}-[a-f0-9]{32}$') {
        throw 'Select a rollback file written by this installer in the destination directory.'
    }
} elseif ($incoming.Extension -ne '.aip') {
    throw 'Supply your locally built .aip.'
}
if ($incoming.FullName -eq $destination -or (Get-Digest $incoming.FullName) -ne $approvedHash) {
    throw 'The source is the active destination or its SHA-256 does not match.'
}
if (!$PSCmdlet.ShouldProcess($destination, $(if ($rollback) { 'Restore verified AIP' } else { 'Install verified AIP' }))) {
    return
}
if (Get-Process -Name Illustrator -ErrorAction SilentlyContinue) {
    throw 'Close Illustrator before installing or rolling back the plugin.'
}

$nonce = [Guid]::NewGuid().ToString('N')
$staged = Join-Path $destinationDirectory.FullName ".illustrator-aip-$nonce.tmp"
$backup = $null
$previousHash = $null
$changed = $false
try {
    [IO.File]::Copy($incoming.FullName, $staged, $false)
    if ((Get-Digest $staged) -ne $approvedHash) { throw 'The staged AIP differs from its approved hash.' }
    if (Test-Path -LiteralPath $destination) {
        $previous = Get-PlainItem $destination $false
        $previousHash = Get-Digest $previous.FullName
        $backup = "$destination.rollback-$previousHash-$nonce"
        [IO.File]::Replace($staged, $destination, $backup, $false)
    } else {
        [IO.File]::Move($staged, $destination)
    }
    $changed = $true
    if ((Get-Digest $destination) -ne $approvedHash) { throw 'Installed AIP did not match the approved hash.' }
    if ($backup -and (Get-Digest $backup) -ne $previousHash) { throw 'Backup AIP did not match the original hash.' }
    [pscustomobject]@{
        Installed = $destination
        Sha256 = $approvedHash
        RollbackFile = $backup
        RollbackSha256 = $previousHash
    }
} catch {
    if ($changed -and $backup -and (Test-Path -LiteralPath $backup) -and (Get-Digest $backup) -eq $previousHash) {
        $quarantine = "$destination.failed-$nonce"
        if (Test-Path -LiteralPath $destination) {
            [IO.File]::Replace($backup, $destination, $quarantine, $false)
        } else {
            [IO.File]::Move($backup, $destination)
        }
        if ((Get-Digest $destination) -ne $previousHash) { throw 'Restored AIP differs from its original hash.' }
    } elseif ($changed -and !$backup -and (Test-Path -LiteralPath $destination)) {
        [IO.File]::Move($destination, "$destination.failed-$nonce")
    }
    throw
} finally {
    if (Test-Path -LiteralPath $staged) { Remove-Item -LiteralPath $staged }
}
