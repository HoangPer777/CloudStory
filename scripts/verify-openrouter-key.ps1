$ErrorActionPreference = 'Stop'

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$envPath = Join-Path $projectRoot '.env'
if (-not (Test-Path -LiteralPath $envPath -PathType Leaf)) {
    throw 'Project .env file is missing.'
}

$envText = Get-Content -LiteralPath $envPath -Raw -Encoding UTF8
$entries = [regex]::Matches($envText, '(?m)^\s*(?:export\s+)?OPENROUTER_API_KEY\s*=\s*(.*?)\s*$')
if ($entries.Count -ne 1) {
    throw 'Project .env must contain exactly one OPENROUTER_API_KEY entry.'
}

$key = $entries[0].Groups[1].Value.Trim()
if (($key.StartsWith('"') -and $key.EndsWith('"')) -or ($key.StartsWith("'") -and $key.EndsWith("'"))) {
    $key = $key.Substring(1, $key.Length - 2)
} else {
    $key = [regex]::Replace($key, '\s+#.*$', '').Trim()
}
if (-not $key -or $key -match '\s|["''`$]') {
    throw 'Project .env OPENROUTER_API_KEY is blank or malformed.'
}

$sha = [System.Security.Cryptography.SHA256]::Create()
try {
    $expected = ([BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($key)))).Replace('-', '').ToLowerInvariant()
} finally {
    $sha.Dispose()
}

$python = @'
import hashlib, json, os, urllib.error, urllib.request

key = os.environ.get("OPENROUTER_API_KEY", "")
expected = "__EXPECTED_FINGERPRINT__"
actual = hashlib.sha256(key.encode("utf-8")).hexdigest() if key else ""
if not key or actual != expected:
    print("KEY_FINGERPRINT=MISMATCH")
    raise SystemExit(10)
if os.environ.get("CLOUDSTORY_REQUIRE_OPENROUTER_KEY_FINGERPRINT") != "1" or os.environ.get("CLOUDSTORY_OPENROUTER_API_KEY_SHA256", "").lower() != expected:
    print("WORKER_GUARD=MISSING_OR_MISMATCHED")
    raise SystemExit(11)

request = urllib.request.Request(
    "https://openrouter.ai/api/v1/key",
    headers={"Authorization": "Bearer " + key},
    method="GET",
)
try:
    with urllib.request.urlopen(request, timeout=20) as response:
        data = json.loads(response.read().decode("utf-8")).get("data", {})
except urllib.error.HTTPError as error:
    print("KEY_METADATA_HTTP_STATUS=" + str(error.code))
    raise SystemExit(12)
except Exception:
    print("KEY_METADATA=UNAVAILABLE")
    raise SystemExit(13)

remaining = data.get("limit_remaining")
safe = {
    "key_fingerprint": "MATCH",
    "paid_tier": not bool(data.get("is_free_tier")),
    "limit_remaining_usd": remaining,
    "usage_usd": data.get("usage"),
}
print(json.dumps(safe, ensure_ascii=True))
if data.get("is_free_tier") or not isinstance(remaining, (int, float)) or remaining <= 0:
    print("PAID_IMAGE_PREFLIGHT=BLOCKED")
    raise SystemExit(14)
print("PAID_IMAGE_PREFLIGHT=READY")
'@
$python = $python.Replace('__EXPECTED_FINGERPRINT__', $expected)

$output = $python | & docker compose --project-directory $projectRoot --env-file $envPath exec -T foundation-worker python -
if ($LASTEXITCODE -ne 0) {
    $output | ForEach-Object { Write-Output $_ }
    throw 'OpenRouter key preflight failed; no image request was sent.'
}
$output | ForEach-Object { Write-Output $_ }
