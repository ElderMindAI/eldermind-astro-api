# Weryfikacja https://api.eldermind.io z zewnatrz, przez Cloudflare.
#
# To jest jedyny test, ktory cos znaczy: w Fazach 5, 7 i 9 realne bledy
# przechodzily przez testy jednostkowe i przez wywolania lokalne, a wychodzily
# dopiero przez prawdziwy ruch. Dwa ostatnie (401 na /mcp i przekierowanie 307)
# znalazl dopiero konektor Claude.ai.

$base = "https://api.eldermind.io"
$fail = 0

function Show($label, $value) { "{0,-42} {1}" -f $label, $value }

Write-Output "1. /health przez Cloudflare"
try {
  $r = Invoke-WebRequest "$base/health" -UseBasicParsing -TimeoutSec 30
  Show "   HTTP" $r.StatusCode
  Show "   przez Cloudflare" $(if ($r.Headers['cf-ray']) { "tak (cf-ray obecny)" } else { "NIE - ruch omija CDN" })
  Show "   tresc" $r.Content.Substring(0, [Math]::Min(120, $r.Content.Length))
} catch { Show "   BLAD" $_.Exception.Message; $fail = 1 }

Write-Output ""
Write-Output "2. /mcp bez tokenu - 401 z WWW-Authenticate, NIE 421 i NIE 307"
$body = '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"probe","version":"1"}}}'
try {
  $null = Invoke-WebRequest "$base/mcp" -Method POST -UseBasicParsing -TimeoutSec 30 `
    -Headers @{ "Content-Type" = "application/json"; "Accept" = "application/json, text/event-stream" } -Body $body
  Show "   BLAD" "przepuscilo bez tokenu - konektor nie zaproponuje logowania"
  $fail = 1
} catch {
  $resp = $_.Exception.Response
  $code = [int]$resp.StatusCode
  Show "   HTTP" $code
  if ($code -eq 421) {
    Show "   BLAD" "421 Misdirected - host spoza ELDERMIND_MCP_ALLOWED_HOSTS"
    $fail = 1
  } elseif ($code -eq 307 -or $code -eq 308) {
    Show "   BLAD" "przekierowanie - klient moze porzucic Authorization"
    $fail = 1
  } elseif ($code -ne 401) {
    Show "   BLAD" "oczekiwano 401"
    $fail = 1
  } else {
    $wa = $resp.Headers['WWW-Authenticate']
    Show "   WWW-Authenticate" $(if ($wa) { $wa.Substring(0, [Math]::Min(90, $wa.Length)) } else { "BRAK" })
    if (-not $wa -or $wa -notmatch 'oauth-protected-resource') {
      Show "   BLAD" "brak wskazania metadanych"
      $fail = 1
    }
  }
}

Write-Output ""
Write-Output "3. Metadane OAuth - to, co konektor odkrywa jako pierwsze"
try {
  $meta = Invoke-RestMethod "$base/.well-known/oauth-authorization-server" -TimeoutSec 30
  Show "   issuer" $meta.issuer
  Show "   authorization_endpoint" $meta.authorization_endpoint
  Show "   registration_endpoint" $meta.registration_endpoint
  if ($meta.issuer.TrimEnd('/') -ne $base) { Show "   BLAD" "issuer != $base"; $fail = 1 }
} catch { Show "   BLAD" $_.Exception.Message; $fail = 1 }

Write-Output ""
Write-Output "4. Metadane zasobu - pod adresem z naglowka"
try {
  $pr = Invoke-RestMethod "$base/.well-known/oauth-protected-resource/mcp" -TimeoutSec 30
  Show "   resource" $pr.resource
  Show "   authorization_servers" ($pr.authorization_servers -join ", ")
} catch { Show "   BLAD" $_.Exception.Message; $fail = 1 }

Write-Output ""
Write-Output "5. Naglowki Cloudflare na /mcp - czy nie cache'uje strumienia"
try {
  $null = Invoke-WebRequest "$base/mcp" -Method POST -UseBasicParsing -TimeoutSec 20 `
    -Headers @{ "Content-Type" = "application/json"; "Accept" = "application/json, text/event-stream" } -Body $body
} catch {
  $h = $_.Exception.Response.Headers
  Show "   cf-cache-status" $(if ($h['cf-cache-status']) { $h['cf-cache-status'] } else { "brak (dobrze)" })
  Show "   server" $h['Server']
}

Write-Output ""
if ($fail -eq 0) {
  Write-Output "WSZYSTKO OK - adres do wklejenia jako Custom Connector:"
  Write-Output ""
  Write-Output "    $base/mcp"
} else {
  Write-Output "SA BLEDY"
  exit 1
}
