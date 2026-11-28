"""Observe native match identity independently of optional list-return context."""
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, urlsplit


def match_selector(identity):
    path = '/match/' + quote(str(identity), safe='')
    return ':is(a[href="' + path + '"],a[href^="' + path + '?return_to="]:not([href*="#"]))'


def is_match_href(href, identity, *, fragment=''):
    if not isinstance(href, str):
        return False
    parsed = urlsplit(href)
    if parsed.scheme or parsed.netloc or parsed.path != '/match/' + quote(str(identity), safe='') or parsed.fragment != fragment:
        return False
    if not parsed.query:
        return True
    query = parse_qs(parsed.query, keep_blank_values=True)
    if set(query) != {'return_to'} or len(query['return_to']) != 1:
        return False
    target = urlsplit(query['return_to'][0])
    return not target.scheme and not target.netloc and target.path.startswith('/') and not target.path.startswith('/admin')


def is_match_url(url, identity, origin):
    actual, expected = urlsplit(url), urlsplit(origin)
    return (actual.scheme, actual.netloc) == (expected.scheme, expected.netloc) and is_match_href(actual._replace(scheme='', netloc='').geturl(), identity)


def match_hrefs(markup, identity, *, fragment=''):
    found = []
    class Links(HTMLParser):
        def handle_starttag(self, tag, attrs):
            href = dict(attrs).get('href')
            if tag == 'a' and is_match_href(href, identity, fragment=fragment):
                found.append(href)
    Links().feed(markup)
    return found
