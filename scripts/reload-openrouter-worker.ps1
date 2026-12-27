$ErrorActionPreference = 'Stop'

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$envPath = Join-Path $projectRoot '.env'
if (-not (Test-Path -LiteralPath $envPath -PathType Leaf)) {
    throw 'Project .env file is missing; worker was not changed.'
}

$envText = Get-Content -LiteralPath $envPath -Raw -Encoding UTF8
$entries = [regex]::Matches($envText, '(?m)^\s*(?:export\s+)?OPENROUTER_API_KEY\s*=\s*(.*?)\s*$')
if ($entries.Count -ne 1) {
    throw 'Project .env must contain exactly one OPENROUTER_API_KEY entry; worker was not changed.'
}

$key = $entries[0].Groups[1].Value.Trim()
if (($key.StartsWith('"') -and $key.EndsWith('"')) -or ($key.StartsWith("'") -and $key.EndsWith("'"))) {
    $key = $key.Substring(1, $key.Length - 2)
} else {
    $key = [regex]::Replace($key, '\s+#.*$', '').Trim()
}
if (-not $key -or $key -match '\s|["''`$]') {
    throw 'Project .env OPENROUTER_API_KEY is blank or malformed; worker was not changed.'
}

$sha = [System.Security.Cryptography.SHA256]::Create()
try {
    $fingerprint = ([BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($key)))).Replace('-', '').ToLowerInvariant()
} finally {
    $sha.Dispose()
}

$oldKey = $env:OPENROUTER_API_KEY
$oldFingerprint = $env:CLOUDSTORY_OPENROUTER_API_KEY_SHA256
$oldRequired = $env:CLOUDSTORY_REQUIRE_OPENROUTER_KEY_FINGERPRINT
try {
    # Override any inherited Windows process value with the exact project .env value.
    $env:OPENROUTER_API_KEY = $key
    $env:CLOUDSTORY_OPENROUTER_API_KEY_SHA256 = $fingerprint
    $env:CLOUDSTORY_REQUIRE_OPENROUTER_KEY_FINGERPRINT = '1'

    & docker compose --project-directory $projectRoot --env-file $envPath config -q
    if ($LASTEXITCODE -ne 0) { throw 'Compose configuration validation failed; worker was not recreated.' }

    & docker compose --project-directory $projectRoot --env-file $envPath up -d --no-deps --force-recreate foundation-worker
    if ($LASTEXITCODE -ne 0) { throw 'Worker recreation failed.' }

    & (Join-Path $PSScriptRoot 'verify-openrouter-key.ps1')
    if ($LASTEXITCODE -ne 0) { throw 'Worker key verification failed.' }
} finally {
    if ($null -eq $oldKey) { Remove-Item Env:OPENROUTER_API_KEY -ErrorAction SilentlyContinue } else { $env:OPENROUTER_API_KEY = $oldKey }
    if ($null -eq $oldFingerprint) { Remove-Item Env:CLOUDSTORY_OPENROUTER_API_KEY_SHA256 -ErrorAction SilentlyContinue } else { $env:CLOUDSTORY_OPENROUTER_API_KEY_SHA256 = $oldFingerprint }
    if ($null -eq $oldRequired) { Remove-Item Env:CLOUDSTORY_REQUIRE_OPENROUTER_KEY_FINGERPRINT -ErrorAction SilentlyContinue } else { $env:CLOUDSTORY_REQUIRE_OPENROUTER_KEY_FINGERPRINT = $oldRequired }
}
