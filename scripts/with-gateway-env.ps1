<#
.SYNOPSIS
  Run a command with the model-gateway credentials in its environment, read from the password manager (rbw).

.DESCRIPTION
  Values go from rbw straight into this process's environment variables and are inherited by the child command.
  Nothing is printed, written to disk or put on a command line, so they stay out of shell history.
  Set two environment variables once on your machine (this repository is public, so nothing personal is hard-coded):
    GATEWAY_RBW_ENTRY   name of the rbw entry that has the fields client-id, client-secret and model-gateway
    GATEWAY_URL         full endpoint URL of the gateway
  CI uses repository secrets with the same variable names instead.

.EXAMPLE
  .\scripts\with-gateway-env.ps1 python .tools\gateway_client.py "Reply with OK"
#>
param([Parameter(Mandatory, ValueFromRemainingArguments)][string[]]$Command)
$ErrorActionPreference = "Stop"

foreach ($n in "GATEWAY_RBW_ENTRY", "GATEWAY_URL") {
    if (-not [Environment]::GetEnvironmentVariable($n)) { throw "set the environment variable $n first (see the script header)" }
}
$entry = $env:GATEWAY_RBW_ENTRY

function Get-Secret($field) {
    $v = (& rbw get $entry --field $field | Out-String).Trim()
    if (-not $v) { throw "rbw returned nothing for field '$field'" }
    $v
}

$env:CF_ACCESS_CLIENT_ID     = Get-Secret "client-id"
$env:CF_ACCESS_CLIENT_SECRET = Get-Secret "client-secret"
$env:GATEWAY_TOKEN           = Get-Secret "model-gateway"

& $Command[0] @($Command | Select-Object -Skip 1)
exit $LASTEXITCODE
