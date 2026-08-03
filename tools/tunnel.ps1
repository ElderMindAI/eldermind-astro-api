# Wystawia lokalny serwis pod publicznym HTTPS i przestawia na niego konfiguracje,
# zeby dalo sie przetestowac serwer MCP jako prawdziwy konektor Claude.ai —
# bez wdrazania czegokolwiek na VPS.
#
# Dlaczego to nie jest jedna komenda: adres tunelu jest losowy i znany dopiero po
# jego uruchomieniu, a ELDERMIND_BASE_URL musi go zawierac, bo z niego wyprowadzaja
# sie WSZYSTKIE adresy w metadanych OAuth. Zla wartosc = konektor odkryje endpointy
# pod adresem, ktorego nie ma. Do tego ELDERMIND_MCP_ALLOWED_HOSTS musi zawierac
# host tunelu, inaczej SDK odrzuca zadania kodem 421 (ochrona przed DNS rebinding),
# a 421 bardzo latwo wziac za problem z tunelem.
#
#   .\tools\tunnel.ps1
#
# Po zakonczeniu testu: zamknij okno tunelu i przywroc ELDERMIND_BASE_URL.

$ErrorActionPreference = "Stop"

$repo   = Split-Path -Parent $PSScriptRoot
$envPath = Join-Path $repo ".env.local"
$py      = "$env:USERPROFILE\venvs\eldermind-api\Scripts\python.exe"
$cf      = "C:\Program Files (x86)\cloudflared\cloudflared.exe"
$log     = Join-Path $env:TEMP "eldermind-tunnel.log"

if (-not (Test-Path $cf)) {
  Write-Output "Brak cloudflared. Zainstaluj: winget install --id Cloudflare.cloudflared"
  exit 1
}
if (-not (Test-Path $envPath)) {
  Write-Output "Brak $envPath - skopiuj z .env.local.example i uzupelnij."
  exit 1
}

# --- 1. Tunel --------------------------------------------------------------
if (Test-Path $log) { Remove-Item $log -Force }
Write-Output "1. Stawiam tunel do http://127.0.0.1:8010"
Start-Process -FilePath "powershell.exe" -ArgumentList `
  "-NoExit","-Command","& '$cf' tunnel --url http://127.0.0.1:8010 --logfile '$log' --loglevel info"

$url = $null
for ($i = 0; $i -lt 30; $i++) {
  Start-Sleep -Seconds 2
  if (Test-Path $log) {
    $match = (Get-Content $log -Raw -ErrorAction SilentlyContinue |
      Select-String -Pattern "https://[a-z0-9-]+\.trycloudflare\.com" -AllMatches).Matches
    if ($match) { $url = $match[0].Value; break }
  }
}
if (-not $url) { Write-Output "   nie zlapalem adresu tunelu (log: $log)"; exit 1 }
$tunnelHost = ([Uri]$url).Host
Write-Output "   $url"

# --- 2. Konfiguracja -------------------------------------------------------
# Pisane BEZ BOM: PowerShell 5.1 domyslnie dopisuje znacznik, ktory przykleja sie
# do pierwszego klucza w pliku i ta jedna zmienna przestaje byc czytana.
Write-Output "2. Przestawiam ELDERMIND_BASE_URL i ELDERMIND_MCP_ALLOWED_HOSTS"
$text = [System.IO.File]::ReadAllText($envPath).TrimStart([char]0xFEFF).TrimEnd()
$text = ($text -split "`r?`n" | Where-Object { $_ -notmatch "^ELDERMIND_(BASE_URL|MCP_ALLOWED_HOSTS)=" }) -join "`n"
$text += "`nELDERMIND_BASE_URL=$url`n"
$text += "ELDERMIND_MCP_ALLOWED_HOSTS=$tunnelHost,127.0.0.1:8010,localhost:8010,api.eldermind.io`n"
[System.IO.File]::WriteAllText($envPath, $text, (New-Object System.Text.UTF8Encoding($false)))

# --- 3. Restart ------------------------------------------------------------
# Bez --reload: na Windowsie reloader przekazuje gniazdo procesowi potomnemu,
# wiec zabicie PID-u widocznego w netstat zabija martwego rodzica, a dziecko
# dalej trzyma port i serwis serwuje STARA konfiguracje. Objaw wyglada jak blad
# w kodzie, nie jak nieudany restart.
Write-Output "3. Restartuje serwis"
for ($i = 0; $i -lt 8; $i++) {
  $conns = @(Get-NetTCPConnection -LocalPort 8010 -State Listen -ErrorAction SilentlyContinue)
  if ($conns.Count -eq 0) { break }
  foreach ($c in $conns) { Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue }
  Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
    Where-Object { $_.CommandLine -match "multiprocessing-fork" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  Start-Sleep -Seconds 2
}
Start-Process -FilePath "powershell.exe" -ArgumentList `
  "-NoExit","-Command","cd '$repo'; & '$py' -m uvicorn app.main:app --port 8010"

for ($i = 0; $i -lt 30; $i++) {
  Start-Sleep -Seconds 2
  try { $null = Invoke-WebRequest "http://127.0.0.1:8010/health" -UseBasicParsing -TimeoutSec 5; break } catch {}
}

# --- 4. Weryfikacja --------------------------------------------------------
# Sprawdzamy to, co zrobi konektor, a nie to, ze "cos odpowiada".
Write-Output "4. Sprawdzam, co zobaczy Claude.ai"
$meta = Invoke-RestMethod "$url/.well-known/oauth-authorization-server" -TimeoutSec 30
if ($meta.issuer.TrimEnd('/') -ne $url.TrimEnd('/')) {
  Write-Output "   BLAD: issuer to $($meta.issuer), a powinien byc $url - serwis nie przeladowal konfiguracji"
  exit 1
}
Write-Output "   issuer zgodny z tunelem"

$body = '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"probe","version":"1"}}}'
try {
  Invoke-WebRequest "$url/mcp" -Method POST -UseBasicParsing -TimeoutSec 30 `
    -Headers @{ "Content-Type"="application/json"; "Accept"="application/json, text/event-stream" } -Body $body | Out-Null
  Write-Output "   BLAD: /mcp przepuscilo zadanie bez tokenu - konektor nie zaproponuje logowania"
  exit 1
} catch {
  $resp = $_.Exception.Response
  if ([int]$resp.StatusCode -eq 401 -and $resp.Headers['WWW-Authenticate'] -match "oauth-protected-resource") {
    Write-Output "   401 z poprawnym WWW-Authenticate"
  } else {
    Write-Output "   BLAD: /mcp odpowiedzialo $([int]$resp.StatusCode) zamiast 401 z challenge"
    exit 1
  }
}

Write-Output ""
Write-Output "GOTOWE. Wklej ten adres jako Custom Connector w Claude.ai:"
Write-Output ""
Write-Output "    $url/mcp"
Write-Output ""
Write-Output "Tunel zyje, dopoki nie zamkniesz jego okna. Po restarcie adres bedzie INNY -"
Write-Output "uruchom ten skrypt ponownie i podmien konektor."
