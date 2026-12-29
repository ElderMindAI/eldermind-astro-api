"""Machine and process health for the operator console (§6.5 pkt 5).

**Read straight from `/proc`, no `psutil`.** Three numbers do not justify another
dependency in a service that already lives on a narrow ledge — `mcp` 2.x pins
starlette 1.x, which pins fastapi >= 0.141, and every added package is another
chance for that resolution to break. `/proc` is a stable kernel interface and the
parsing below is a dozen lines.

**Absence is reported, never rounded to zero.** On Windows — which is where this
is developed — there is no `/proc` at all, and until the API is deployed (phase
10) there is no VPS to read either. A dashboard showing `load 0.00` in that
situation is worse than one showing nothing, because zero looks like an answer.
Every reading is therefore either a number or `None` with a reason attached.

The migration thresholds are §2.5's, and they live here rather than in the
frontend so the page and the future alerting (phase 10) read one definition.
"""

from __future__ import annotations

import os
import time
from typing import Any

#: When this process started. Module import happens once per process, at startup.
PROCESS_STARTED = time.time()

#: Load average counts runnable processes on the whole machine, so its limits are
#: per core. §2.5 wrote them for one vCPU; since 29.12.2026 the box has six.
CPU_COUNT = os.cpu_count() or 1

#: §2.5, "Kiedy migrowac z tego VPS-a". Warning is the level at which to start
#: planning; critical is the level at which the plan should already be done.
THRESHOLDS: dict[str, dict[str, Any]] = {
    "load_5": {
        "label": "Load average (5 min)",
        "warning": round(0.7 * CPU_COUNT, 1),
        "critical": round(1.5 * CPU_COUNT, 1),
        "direction": "above",
        "note": "Powyzej 1,5 na rdzen utrzymujacego sie: wiecej vCPU.",
    },
    "ram_available_mb": {
        "label": "RAM dostepny",
        "warning": 500,
        "critical": 300,
        "direction": "below",
        "note": "Ponizej 300 MB: migracja albo wiecej RAM.",
    },
    "swap_total_mb": {
        "label": "Swap",
        "warning": 1,
        "critical": 1,
        "direction": "below",
        "note": "Brak swapu: jeden skok pamieci zabija losowy proces.",
    },
    # Dodany w Fazie 10 razem z sama kolejka. Skan trwa ~1 s, wiec 20 czekajacych
    # to okolo pol minuty zaleglosci - jeszcze do nadrobienia. Powyzej 50 albo
    # worker nie zyje, albo ktos zapetlil wywolania i kolejka juz nie wroci.
    "queue_depth": {
        "label": "Kolejka tranzytow",
        "warning": 20,
        "critical": 50,
        "direction": "above",
        "note": "Skan trwa ~1 s. Glebokosc 50 to ponad minuta zaleglosci albo martwy worker.",
    },
}


def read_system_health() -> dict[str, Any]:
    """Load, memory and machine uptime, or a stated reason for their absence."""
    if not os.path.isdir("/proc"):
        return {
            "available": False,
            "reason": (
                "Brak /proc: ta maszyna nie jest Linuksem. Dane o serwerze "
                "pojawia sie po wdrozeniu API na VPS (Faza 10)."
            ),
        }

    try:
        load_1, load_5, load_15 = os.getloadavg()
        memory = _read_meminfo()
        with open("/proc/uptime", encoding="ascii") as handle:
            uptime = float(handle.read().split()[0])
    except OSError as exc:  # pragma: no cover - unreadable /proc
        return {"available": False, "reason": f"Nie udalo sie odczytac /proc: {exc}"}

    return {
        "available": True,
        "reason": None,
        "load_1": round(load_1, 2),
        "load_5": round(load_5, 2),
        "load_15": round(load_15, 2),
        "cpu_count": os.cpu_count(),
        "uptime_seconds": int(uptime),
        **memory,
    }


def _read_meminfo() -> dict[str, int]:
    """RAM and swap in MB.

    `MemAvailable` rather than `MemFree`: the kernel counts reclaimable cache as
    available, and free memory alone reads alarmingly low on a healthy box.
    """
    values: dict[str, int] = {}
    with open("/proc/meminfo", encoding="ascii") as handle:
        for line in handle:
            name, _, rest = line.partition(":")
            parts = rest.split()
            if parts:
                values[name] = int(parts[0])  # kB

    return {
        "ram_total_mb": values.get("MemTotal", 0) // 1024,
        "ram_available_mb": values.get("MemAvailable", 0) // 1024,
        "swap_total_mb": values.get("SwapTotal", 0) // 1024,
        "swap_free_mb": values.get("SwapFree", 0) // 1024,
    }


def process_uptime_seconds() -> int:
    return int(time.time() - PROCESS_STARTED)
