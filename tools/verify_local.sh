#!/bin/bash
# Weryfikacja eldermind-astro-api na 127.0.0.1:8010, PRZED wystawieniem na swiat.
#
# Sprawdza dokladnie to, co w Fazie 5a znalazl dopiero prawdziwy konektor
# Claude.ai, a czego nie znalazly ani testy, ani klient MCP w VS Code:
#   - /mcp BEZ tokenu musi dac 401 z naglowkiem WWW-Authenticate (RFC 9728).
#     Gdy dawalo 200, konektor dodawal serwer, meldowal sukces i wywracal sie
#     na kazdym wywolaniu, bo nigdy nie odkryl, ze trzeba sie zalogowac.
#   - /mcp BEZ ukosnika nie moze przekierowywac na /mcp/. Klient idacy za
#     przekierowaniem ma prawo porzucic naglowek Authorization, a to wlasnie
#     adres bez ukosnika wkleja sie do konektora.

BASE="http://127.0.0.1:8010"
fail=0

echo "1. /health"
code=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/health")
echo "   HTTP $code"
[ "$code" = "200" ] || { echo "   BLAD: oczekiwano 200"; fail=1; }

echo
echo "2. /mcp bez tokenu - ma byc 401 z WWW-Authenticate, nie 200 i nie 307"
out=$(curl -s -i -o - -w '\nFINAL:%{http_code}' -X POST "$BASE/mcp" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"probe","version":"1"}}}')
code=$(echo "$out" | grep -oP 'FINAL:\K\d+')
echo "   HTTP $code"
if [ "$code" = "307" ] || [ "$code" = "308" ]; then
  echo "   BLAD: przekierowanie - klient moze porzucic Authorization"
  fail=1
elif [ "$code" != "401" ]; then
  echo "   BLAD: oczekiwano 401"
  fail=1
fi
if echo "$out" | grep -qi 'WWW-Authenticate'; then
  echo "   WWW-Authenticate: $(echo "$out" | grep -i 'WWW-Authenticate' | head -1 | cut -c1-110)"
  echo "$out" | grep -qi 'oauth-protected-resource' \
    && echo "   zawiera oauth-protected-resource" \
    || { echo "   BLAD: brak oauth-protected-resource"; fail=1; }
else
  echo "   BLAD: brak naglowka WWW-Authenticate - konektor nie zaproponuje logowania"
  fail=1
fi

echo
echo "3. Metadane OAuth - issuer musi byc publiczny, nie lokalny"
meta=$(curl -s "$BASE/.well-known/oauth-authorization-server")
echo "   $(echo "$meta" | head -c 220)"
echo "$meta" | grep -q 'https://api.eldermind.io' \
  && echo "   issuer wskazuje na api.eldermind.io" \
  || { echo "   BLAD: zly issuer - konektor odkryje endpointy pod adresem, ktorego nie ma"; fail=1; }

echo
echo "4. Metadane zasobu chronionego - pod adresem, KTORY PODAL naglowek"
# Nie zgadujemy sciezki. RFC 9728 dokleja sciezke zasobu, wiec metadane leza
# pod /.well-known/oauth-protected-resource/mcp, a nie w korzeniu. Konektor
# pojdzie dokladnie tam, gdzie wskazal naglowek - wiec to sprawdzamy.
meta_url=$(curl -s -i -X POST "$BASE/mcp" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -d '{}' \
  | grep -i 'www-authenticate' | grep -oP 'resource_metadata="\K[^"]+')
echo "   naglowek wskazuje: $meta_url"
if [ -z "$meta_url" ]; then
  echo "   BLAD: nie wyczytalem adresu z naglowka"
  fail=1
else
  # Publiczny host jeszcze nie stoi za nginx, wiec pytamy lokalnie tym samym
  # Hostem, ktory bedzie widzial SDK.
  local_path=$(echo "$meta_url" | sed 's|https://api.eldermind.io||')
  code=$(curl -s -o /dev/null -w '%{http_code}' -H 'Host: api.eldermind.io' "$BASE$local_path")
  echo "   HTTP $code ($local_path)"
  [ "$code" = "200" ] || { echo "   BLAD: konektor dostanie $code tam, gdzie go wyslalismy"; fail=1; }
fi

echo
echo "5. /v1 bez klucza - ma byc 401, nie 200"
code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/v1/human-design/chart" \
  -H 'Content-Type: application/json' -d '{"subject":{"birth_date":"1990-01-01","birth_time":"12:00","latitude":52.2,"longitude":21.0,"timezone":"Europe/Warsaw"}}')
echo "   HTTP $code"
[ "$code" = "401" ] || { echo "   BLAD: oczekiwano 401"; fail=1; }

echo
echo "6. Redis - liczniki i cache musza miec stan wspoldzielony"
redis-cli -n 3 ping >/dev/null 2>&1 && echo "   db3 odpowiada" || { echo "   BLAD"; fail=1; }
echo "   kluczy w db3: $(redis-cli -n 3 dbsize | awk '{print $1}')"
echo "   kluczy w db0 (kolejka raportow, nie ruszamy): $(redis-cli -n 0 dbsize | awk '{print $1}')"

echo
if [ $fail -eq 0 ]; then
  echo "WSZYSTKO OK - mozna wystawiac przez nginx"
else
  echo "SA BLEDY - nie wystawiaj"
  exit 1
fi
