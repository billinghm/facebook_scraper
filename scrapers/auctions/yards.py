"""Where Australian auction yards (and the suburbs around them) are.

Local categories admit auction lots by distance from the category's anchor, not
by the Facebook place labels they learn (see matcher.match_categories), so a lot
needs coordinates. Adapters supply them when the site does; when it does not,
ingest falls back to :func:`locate`, which finds a known yard or suburb name in
the lot's location text.

Coordinates are suburb centroids to ~1 km, which is plenty against a 75 km
radius. The list is deliberately the places auctions actually happen: the
big-name yards in every capital, plus the QLD regional centres. A name that is
not here simply yields None, and a lot with no coordinates is never admitted to
a geo-gated category: an unknown yard fails closed, never open.

Keys are lowercase names; the value is (lat, lng, state).
"""
from __future__ import annotations

import re

YARDS: dict[str, tuple[float, float, str]] = {
    # ── Queensland ───────────────────────────────────────────────────────────
    "eagle farm":      (-27.4372, 153.0795, "QLD"),
    "pinkenba":        (-27.4300, 153.1180, "QLD"),
    "yatala":          (-27.7330, 153.2330, "QLD"),
    "brendale":        (-27.3170, 152.9910, "QLD"),
    "rocklea":         (-27.5420, 153.0000, "QLD"),
    "archerfield":     (-27.5700, 153.0100, "QLD"),
    "acacia ridge":    (-27.5850, 153.0200, "QLD"),
    "wacol":           (-27.5970, 152.9310, "QLD"),
    "darra":           (-27.5600, 152.9500, "QLD"),
    "narangba":        (-27.2000, 152.9600, "QLD"),
    "northgate":       (-27.3920, 153.0620, "QLD"),
    "geebung":         (-27.3720, 153.0510, "QLD"),
    "capalaba":        (-27.5200, 153.1900, "QLD"),
    "slacks creek":    (-27.6550, 153.1400, "QLD"),
    "springwood":      (-27.6100, 153.1300, "QLD"),
    "brisbane":        (-27.4698, 153.0251, "QLD"),
    "ipswich":         (-27.6140, 152.7610, "QLD"),
    "gold coast":      (-28.0167, 153.4000, "QLD"),
    "southport":       (-27.9670, 153.4080, "QLD"),
    "sunshine coast":  (-26.6500, 153.0700, "QLD"),
    "caboolture":      (-27.0850, 152.9510, "QLD"),
    "toowoomba":       (-27.5598, 151.9507, "QLD"),
    "gympie":          (-26.1900, 152.6650, "QLD"),
    "bundaberg":       (-24.8661, 152.3489, "QLD"),
    "gladstone":       (-23.8427, 151.2555, "QLD"),
    "rockhampton":     (-23.3780, 150.5069, "QLD"),
    "mackay":          (-21.1411, 149.1861, "QLD"),
    "townsville":      (-19.2590, 146.8169, "QLD"),
    "garbutt":         (-19.2680, 146.7780, "QLD"),
    "cairns":          (-16.9186, 145.7781, "QLD"),
    "portsmith":       (-16.9450, 145.7600, "QLD"),
    "mount isa":       (-20.7256, 139.4927, "QLD"),
    # ── New South Wales ──────────────────────────────────────────────────────
    "sydney":          (-33.8688, 151.2093, "NSW"),
    "smithfield":      (-33.8500, 150.9400, "NSW"),
    "wetherill park":  (-33.8400, 150.9040, "NSW"),
    "eastern creek":   (-33.8010, 150.8590, "NSW"),
    "silverwater":     (-33.8400, 151.0500, "NSW"),
    "minto":           (-34.0300, 150.8500, "NSW"),
    "moorebank":       (-33.9400, 150.9500, "NSW"),
    "prestons":        (-33.9400, 150.8700, "NSW"),
    "villawood":       (-33.8800, 150.9770, "NSW"),
    "yennora":         (-33.8650, 150.9700, "NSW"),
    "blacktown":       (-33.7710, 150.9060, "NSW"),
    "penrith":         (-33.7510, 150.6940, "NSW"),
    "wollongong":      (-34.4278, 150.8931, "NSW"),
    "newcastle":       (-32.9283, 151.7817, "NSW"),
    "hexham":          (-32.8300, 151.6900, "NSW"),
    "tweed heads":     (-28.1770, 153.5400, "NSW"),
    "coffs harbour":   (-30.2963, 153.1135, "NSW"),
    "wagga wagga":     (-35.1082, 147.3598, "NSW"),
    "dubbo":           (-32.2569, 148.6011, "NSW"),
    # ── Victoria ─────────────────────────────────────────────────────────────
    "melbourne":       (-37.8136, 144.9631, "VIC"),
    "laverton":        (-37.8600, 144.7700, "VIC"),
    "derrimut":        (-37.7800, 144.7700, "VIC"),
    "truganina":       (-37.8200, 144.7300, "VIC"),
    "tullamarine":     (-37.7000, 144.8800, "VIC"),
    "campbellfield":   (-37.6550, 144.9500, "VIC"),
    "epping":          (-37.6500, 145.0200, "VIC"),
    "dandenong":       (-37.9870, 145.2150, "VIC"),
    "clayton":         (-37.9250, 145.1200, "VIC"),
    "sunshine":        (-37.7880, 144.8320, "VIC"),
    "geelong":         (-38.1499, 144.3617, "VIC"),
    "ballarat":        (-37.5622, 143.8503, "VIC"),
    "bendigo":         (-36.7570, 144.2794, "VIC"),
    # ── South Australia ──────────────────────────────────────────────────────
    "adelaide":        (-34.9285, 138.6007, "SA"),
    "regency park":    (-34.8700, 138.5700, "SA"),
    "wingfield":       (-34.8450, 138.5700, "SA"),
    "dry creek":       (-34.8200, 138.5900, "SA"),
    "pooraka":         (-34.8300, 138.6400, "SA"),
    "gepps cross":     (-34.8500, 138.5900, "SA"),
    # ── Western Australia ────────────────────────────────────────────────────
    "perth":           (-31.9505, 115.8605, "WA"),
    "welshpool":       (-31.9900, 115.9500, "WA"),
    "kewdale":         (-31.9800, 115.9500, "WA"),
    "canning vale":    (-32.0600, 115.9200, "WA"),
    "malaga":          (-31.8500, 115.9000, "WA"),
    "osborne park":    (-31.9000, 115.8100, "WA"),
    "bibra lake":      (-32.0900, 115.8200, "WA"),
    "rockingham":      (-32.2800, 115.7300, "WA"),
    # ── Tasmania ─────────────────────────────────────────────────────────────
    "hobart":          (-42.8821, 147.3272, "TAS"),
    "derwent park":    (-42.8400, 147.2800, "TAS"),
    "launceston":      (-41.4332, 147.1441, "TAS"),
    # ── Northern Territory ───────────────────────────────────────────────────
    "darwin":          (-12.4634, 130.8456, "NT"),
    "winnellie":       (-12.4300, 130.8800, "NT"),
    "alice springs":   (-23.6980, 133.8807, "NT"),
    # ── ACT ──────────────────────────────────────────────────────────────────
    "fyshwick":        (-35.3350, 149.1650, "ACT"),
    "hume":            (-35.3900, 149.1600, "ACT"),
    "canberra":        (-35.2809, 149.1300, "ACT"),
}

