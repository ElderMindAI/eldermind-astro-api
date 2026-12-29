# Wdrożenie `eldermind-astro-api`

**Od 2026-12-29 produkcja stoi na `167.86.100.69`** (Contabo, 6 vCPU, 12 GB; procesy PM2 w `/root/ecosystem.eldermind.config.js`).

Stan na 2026-08-04, po pierwszym wdrożeniu na `31.70.109.184`.

## Układ na serwerze

| Ścieżka | Co to |
|---|---|
| `/var/www/eldermind-astro-api` | ten serwis, **własny `.venv`** |
| `/var/www/eldermind-core` | silnik, współdzielony z backendem raportowym |
| `/var/www/eldermind-astro-api/.env.local` | konfiguracja, `chmod 600`, nie w repo |
| `/etc/nginx/sites-available/api.eldermind.io` | vhost, kopia z `deploy/` |

**Osobny venv jest wymogiem, nie preferencją.** `mcp` 2.x potrzebuje
`starlette` 1.x, a backend raportowy stoi na `fastapi` 0.115 + `starlette` 0.38.
W jednym środowisku jedno z nich przestanie działać.

## Procedura

Całość robi `tools/provision.sh` na serwerze. Poniżej to, co w nim siedzi
i dlaczego — bo trzy rzeczy nie są oczywiste.

### 1. Rdzeń przed API

```bash
.venv/bin/pip install -e /var/www/eldermind-core
.venv/bin/pip install -e "/var/www/eldermind-astro-api[mcp]"
```

Kolejność ma znaczenie: `eldermind-astro-api` deklaruje `eldermind-core` jako
zależność, a tego pakietu nie ma na PyPI. Zainstalowany pierwszy jest już
„satisfied"; w odwrotnej kolejności pip próbuje go pobrać i przerywa instalację.

### 2. `[mcp]` jest obowiązkowe

Bez tego ekstrasa `pip install -e .` daje serwis, który **wstaje, odpowiada 200
na `/health` i ma komplet tras REST — ale nie ma `/mcp`.** Konektor dostaje 404
i żadnego wyjaśnienia. Od Fazy 10 `create_app()` odmawia startu w takim stanie
przy `ELDERMIND_ENV=production`, zamiast pozwolić temu przejść niezauważenie.

### 3. Trzy zmienne, których pomylenie objawia się myląco

| Zmienna | Co się dzieje przy złej wartości |
|---|---|
| `ELDERMIND_BASE_URL` | Wyprowadzają się z niej **wszystkie** adresy w metadanych OAuth. Zła wartość = konektor odkryje endpointy pod adresem, którego nie ma. |
| `ELDERMIND_MCP_ALLOWED_HOSTS` | Musi zawierać `api.eldermind.io`. Bez tego SDK odrzuca **każde** żądanie MCP kodem **421 Misdirected Request** — nie 500 — i objaw łatwo wziąć za problem z nginx. |
| `ELDERMIND_ADMIN_API_KEY` | Musi być identyczny z `ASTRO_API_ADMIN_KEY` we froncie, inaczej panel klienta dostaje 401 przy każdej operacji. |

Dodatkowo `ELDERMIND_DOCS_URL` **musi zawierać prefiks języka**:
`https://eldermind.io/pl/api/docs`. Matcher w `eldermind-frontend/src/proxy.ts`
wyklucza `/api` z routingu next-intl, więc `/api/docs` trafia w przestrzeń tras
API Next.js i daje 404. Ten adres siedzi w **każdej** odpowiedzi błędu.

### 4. `ELDERMIND_KEY_PEPPER` — nierotowalny

Sekret domieszany do każdego `key_hash`. To on sprawia, że sama baza nie
wystarczy do podrobienia klucza (obok leży `key_lookup`, zwykły SHA-256).

**Utrata tej wartości unieważnia wszystkie klucze klientów bezpowrotnie** —
plaintext nie jest nigdzie przechowywany, więc hasza nie da się przeliczyć.
Kopia zapasowa tam, gdzie kopia klucza `service_role` Supabase.
`validate_production()` odmawia startu bez niego (minimum 32 znaki).

## nginx

Vhost leży w `deploy/api.eldermind.io.nginx.conf`. Dwie rzeczy, bez których
konektor wisi:

- **`proxy_buffering off` na `/mcp`** — inaczej strumień SSE siedzi w buforze
  nginx, a konektor czeka na dane, które zostały już wysłane.
- **`proxy_read_timeout 3600`** — sesja MCP jest długożyjąca; domyślne 60 s
  zrywa ją w połowie rozmowy, a błąd pojawia się po stronie klienta, więc
  wygląda jak problem z konektorem.

Zawsze `nginx -t` przed `nginx -s reload`. **Reload, nie restart** — na tej
maszynie stoją jeszcze `eldermind.io` i `aniaimarcin.pl` (żywe zaproszenia
weselne), a reload nie zrywa istniejących połączeń.

## Weryfikacja

```bash
bash tools/verify_local.sh     # na serwerze, przeciwko 127.0.0.1:8010
pwsh tools/verify_public.ps1   # ze stacji, przez Cloudflare
```

Drugi jest tym, który coś znaczy. W Fazach 5, 7 i 9 realne błędy przechodziły
przez testy jednostkowe i przez wywołania lokalne, a wychodziły dopiero przy
prawdziwym ruchu — ostatnie dwa znalazł dopiero konektor Claude.ai.

Sprawdzane jest w szczególności to, że `/mcp` bez tokenu zwraca **401
z nagłówkiem `WWW-Authenticate`**, a nie 200, nie 307 i nie 421. Konektor
odkrywa logowanie **wyłącznie** z tej odpowiedzi; bez niej dodałby serwer,
zameldował sukces i wywracał się na każdym wywołaniu.

## Wdrożenie z `git archive` (od S13, 03.12.2026)

Kod jedzie z zatwierdzonego commitu (`git archive --prefix=eldermind-astro-api/ main`), `rsync --delete`
z wykluczeniami `.env.local`, `/.env.local.bak*`, `.venv`, `__pycache__`, `.pytest_cache`, `*.egg-info`,
`/.vscode`, `*.bak-*` (ręczne kopie plików na serwerze). Gdy zmienia się tylko kod (nie zależności w
`pyproject.toml`), `pip install -e` pakietu API nie jest potrzebny — wystarczy `pm2 restart eldermind-astro-api`.
Rdzeń w venvie API: `pip install -e /var/www/eldermind-core`, potem restart `eldermind-astro-api`
**i** `eldermind-astro-worker` (tranzyty liczy worker).

**Pułapka:** na Windowsie z `core.autocrlf=true` `git archive` oddaje pliki z CRLF. Python tego nie widzi,
ale `bash tools/verify_local.sh` padał na składni (`then\r`) i `curl` dostawał adres z `\r` (HTTP 000) —
wygląda na niedziałające API, choć API działa. Od 03.12 `.gitattributes` wymusza LF dla `*.sh`.
Kontrola po wdrożeniu S13: nagłówek `x-engine-version` i wykres drakoniczny przez `app.service.compute_single`
(ta sama droga co `/v1/*`, bez klucza i bez naliczania kredytów).

## Czego nie restartować

```bash
pm2 restart eldermind-astro-api    # tak
pm2 restart all                    # NIGDY
```

Na serwerze stoi `wedding-backend` — cudzy projekt obsługujący żywe
potwierdzenia obecności na weselu.
