"""The consent screen — the only part of the OAuth flow a human ever sees.

Everything else in the dance is machine-to-machine and handled by the SDK. This
is where a person decides whether Claude gets to spend their credits, so it has
to state plainly: which application is asking, which systems it will reach, and
whose account is being connected.

Identity is proved with an existing API key. That is deliberate rather than
provisional: an OAuth token here is a *delegation* of an account that already
exists, not a new account. When the customer dashboard ships in phase 7 this
form gets a Supabase session instead of a key field, and nothing downstream
changes — the consent still ends in `complete_authorization`.
"""

from __future__ import annotations

import html

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from eldermind_core.profile import ALL_SYSTEMS

from app.auth import ALL_ENTITLEMENTS, get_store
from app.oauth import SCOPE_READ, get_provider

router = APIRouter(prefix="/oauth", tags=["oauth"])

_PAGE = """<!doctype html>
<html lang="pl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Eldermind — autoryzacja</title>
<style>
 :root {{ color-scheme: light dark; }}
 body {{ font: 16px/1.6 system-ui, -apple-system, "Segoe UI", sans-serif;
        max-width: 34rem; margin: 3rem auto; padding: 0 1.25rem; }}
 h1 {{ font-size: 1.4rem; margin-bottom: .25rem; }}
 .app {{ font-weight: 600; }}
 ul {{ padding-left: 1.2rem; }}
 li {{ margin: .15rem 0; }}
 label {{ display: block; margin: 1.5rem 0 .4rem; font-weight: 600; }}
 input {{ width: 100%; padding: .6rem .7rem; font: inherit; border-radius: .4rem;
          border: 1px solid #8886; background: transparent; color: inherit; }}
 button {{ margin-top: 1.25rem; padding: .65rem 1.4rem; font: inherit;
           font-weight: 600; border: 0; border-radius: .4rem;
           background: #4f46e5; color: #fff; cursor: pointer; }}
 .muted {{ color: #8a8a8a; font-size: .9rem; }}
 .error {{ padding: .7rem .9rem; border-radius: .4rem; margin: 1rem 0;
           background: #dc262622; border: 1px solid #dc262666; }}
</style></head><body>
<h1>Połącz z Eldermind Astro</h1>
<p><span class="app">{client}</span> prosi o dostęp do Twojego konta.</p>
{error}
<p>Aplikacja będzie mogła:</p>
<ul>{scopes}</ul>
<form method="post" action="/oauth/consent">
  <input type="hidden" name="request" value="{handle}">
  <label for="key">Twój klucz API</label>
  <input id="key" name="api_key" type="password" autocomplete="off"
         placeholder="sk_live_..." required autofocus>
  <p class="muted">Klucz znajdziesz w panelu na eldermind.io. Zapytania tej
     aplikacji będą zużywać kredyty z tego konta. Dostęp odwołasz w każdej chwili.</p>
  <button type="submit">Zezwól</button>
</form>
</body></html>"""

_SYSTEM_LABELS = {
    "western": "astrologia zachodnia",
    "vedic": "astrologia wedyjska",
    "human_design": "Human Design",
    "gene_keys": "Gene Keys",
    "matrix": "Matryca Losu",
    "bazi": "BaZi",
    "numerology": "numerologia",
    "draconic": "karta drakoniczna",
}


def _describe(scopes: list[str]) -> str:
    if not scopes or SCOPE_READ in scopes:
        return "<li>odczytywać wszystkie systemy dostępne w Twoim planie</li>"
    items = []
    for scope in scopes:
        if scope.startswith("system:"):
            key = scope.split(":", 1)[1]
            items.append(f"<li>odczytywać: {_SYSTEM_LABELS.get(key, key)}</li>")
    return "".join(items) or "<li>odczytywać podstawowe dane</li>"


def _render(handle: str, client_name: str, scopes: list[str], error: str = "") -> str:
    return _PAGE.format(
        handle=html.escape(handle),
        client=html.escape(client_name),
        scopes=_describe(scopes),
        error=f'<p class="error">{html.escape(error)}</p>' if error else "",
    )


def _client_name(client_id: str) -> str:
    client = get_provider().clients.get(client_id)
    return (client.client_name if client and client.client_name else client_id) or "Aplikacja"


@router.get("/consent", response_class=HTMLResponse, include_in_schema=False)
async def consent_form(request: Request) -> HTMLResponse:
    provider = get_provider()
    provider.prune()

    handle = request.query_params.get("request", "")
    pending = provider.pending.get(handle)
    if pending is None:
        # Expired or replayed. Say so rather than showing a form that will fail.
        return HTMLResponse(
            "<h1>Link wygasł</h1><p>Rozpocznij łączenie od nowa w swojej aplikacji.</p>",
            status_code=400,
        )

    return HTMLResponse(
        _render(handle, _client_name(pending.client_id), pending.params.scopes or [])
    )


@router.post("/consent", include_in_schema=False, response_model=None)
async def consent_submit(
    request: str = Form(...), api_key: str = Form(...)
) -> HTMLResponse | RedirectResponse:
    provider = get_provider()
    pending = provider.pending.get(request)
    if pending is None:
        return HTMLResponse(
            "<h1>Link wygasł</h1><p>Rozpocznij łączenie od nowa.</p>", status_code=400
        )

    record = get_store().verify(api_key)
    if record is None:
        # The pending request stays alive so a typo does not force the user back
        # through the whole flow.
        return HTMLResponse(
            _render(
                request,
                _client_name(pending.client_id),
                pending.params.scopes or [],
                error="Ten klucz jest nieprawidłowy lub został odwołany.",
            ),
            status_code=401,
        )

    redirect_url = provider.complete_authorization(request, record)
    # 303: the browser must follow with GET, not repeat the POST.
    return RedirectResponse(redirect_url, status_code=303)


@router.get("/scopes", tags=["oauth"], summary="Scopes this server understands")
async def scopes() -> dict:
    """Published so a client can request something narrower than everything."""
    return {
        "scopes": [
            {
                "scope": SCOPE_READ,
                "description": "Read every system included in the plan.",
            },
            *[
                {
                    "scope": f"system:{system}",
                    "description": f"Read {_SYSTEM_LABELS.get(system, system)} only.",
                }
                for system in ALL_SYSTEMS
            ],
        ],
        "note": (
            "Scopes narrow access, never widen it. Effective access is the "
            "plan's entitlements intersected with the granted scopes."
        ),
        "wildcard_entitlement": ALL_ENTITLEMENTS,
    }
