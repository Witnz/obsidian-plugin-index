# Pre-publish gate: personal strings/paths + gitleaks over exactly the files that would be committed.
# Usage (from the repo root):  & .\.tools\eval\publish_check.ps1     Exit code 0 = clean.
$root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $root
$stage = Join-Path $env:TEMP ("pub-stage-" + [guid]::NewGuid().ToString("N"))
try {
    New-Item -ItemType Directory $stage | Out-Null
    # stage = every file not excluded by .gitignore (git needs the folder to be a repo; otherwise fall back to a simple copy)
    if (Test-Path .git) { $files = git ls-files --cached --others --exclude-standard } else { $files = $null }
    if ($files) { foreach ($f in $files) { $d = Join-Path $stage $f; New-Item -ItemType Directory (Split-Path $d) -Force | Out-Null; Copy-Item $f $d } }
    else { Write-Warning "not a git repo yet: scanning .tools, System, data (minus ignored dirs)"
        Copy-Item .tools, System, .gitleaks.toml, .gitignore $stage -Recurse -Force
        New-Item -ItemType Directory "$stage\data" | Out-Null
        Get-ChildItem data -File | Where-Object { $_.Name -notin 'logs-full-run.txt', 'state.json' } | Copy-Item -Destination "$stage\data"
        New-Item -ItemType Directory "$stage\data\profiles" | Out-Null
        Get-ChildItem data\profiles -File | Where-Object { $_.Name -notmatch '\.bak$|^usage|^keycheck|^spotcheck|(20|50)\.jsonl$|^dsflash|^glmflash' } | Copy-Item -Destination "$stage\data\profiles"
        Get-ChildItem $stage -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force }
    # identity/infrastructure strings: checked in every file. The regex itself is personal, so it is NOT stored in this
    # (public) repository: it comes from $env:PERSONAL_PATTERN or the untracked file .tools\eval\personal-patterns.local
    $patFile = Join-Path $PSScriptRoot "personal-patterns.local"
    $pat = if ($env:PERSONAL_PATTERN) { $env:PERSONAL_PATTERN } elseif (Test-Path $patFile) { (Get-Content $patFile -Raw).Trim() } else { $null }
    if (-not $pat) { "NOT CLEAN: no personal-string pattern (set PERSONAL_PATTERN or create $patFile); a check without a pattern proves nothing"; exit 1 }
    $all = Get-ChildItem $stage -Recurse -File | Where-Object { $_.Length -lt 20MB }
    $hits = @($all | Select-String -Pattern $pat)
    # local drive paths: only in our own scripts and docs (plugin descriptions legitimately mention drive-letter examples)
    $own = $all | Where-Object { $_.FullName -match '[\\/](\.tools|System)[\\/]' -and $_.Extension -in '.py', '.ps1', '.md', '.json', '.toml', '.yml' }
    $hits += @($own | Select-String -Pattern '(?<![A-Za-z])[A-Za-z]:(\\|/(?!/))')
    "personal-string hits: $(@($hits).Count)"
    $hits | Select-Object -First 15 | ForEach-Object { "  {0}:{1}  {2}" -f ($_.Path -replace '.*pub-stage-[0-9a-f]+[\\/]', ''), $_.LineNumber, $_.Line.Trim().Substring(0, [Math]::Min(80, $_.Line.Trim().Length)) }
    gitleaks dir $stage --no-banner --config "$root\.gitleaks.toml" --redact 2>&1 | Select-Object -Last 4
    $gl = $LASTEXITCODE
    "gitleaks exit: $gl"
    if (@($hits).Count -eq 0 -and $gl -eq 0) { "CLEAN"; exit 0 } else { "NOT CLEAN"; exit 1 }
} finally { Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue }
