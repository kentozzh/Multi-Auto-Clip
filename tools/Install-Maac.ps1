# Add only the project command directory to the current user's PATH.
$ErrorActionPreference = 'Stop'
$bin = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\bin')).Path
$command = Join-Path $bin 'maac.cmd'
if (-not (Test-Path -LiteralPath $command -PathType Leaf)) { throw "Missing $command" }
$existing = Get-Command maac -ErrorAction SilentlyContinue
if ($existing -and $existing.Source -ne $command) {
    throw "maac is already defined by $($existing.Source). PATH unchanged."
}

$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if (($userPath -split ';') -notcontains $bin) {
    $updated = if ($userPath) { $userPath.TrimEnd(';') + ';' + $bin } else { $bin }
    [Environment]::SetEnvironmentVariable('Path', $updated, 'User')
}
if (($env:Path -split ';') -notcontains $bin) {
    $env:Path += ";$bin"
}
if ((Get-Command maac).Source -ne $command) { throw 'Unexpected maac command.' }
Write-Output "Installed $command"
