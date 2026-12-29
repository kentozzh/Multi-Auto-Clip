param([ValidateRange(1024,65533)][int]$Port = 8100)

# Keep the previous entry point and use the same checks as the maac command.
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot '..\bin\maac.cmd') web --port $Port
if ($LASTEXITCODE -ne 0) { throw "Workbench startup failed (exit $LASTEXITCODE)." }
