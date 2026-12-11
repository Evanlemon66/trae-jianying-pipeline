param(
    [switch]$Quiet
)

# Normalize duplicated UTF-8 BOM / U+FEFF at file head.
# Rules: .ps1/.psm1 -> exactly one BOM; .bat/.cmd -> no BOM; other text -> no BOM.

$Root = Split-Path -Parent $PSScriptRoot
$SkipPattern = '\\.git\\|\\_deprecated|\\node_modules\\|\\venv\\|\\.venv\\|\\__pycache__\\|\\_console\\logs\\'
$PsExt = @('.ps1', '.psm1')
$BatExt = @('.bat', '.cmd')
$TextExt = @('.py', '.js', '.css', '.html', '.json', '.md', '.txt', '.ini', '.cfg',
            '.yaml', '.yml', '.toml', '.xml', '.csv', '.ts', '.vue')

$changed = New-Object System.Collections.Generic.List[string]
$scanned = 0

Get-ChildItem $Root -Recurse -File -ErrorAction SilentlyContinue | Where-Object {
    $ext = $_.Extension.ToLower()
    ($_.FullName -notmatch $SkipPattern) -and
    (($PsExt + $BatExt + $TextExt) -contains $ext)
} | ForEach-Object {
    $path = $_.FullName
    $scanned++
    $bytes = [System.IO.File]::ReadAllBytes($path)
    if ($bytes.Length -eq 0) { return }

    $bomCount = 0
    while (($bomCount * 3 + 2) -lt $bytes.Length -and
           $bytes[$bomCount * 3] -eq 0xEF -and
           $bytes[$bomCount * 3 + 1] -eq 0xBB -and
           $bytes[$bomCount * 3 + 2] -eq 0xBF) {
        $bomCount++
    }

    # ReadAllText removes one BOM; remaining U+FEFF chars are duplicated BOMs.
    $text = [System.IO.File]::ReadAllText($path)
    $stripped = $text.TrimStart([char]0xFEFF)
    $extraFeff = $text.Length - $stripped.Length

    if ($bomCount -le 1 -and $extraFeff -eq 0) { return }

    $ext = $_.Extension.ToLower()
    if ($PsExt -contains $ext) {
        $enc = New-Object System.Text.UTF8Encoding($true)
    } else {
        $enc = New-Object System.Text.UTF8Encoding($false)
    }
    [System.IO.File]::WriteAllText($path, $stripped, $enc)
    $rel = $path.Replace($Root + '\', '')
    $changed.Add($rel)
}

if (-not $Quiet) {
    Write-Host ("Scanned text files: " + $scanned)
    if ($changed.Count -eq 0) {
        Write-Host "No duplicated BOM found."
    } else {
        Write-Host ("Fixed " + $changed.Count + " file(s):")
        $changed | ForEach-Object { Write-Host ("  " + $_) }
    }
}
