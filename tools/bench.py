"""Powtarzalny pomiar wydajnosci - ten sam na stacji roboczej i na VPS.

Liczby z §5e/§5f rejestru (`DEFERRED_VPS_TASKS.md`) powstaly doraznie i nie dalo
sie ich odtworzyc, a §9 Fazy 10 wymaga porownania "przed i po" na dwoch
maszynach. Stad ten plik: jedno wywolanie, ten sam ksztalt wyniku.

Dwie czesci, bo mierza rozne rzeczy:

  A. Mikropomiar haszowania - w procesie, bez serwera. Odpowiada na pytanie
     "ile kosztuje samo uwierzytelnienie", ktore bylo diagnoza z §5e.
  B. Przepustowosc HTTP - przeciwko dzialajacemu serwisowi, szeregowo i przy
     4/8 rownoczesnych. Odpowiada na pytanie, czy pogorszenie/poprawa z A widac
     na wylocie.

Uzycie:

    # tylko czesc A, nie wymaga niczego
    python tools/bench.py --hash-only

    # calosc, przeciwko lokalnie uruchomionemu serwisowi
    python tools/bench.py --base-url http://127.0.0.1:8010 --key sk_test_development

Kazde zadanie w czesci B idzie z INNA data urodzenia, zeby omijac cache -
inaczej mierzylibysmy szybkosc Redisa, a nie serwisu.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass


# --- Czesc A: koszt samego uwierzytelnienia --------------------------------


def bench_hashing(rounds: int = 40) -> None:
    """Porownuje schemat obecny ze schematem, ktory byl tu przed Faza 10."""
    from argon2 import PasswordHasher

    from app.auth import generate_key, hash_key, verify_key_hash

    raw = generate_key()

    print("A. Koszt weryfikacji jednego klucza")
    print("   (to jest tor gorący KAZDEGO zadania - REST i MCP)")
    print()

    peppered = hash_key(raw)
    times = []
    for _ in range(rounds):
        start = time.perf_counter()
        verify_key_hash(peppered, raw)
        times.append((time.perf_counter() - start) * 1000)
    hmac_ms = statistics.median(times)
    print(f"   HMAC-SHA256 (obecny)          {hmac_ms:8.4f} ms")

    # Stary schemat mierzony na mniejszej probce - jest o cztery rzedy wielkosci
    # wolniejszy i pelna probka trwalaby minute.
    hasher = PasswordHasher()
    legacy = hasher.hash(raw)
    times = []
    for _ in range(max(3, rounds // 8)):
        start = time.perf_counter()
        verify_key_hash(legacy, raw)
        times.append((time.perf_counter() - start) * 1000)
    argon_ms = statistics.median(times)
    print(f"   argon2id t=3 m=64MB p=4 (stary) {argon_ms:6.1f} ms")
    print()
    print(f"   roznica: {argon_ms / hmac_ms:,.0f}x")
    print()


# --- Czesc B: przepustowosc HTTP -------------------------------------------


@dataclass
class Load:
    label: str
    path: str
    body: dict


def _subject(day: int) -> dict:
    """Rozna data na kazde zadanie - inaczej mierzymy cache, nie serwis."""
    return {
        "birth_date": f"{1970 + day % 45}-{1 + day % 12:02d}-{1 + day % 28:02d}",
        "birth_time": f"{day % 24:02d}:{day % 60:02d}",
        "latitude": 52.2297,
        "longitude": 21.0122,
        "timezone": "Europe/Warsaw",
        "gender": "male",
        "full_name": "Marcin Jan Kowalski",
        # Przypiete: bez tego wynik systemow zaleznych od daty odniesienia
        # zmienia sie miedzy uruchomieniami i porownanie "przed i po" traci sens.
        "reference_date": "2026-07-31",
    }


#: Kody odrzucen zebrane w trakcie przebiegu. Rate limiter liczy sie PRZED
#: walidacja, wiec nieudany przebieg zjada okno nastepnemu - a przebieg, ktory
#: po cichu zmierzyl same 429, wyglada jak wynik.
_rejections: dict[int, int] = {}


def _one_request(base_url: str, key: str, load: Load, day: int) -> float | None:
    body = dict(load.body)
    body["subject"] = _subject(day)
    req = urllib.request.Request(
        f"{base_url}{load.path}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            resp.read()
    except urllib.error.HTTPError as exc:
        _rejections[exc.code] = _rejections.get(exc.code, 0) + 1
        if _rejections[exc.code] == 1:  # pierwszy raz - pokaz tresc
            body_text = exc.read().decode("utf-8", "replace")[:200]
            print(f"      pierwsze HTTP {exc.code}: {body_text}")
        return None
    except Exception as exc:  # noqa: BLE001
        _rejections[0] = _rejections.get(0, 0) + 1
        if _rejections[0] == 1:
            print(f"      blad: {exc}")
        return None
    return (time.perf_counter() - start) * 1000


def bench_throughput(base_url: str, key: str, requests_per_run: int = 24) -> None:
    base_url = base_url.rstrip("/")
    loads = [
        Load("Human Design (1 kredyt)", "/v1/human-design/chart", {}),
        Load("Wedyjska (1 kredyt)", "/v1/vedic/chart", {}),
        Load("Bundle 8-w-1 (6 kredytow)", "/v1/profile/complete", {}),
    ]

    print("B. Przepustowosc HTTP (rozne daty, cache omijany)")
    print()
    print(f"   {'obciazenie':30s} {'1 rownocz.':>12s} {'4 rownocz.':>12s} {'8 rownocz.':>12s}")

    counter = [0]
    for load in loads:
        cells = []
        for workers in (1, 4, 8):
            start = time.perf_counter()
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = []
                for _ in range(requests_per_run):
                    counter[0] += 1
                    futures.append(
                        pool.submit(_one_request, base_url, key, load, counter[0])
                    )
                results = [f.result() for f in futures]
            elapsed = time.perf_counter() - start
            ok = [r for r in results if r is not None]
            if not ok:
                cells.append("BLAD")
                continue
            cells.append(f"{len(ok) / elapsed:.1f} req/s")
        print(f"   {load.label:30s} {cells[0]:>12s} {cells[1]:>12s} {cells[2]:>12s}")
    print()

    # Trafienie w cache: to samo zadanie dwa razy. §5e nazywa ten wiersz
    # diagnoza - jesli kosztuje tyle co obliczenie, placimy za uwierzytelnienie.
    load = loads[1]
    _one_request(base_url, key, load, 999_001)
    times = [_one_request(base_url, key, load, 999_001) for _ in range(10)]
    hits = [t for t in times if t is not None]
    if hits:
        print(f"   odpowiedz z cache (bundle):  {statistics.median(hits):.1f} ms")
    print()

    if _rejections:
        summary = ", ".join(f"HTTP {code}: {n}" for code, n in sorted(_rejections.items()))
        print(f"   ODRZUCENIA: {summary}")
        if 429 in _rejections:
            print(
                "   Limit zapytan zdusil pomiar - liczby wyzej sa zanizone.\n"
                "   Rate limiter dziala w oknie 60 s i liczy TAKZE zadania odrzucone\n"
                "   wczesniej, wiec nieudany przebieg zjada okno nastepnemu.\n"
                "   Zrestartuj serwis albo odczekaj minute i powtorz."
            )
        print()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8010")
    parser.add_argument("--key", default="sk_test_development")
    parser.add_argument("--hash-only", action="store_true")
    parser.add_argument("--requests", type=int, default=24)
    args = parser.parse_args()

    print()
    bench_hashing()
    if not args.hash_only:
        bench_throughput(args.base_url, args.key, args.requests)


if __name__ == "__main__":
    main()
