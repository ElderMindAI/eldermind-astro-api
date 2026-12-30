# Changelog

Changes that move a number or the shape of a response. The engine version is
returned in the `X-Engine-Version` header and in `meta.engine_version`; the
full calculation history lives in `eldermind_core/__init__.py`.

> **All of 1.2.0–1.4.4 reached production together on 2026-12-30.** The service
> went from 1.1.0 straight to 1.4.4, so if you cache results, drop everything
> you stored under 1.1.0. 1.3.0 was never released.

## Engine 1.4.2–1.4.4 — Matrix diagonals, two arcana names, Dasha dates (2026-12-29)

**Changed values — `matrix.octagram`, the four diagonal rays (1.4.2).**
`in1` and `in2` of `top_left`, `top_right`, `bottom_right` and `bottom_left` are
counted from the ancestral center (the reduced sum of the four diagonal
vertices) instead of `center`, as the author of the method does. They move for
89.5% of birth dates. Example, 1984-03-17, `top_left`: `in1` 10, `in2` 8 (they
were 7 and 5). Vertices, straight rays, `lines`, `heart_points`, `love_money`,
`destinies`, `chakras` and `age_ring` keep their numbers.

**New field — `matrix.ancestral_center`** (1.4.2, standard and up):
`{value, name}`.

**Changed names — arcana 8 and 11 (1.4.3).** 8 is `Sprawiedliwość` (Justice)
and 11 is `Siła` (Strength), as in the sources of the method; they were the
other way round. No number moves. Every field with an arcana name follows:
`core_names`, `personal_destiny_40_name`, `timeline.decades[].arcana_name`,
`octagram`, `destinies`, `age_ring`, `current_point`, `next_point`. If you match
on the name, match on the number instead.

**Changed values — Vimshottari dates (1.4.4).** Periods are counted from the
moment of birth and turned into dates once, on the calendar of the birth place.
Each period used to be added to the date of the one before, in UT, which lost a
part of a day at every step. Nearly all dates move later: ends of Mahadashas by
up to 5 days, starts of Antardashas by up to 10; a few come a day or two
earlier. This applies to `vimshottari_dasha.current` and `.timeline`, and at
`detail=summary` to `current_mahadasha` and `current_antardasha`. Example,
1984-03-17 09:20 Warsaw, on 2026-12-29: Antardasha Saturn 2024-11-05 –
2027-05-19 (it was 2024-11-03 – 2027-05-17).
- `current.antardashas` is no longer empty in the last 3–5 days of a Mahadasha.
- The periods under way at birth start on the birth date, in `current` too.
- A `reference_date` before the birth is read as the day of birth.
- Lords, their order and `balance_at_birth` are unchanged.

## Engine 1.4.1 — Nadi of two nakshatras (2026-12-28)

**Changed values — `avakahada_chakra.nadi`** (`/v1/vedic/chart`,
`get_vedic_chart`, the Vedic part of `/v1/profile/complete`; `nadi` at
`detail=summary`). Purva Bhadrapada is `Vata` (it was `Pitta`) and Uttara
Bhadrapada is `Pitta` (it was `Kapha`): nine nakshatras to each nadi, as the
classical tables have it. Moves only for a Moon in one of these two, about 7%
of birth moments. Gana, yoni, varna and the other 25 nakshatras are unchanged.

## Engine 1.4.0 — BaZi from true solar time (2026-12-28)

**Changed values — `bazi.day_pillar` and `bazi.hour_pillar`**
(`/v1/bazi/chart`, `get_bazi`, the BaZi part of `/v1/profile/complete`). Both
follow the true solar time of the birth place (UT, longitude, equation of time),
the day changing at 23:00 of that time. They used to follow the wall clock,
summer time included. For births in Poland the hour pillar moves for 23% of
moments and the day pillar, so the Day Master, for 2%. With them move the Ten
Gods, the element count, the strength of the Day Master and the Useful God.
Example, 1988-06-21 09:20 Kraków: solar time 08:38, hour pillar 甲辰 (it was
乙巳). The year and month pillars and the direction, starting age and pillars of
Da Yun do not move.

