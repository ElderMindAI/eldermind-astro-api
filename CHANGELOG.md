# Changelog

Changes that move a number or the shape of a response. The engine version is
returned in the `X-Engine-Version` header and in `meta.engine_version`; the
full calculation history lives in `eldermind_core/__init__.py`.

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
