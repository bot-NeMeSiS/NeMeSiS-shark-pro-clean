"""Pure, bounded return destinations for public match-list navigation."""
from __future__ import annotations
import hashlib
import re
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

ROUTES = {
    **dict.fromkeys(('/', '/app', '/mi-app', '/inicio', '/panel-cliente', '/smart-home'), 'Volver a Inicio'),
    **dict.fromkeys(('/calendario', '/calendario-global', '/partidos/calendario'), 'Volver al Calendario'),
    **dict.fromkeys(('/live', '/directo', '/live-center', '/en-directo'), 'Volver a Directo'),
    **dict.fromkeys(('/today', '/sports', '/sports-hub', '/match-hub', '/partidos-hoy'), 'Volver a Hoy'),
    '/resultados': 'Volver a Resultados',
    **dict.fromkeys(('/historico', '/track-record', '/seguimiento', '/rendimiento-picks'), 'Volver a Resultados'),
}
FILTER_LIMITS = {'lane': 32, 'f': 32, 'filter': 32, 'date': 10, 'q': 90,
    'league': 80, 'team': 80, 'country': 60, 'status': 40, 'sort': 40,
    'with_pick': 5, 'tab': 32, 'sport': 40, 'competition': 160, 'season': 12, 'page': 6}
ANCHOR = re.compile(r'match-return-[a-f0-9]{16}(?:-[1-9][0-9]{0,2})?\Z')
RECOVERY_ROUTES = {**ROUTES, '/calendar': 'Volver al Calendario',
    '/picks': 'Volver a Pronósticos', '/shark': 'Volver a SHARK',
    '/combinadas': 'Volver a Combinadas', '/oportunidades': 'Volver al Mercado'}
RECOVERY_FILTER_LIMITS = {**FILTER_LIMITS, 'day': 10, 'q': 100}


def return_destination(value):
    """Only known public lists and their non-sensitive display filters survive.

    No redirect is performed. Never retain refresh, auth, payment, arbitrary
    nested URLs or an unrestricted fragment from a copied or crafted link.
    """
    return _destination(value, ROUTES, FILTER_LIMITS)


def refresh_recovery_destination(value):
    """GET-only public list retry; no auth, refresh action or POST selection."""
    return _destination(value, RECOVERY_ROUTES, RECOVERY_FILTER_LIMITS)


def _destination(value, routes, filter_limits):
    if not isinstance(value, str) or not value or len(value) > 2048:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in value) or '\\' in value:
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme or parsed.netloc or parsed.path not in routes:
            return None
        pairs = parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=24)
    except ValueError:
        return None
    selected = {}
    for key, item in pairs:
        if key not in filter_limits or key in selected:
            continue
        if len(item) > filter_limits[key] or any(ord(char) < 32 or ord(char) == 127 for char in item):
            return None
        selected[key] = item
    query = urlencode(selected)
    if len(parsed.path) + len(query) > 1024:
        return None
    anchor = parsed.fragment if ANCHOR.fullmatch(parsed.fragment) else ''
    href = parsed.path + ('?' + query if query else '') + ('#' + anchor if anchor else '')
    return {'href': href, 'label': routes[parsed.path]}


def match_link(match_id, origin, occurrence=1, *, position=True):
    """Server-rendered link; its explicit return path also works without JS."""
    identity = str(match_id or '')
    href = '/match/' + quote(identity, safe='')
    target = return_destination(origin)
    if not identity or len(identity) > 160 or target is None:
        return {'href': href, 'anchor': None}
    if not position or type(occurrence) is not int or not 1 <= occurrence <= 999:
        return {'href': href + '?' + urlencode({'return_to': target['href'].split('#', 1)[0]}), 'anchor': None}
    anchor = 'match-return-' + hashlib.sha256(identity.encode('utf-8')).hexdigest()[:16]
    if occurrence > 1:
        anchor += '-' + str(occurrence)
    # Ignore any incoming list fragment: this link owns its own card anchor.
    origin_href = target['href'].split('#', 1)[0] + '#' + anchor
    return {'href': href + '?' + urlencode({'return_to': origin_href}), 'anchor': anchor}
