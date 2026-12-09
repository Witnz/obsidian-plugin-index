# Show what gitleaks flagged in the files intended for publishing, WITHOUT printing it to the console or shell history.
# Default: copies the findings to the clipboard (paste them into a scratch note). -Console prints them instead.
# -NoClipboard only reports counts (used for testing).   Usage:  & .\.tools\eval\gitleaks_show.ps1
param([switch]$Console, [switch]$NoClipboard)
$root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$stage = Join-Path $env:TEMP ("gl-stage-" + [guid]::NewGuid().ToString("N"))
$rep = Join-Path $env:TEMP ("gl-rep-" + [guid]::NewGuid().ToString("N") + ".json")
try {
    New-Item -ItemType Directory $stage | Out-Null
    Copy-Item "$root\.tools", "$root\System" $stage -Recurse -Force
    New-Item -ItemType Directory "$stage\data" | Out-Null
    Get-ChildItem "$root\data" -File | Copy-Item -Destination "$stage\data"
    Copy-Item "$root\data\profiles" "$stage\data\profiles" -Recurse -Force
    gitleaks dir $stage --no-banner --redact=0 -f json -r $rep 2>&1 | Out-Null     # unredacted report goes to a temp file only
    $f = @(Get-Content $rep -Raw | ConvertFrom-Json)
    $lines = foreach ($x in $f) {
        $rel = $x.File -replace '.*gl-stage-[0-9a-f]+[\\/]', ''
        "[{0}] {1}:{2}`n  secret : {3}`n  context: {4}" -f $x.RuleID, $rel, $x.StartLine, $x.Secret, ($x.Match -replace '\s+', ' ')
    }
    $text = ($lines -join "`n`n")
    if ($Console) { $text }
    elseif (-not $NoClipboard) { Set-Clipboard -Value $text }
    "{0} findings{1}" -f $f.Count, $(if ($Console) { "" } elseif ($NoClipboard) { " (not copied)" } else { " copied to clipboard" })
} finally {
    Remove-Item $stage, $rep -Recurse -Force -ErrorAction SilentlyContinue
}
