#!/bin/bash
# Stawia eldermind-astro-api na VPS. Idempotentny - mozna puscic ponownie.
#
# Konfiguracja jest SKLADANA NA SERWERZE z wartosci, ktore juz tu sa
# (Supabase i Resend z .env.local frontu), a nowe sekrety generuje sam.
# Dzieki temu zaden sekret nie przechodzi przez stacje robocza ani przez
# historie polecen.
#
# Osobny venv, nie wspolny z backendem raportowym: mcp 2.x wymaga starlette 1.x,
# a backend raportowy stoi na fastapi 0.115 + starlette 0.38. W jednym
# srodowisku jedno z nich przestanie dzialac.

set -euo pipefail

APP_DIR="/var/www/eldermind-astro-api"
CORE_DIR="/var/www/eldermind-core"
FRONT_ENV="/var/www/eldermind-frontend/.env.local"
ENV_FILE="$APP_DIR/.env.local"
STAGING="/opt/staging/api/eldermind-astro-api"

echo "==> 1. Kod"
mkdir -p "$APP_DIR"
rsync -a --delete \
  --exclude='.env.local' --exclude='.venv' --exclude='__pycache__' \
  --exclude='.pytest_cache' \
  "$STAGING/" "$APP_DIR/"

echo "==> 2. Venv (osobny od backendu raportowego)"
if [ ! -d "$APP_DIR/.venv" ]; then
  python3 -m venv "$APP_DIR/.venv"
fi
"$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip

echo "==> 3. Zaleznosci"
# Rdzen MUSI byc pierwszy. eldermind-astro-api deklaruje go jako zaleznosc,
# a nie ma go na PyPI - pip probowalby go pobrac i przerwal instalacje.
# Zainstalowany wczesniej jest juz "satisfied" i pip go nie szuka.
"$APP_DIR/.venv/bin/pip" install --quiet -e "$CORE_DIR"
# `[mcp]` jest OBOWIAZKOWE, mimo ze pyproject trzyma je w optional-dependencies.
# Bez tego ekstrasa app/main.py lapie ImportError i wstaje BEZ serwera MCP -
# czyli bez funkcji, dla ktorej ten serwis istnieje - i nie mowi o tym ani slowa.
"$APP_DIR/.venv/bin/pip" install --quiet -e "$APP_DIR[mcp]"

echo "==> 4. Konfiguracja"
# Wyciaga wartosc z pliku .env, obcinajac komentarz na koncu linii i biale znaki.
read_env() {
  grep -m1 "^$1=" "$2" 2>/dev/null | cut -d= -f2- | sed 's/[[:space:]]*#.*$//' | xargs || true
}

SUPA_URL="$(read_env SUPABASE_URL "$FRONT_ENV")"
SUPA_KEY="$(read_env SUPABASE_SERVICE_ROLE_KEY "$FRONT_ENV")"
RESEND_KEY="$(read_env RESEND_API_KEY "$FRONT_ENV")"
RESEND_FROM="$(read_env RESEND_FROM_EMAIL "$FRONT_ENV")"

if [ -z "$SUPA_URL" ] || [ -z "$SUPA_KEY" ]; then
  echo "BLAD: nie wyczytalem Supabase z $FRONT_ENV - przerywam"
  exit 1
fi

# Sekrety generowane raz. Przy ponownym uruchomieniu zachowujemy istniejace:
# zmiana pieprzu uniewaznilaby WSZYSTKIE klucze klientow bezpowrotnie, bo
# plaintext nie jest nigdzie przechowywany i hasza nie da sie przeliczyc.
gen() { python3 -c 'import secrets; print(secrets.token_urlsafe(32))'; }

if [ -f "$ENV_FILE" ]; then
  PEPPER="$(read_env ELDERMIND_KEY_PEPPER "$ENV_FILE")"
  ADMIN_KEY="$(read_env ELDERMIND_ADMIN_API_KEY "$ENV_FILE")"
  echo "    plik konfiguracyjny juz istnieje - zachowuje pieprz i klucz admina"
fi
PEPPER="${PEPPER:-$(gen)}"
ADMIN_KEY="${ADMIN_KEY:-adm_$(gen)}"

# Bez komentarzy w linii z wartoscia i bez cudzyslowow: ten plik czyta
# pydantic-settings, a rowniez trafia do niego to, co pozniej dopisujemy
# do frontu przez `node --env-file`.
cat > "$ENV_FILE" <<EOF
# Generowane przez provision_api.sh. Nie commitowac.
ELDERMIND_ENV=production
ELDERMIND_BASE_URL=https://api.eldermind.io

