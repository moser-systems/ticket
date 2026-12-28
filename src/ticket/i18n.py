"""Web UI translations (gettext catalogs in locale/<lang>/LC_MESSAGES/messages.mo).

The locale is picked per request (LocaleMiddleware): the "ticket-lang" cookie set by the navbar
language switcher if it names an available locale, else Accept-Language. It is kept in a context
variable that gettext()/ngettext() and the Jinja i18n extension read; emails set it with
use_locale(). API/MCP responses and log messages stay untranslated.
"""

import gettext as _gettext
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache
from pathlib import Path

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import cookie_parser
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ticket.domain import Color, Msg, Priority, Role, Status

LOCALE_DIR = Path(__file__).parent / "locale"
DEFAULT_LOCALE = "en"
COOKIE = "ticket-lang"
# switcher labels: each language in its own name
NATIVE_NAMES = {"en": "English", "de": "Deutsch"}
_locale: ContextVar[str] = ContextVar("locale", default=DEFAULT_LOCALE)


@cache
def get_translations(locale: str) -> _gettext.NullTranslations:
    try:
        with open(LOCALE_DIR / locale / "LC_MESSAGES" / "messages.mo", "rb") as f:
            return _gettext.GNUTranslations(f)
    except OSError:
        return _gettext.NullTranslations()


@cache
def available_locales() -> list[str]:
    found = {p.parents[1].name for p in LOCALE_DIR.glob("*/LC_MESSAGES/messages.mo")}
    return sorted(found | {DEFAULT_LOCALE})


def languages() -> dict[str, str]:
    """Available locales with their native names, for the language switcher."""
    return {loc: NATIVE_NAMES.get(loc, loc) for loc in available_locales()}


def negotiate(accept_language: str) -> str:
    """Best available locale for an Accept-Language header, honouring q-values. A tag matches a
    locale exactly or by language (de-CH -> de)."""
    prefs = []
    for i, part in enumerate(accept_language.split(",")):
        tag, *params = (x.strip() for x in part.split(";"))
        q = next((p[2:] for p in params if p.startswith("q=")), "1")
        try:
            weight = float(q)
        except ValueError:
            continue
        if tag and tag != "*" and weight > 0:
            prefs.append((-weight, i, tag.replace("-", "_").lower()))
    exact = {loc.lower(): loc for loc in available_locales()}
    by_lang = {loc.split("_")[0].lower(): loc for loc in available_locales()}
    for _, _, tag in sorted(prefs):
        if found := exact.get(tag) or by_lang.get(tag.split("_")[0]):
            return found
    return DEFAULT_LOCALE


def request_locale(headers: Headers) -> str:
    """Valid ticket-lang cookie, else Accept-Language."""
    chosen = cookie_parser(headers.get("cookie", "")).get(COOKIE)
    if chosen is not None and chosen in available_locales():
        return chosen
    return negotiate(headers.get("accept-language", ""))


def current_locale() -> str:
    return _locale.get()


def html_lang() -> str:
    return _locale.get().replace("_", "-")


def gettext(message: str) -> str:
    return get_translations(_locale.get()).gettext(message)


def ngettext(singular: str, plural: str, n: int) -> str:
    return get_translations(_locale.get()).ngettext(singular, plural, n)


@contextmanager
def use_locale(locale: str) -> Iterator[None]:
    token = _locale.set(locale if locale in available_locales() else DEFAULT_LOCALE)
    try:
        yield
    finally:
        _locale.reset(token)


def translate(message: str) -> str:
    """Translates an error message, including the values of a Msg."""
    if isinstance(message, Msg):
        text = gettext(message.template)
        return text % message.params if message.params else text
    return gettext(message) if message else message  # gettext("") returns the catalog header


def label(value: Status | Priority | Role | Color) -> str:
    """Display name of an enum value."""
    return {
        Status.new: gettext("New"),
        Status.in_progress: gettext("In progress"),
        Status.waiting_for_response: gettext("Waiting for response"),
        Status.planned: gettext("Planned"),
        Status.closed: gettext("Closed"),
        Priority.urgent: gettext("Urgent"),
        Priority.high: gettext("High"),
        Priority.medium: gettext("Medium"),
        Priority.low: gettext("Low"),
        Role.member: gettext("Member"),
        Role.admin: gettext("Admin"),
        Color.purple: gettext("Purple"),
        Color.teal: gettext("Teal"),
        Color.pink: gettext("Pink"),
        Color.green: gettext("Green"),
        Color.indigo: gettext("Indigo"),
        Color.yellow: gettext("Yellow"),
        Color.cyan: gettext("Cyan"),
        Color.lime: gettext("Lime"),
        Color.azure: gettext("Azure"),
        Color.blue: gettext("Blue"),
        Color.orange: gettext("Orange"),
        Color.red: gettext("Red"),
    }[value]


class LocaleMiddleware:
    """Sets the request locale (see request_locale) for everything handling the request."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        token = _locale.set(request_locale(Headers(scope=scope)))

        async def send_vary(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).add_vary_header("Accept-Language")
                MutableHeaders(scope=message).add_vary_header("Cookie")
            await send(message)

        try:
            await self.app(scope, receive, send_vary)
        finally:
            _locale.reset(token)


def N_(message: str) -> str:
    """Marks a string for extraction only; translated later with gettext()."""
    return message