_NON_WORD = re.compile(r"[^a-z0-9]+")


def _norm(text: str | None) -> str:
    return " " + _NON_WORD.sub(" ", (text or "").lower()).strip() + " "


def locate(text: str | None, state: str | None = None) -> tuple[float, float] | None:
    """Coordinates of the known yard/suburb named in ``text``, or None.

    ``text`` is free text such as "Eagle Farm, QLD" or "Pickles Brisbane
    (Pinkenba)". The longest matching name wins ("gold coast" over a stray
    "coast"), and when ``state`` is given a name known only in a different
    state is ignored, so "Sunshine, QLD" is not placed in Melbourne.
    """
    hay = _norm(text)
    if not hay.strip():
        return None
    want = (state or "").strip().upper() or None
    best = None
    for name, (lat, lng, st) in YARDS.items():
        if want and st != want:
            continue
        if f" {name} " in hay and (best is None or len(name) > len(best[0])):
            best = (name, lat, lng)
    return (best[1], best[2]) if best else None


def nearest_state(lat: float, lng: float) -> str | None:
    """State of the known yard closest to a point. How a local category's
    anchor (a bare lat/lng with no state column) becomes an auction state
    filter: Brisbane's nearest known place is in QLD."""
    if lat is None or lng is None:
        return None
    best = None
    for _name, (ylat, ylng, st) in YARDS.items():
        d = (ylat - lat) ** 2 + ((ylng - lng) * 0.85) ** 2   # crude, but only ranks
        if best is None or d < best[0]:
            best = (d, st)
    return best[1] if best else None