# Bez prefiksu jezyka byloby 404: matcher w proxy.ts wyklucza /api z routingu
# next-intl, wiec /api/docs trafia w przestrzen tras API Next.js, a nie na
# strone dokumentacji. Ten adres siedzi w KAZDEJ odpowiedzi bledu.
ELDERMIND_DOCS_URL=https://eldermind.io/pl/api/docs

# Musi zawierac publiczny host, inaczej SDK MCP odrzuca zadania kodem 421
# (ochrona przed DNS rebinding), co bardzo latwo wziac za problem z nginx.
ELDERMIND_MCP_ALLOWED_HOSTS=api.eldermind.io,127.0.0.1:8010,localhost:8010

ELDERMIND_USE_REDIS=true
ELDERMIND_REDIS_URL=redis://127.0.0.1:6379/3

ELDERMIND_SUPABASE_URL=$SUPA_URL
ELDERMIND_SUPABASE_SERVICE_ROLE_KEY=$SUPA_KEY

ELDERMIND_KEY_PEPPER=$PEPPER
ELDERMIND_ADMIN_API_KEY=$ADMIN_KEY

ELDERMIND_RESEND_API_KEY=$RESEND_KEY
ELDERMIND_RESEND_FROM_EMAIL=$RESEND_FROM
ELDERMIND_DASHBOARD_URL=https://eldermind.io/pl/dashboard

# Alerty o stanie maszyny (5c). Progi zyja w app/health.py i sa te same,
# ktore rysuje konsola operatora - tutaj konfiguruje sie tylko adresata
# i czestotliwosc.
ELDERMIND_OPERATOR_EMAIL=${OPERATOR_EMAIL:-eldermindgonzo@gmail.com}
ELDERMIND_ALERT_CHECK_SECONDS=300
ELDERMIND_ALERT_REPEAT_SECONDS=3600

# Pusta wartosc = modul subskrypcji wylaczony (deny by default). Wlaczenie to
# wklejenie czterech identyfikatorow wariantow po audycie LemonSqueezy.
ELDERMIND_LEMONSQUEEZY_VARIANTS=

# Jeden vCPU. To nie optymalizacja, tylko warunek stabilnosci: bez tego
# rownolegle obliczenia zatrzymuja frontend, raporty i wesele.
ELDERMIND_MAX_CONCURRENT_CALCULATIONS=2
ELDERMIND_CALCULATION_QUEUE_TIMEOUT_SECONDS=20
EOF
chmod 600 "$ENV_FILE"
echo "    zapisane, uprawnienia 600"

echo "==> 5. Bramka: czy serwis w ogole wstanie z ta konfiguracja"
cd "$APP_DIR"
set +e
"$APP_DIR/.venv/bin/python" - <<'PYGATE'
import sys

from dotenv import load_dotenv
load_dotenv(".env.local")

try:
    from app.config import get_settings
    settings = get_settings()
    settings.validate_production()
    print(f"    env={settings.env} base={settings.base_url}")
    print(f"    redis={settings.use_redis} hosty MCP={settings.allowed_hosts}")
    print(f"    pieprz: {len(settings.key_pepper)} znakow")
except Exception as exc:
    print(f"    BLAD KONFIGURACJI: {exc}")
    sys.exit(1)

try:
    from app.main import app
    print(f"    aplikacja: {len(app.routes)} tras")
except Exception as exc:
    print(f"    BLAD IMPORTU: {exc!r}")
    sys.exit(1)

# Sprawdzane osobno, bo main.py lapie ImportError wokol montowania MCP
# i wstaje bez niego po cichu. Serwis bez /mcp wyglada na zdrowy pod kazdym
# innym wzgledem - a jest pozbawiony funkcji, dla ktorej powstal.
if getattr(app.state, "mcp_server", None) is None:
    print("    BLAD: serwer MCP sie NIE zamontowal (brak pakietu mcp?)")
    sys.exit(1)
mounted = [r for r in app.routes if getattr(r, "path", "") == "/mcp"]
print(f"    MCP zamontowany: {'tak' if mounted else 'NIE'}")
if not mounted:
    sys.exit(1)
PYGATE
GATE=$?
set -e
if [ $GATE -ne 0 ]; then
  echo "BRAMKA NIE PRZESZLA - nie uruchamiam procesu PM2"
  exit 1
fi

echo
echo "GOTOWE. Klucz admina do wpisania we froncie jako ASTRO_API_ADMIN_KEY:"
echo "    $ADMIN_KEY"