**New field — `bazi.pillar_time`** (all detail levels, `summary` included):
`{kind, datetime}`, the time the two pillars were read from. `kind` is
`true_solar` for every request to this API, because a subject always has a
place; `standard` and `clock` exist in the engine for callers without one.

## Engine 1.2.0–1.2.1 — Matrix destinies and chakras (2026-12-27)

**New fields** in `matrix` (standard and up). No existing number moves.

| Field | What it is |
|---|---|
| `destinies` | `{sky, earth, personal, male, female, social, spiritual, planetary}`, each `{value, name}`. |
| `chakras` | The seven-row table: `rows`, each `{key, sky, earth, sum}`, and `total`, one per column. |

1.2.1 (2026-12-28) changes only the yearly calendar product of eldermind.io, a
part of the engine this API does not expose. Nothing here moves, and
`/v1/transits/windows` is unchanged.

## Engine 1.1.0 — Matrix of Destiny (2026-11-27)

**New fields** in `matrix` (`/v1/matrix/destiny`, `get_matrix_of_destiny`, and
the matrix part of `/v1/profile/complete`):

| Field | Detail level | What it is |
|---|---|---|
| `current_point`, `next_point` | summary and up | The age-ring point in force on the reference date and the one after it, each with `age`, `label`, `arcana`, `name`, `start_date`. |
| `octagram` | standard and up | All 8 vertices (`left`, `top_left`, `top`, `top_right`, `right`, `bottom_right`, `bottom`, `bottom_left`), each `{value, name, in1, in2}`, plus `center`. |
| `heart_points` | standard and up | `{left, top}`. |
| `love_money` | standard and up | `{love, mid, money}` — the line from `in2` of the bottom ray to `in2` of the right ray. |
| `age_exact` | standard and up | Age in years on the reference date, two decimals. |
| `age_ring` | full | 64 points from birth to 78.75, one every 1.25 years, with `level` (0 vertex … 3 the 1.25-year point) and `calendar_year`. |

**Changed values — `timeline.decades`.** Same keys (`20` … `60`), new values:
each decade is now the octagram vertex the age ring reaches at that age
(20 top, 30 top-right, 40 right, 50 bottom-right, 60 bottom). Up to 1.0.8 the
decades were mapped right / bottom / left / center / top, which matches no
standard chart. Expect a different `arcana_number` for almost every decade.

**Deprecated — `lines.relationship`.** Unchanged, kept for compatibility, but
it summed the wrong points. Use `love_money`. Listed in `matrix.deprecated`.

**Changed values — draconic `degree_in_sign`** (2026-11-28, still 1.1.0,
before any deploy; `/v1/draconic/chart`, `get_draconic_chart`, the draconic
part of `/v1/profile/complete`, `/v1/tools/positions` with `zodiac=draconic`).
The whole degree is now truncated, not rounded: 29°40′ Capricorn is
`Capricorn 29` (it was `Capricorn 0` — the start of the sign the point is
leaving) and 8°40′ is `8` (it was `9`). Every point between x°30′ and x°59′
moves one degree down; `sign` and `draconic_longitude` are unchanged.
At `detail=summary` the draconic `sun` and `moon` now show the real position
in the sign, from `draconic_longitude`, truncated to hundredths
(`Capricorn 29.67°`); they used to print the whole degree as `29.00°`.

**Changed values — Gene Keys EQ and Core/Vocation** (2026-11-28, still 1.1.0,
before any deploy; `/v1/gene-keys/profile`, `get_gene_keys`, the Gene Keys part of
`/v1/profile/complete`). EQ now comes from the Personality (natal) Mars and
Core Wound/Vocation from the Design (pre-natal) Mars, as the Gene Keys FAQ
lists them; the two sources were swapped. For everyone whose two Mars differ,
EQ and Core/Vocation exchange their `key.line`. The other nine spheres are
unchanged.
