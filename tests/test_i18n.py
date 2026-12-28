import pytest
from babel.messages.pofile import read_po

from ticket.domain import Color, Msg, Priority, Role, Status
from ticket.i18n import LOCALE_DIR, label, negotiate, translate, use_locale


@pytest.mark.parametrize(
    "header,expected",
    [
        ("de-CH,de;q=0.9,en;q=0.8", "de"),
        ("fr-CH, de;q=0.5", "de"),
        ("en-US,de;q=0.9", "en"),
        ("de;q=0.1,en;q=0.9", "en"),
        ("de;q=0", "en"),
        ("de;q=x", "en"),
        ("*", "en"),
        ("", "en"),
    ],
)
def test_negotiate(header, expected):
    assert negotiate(header) == expected


def test_catalogs_complete():
    catalogs = sorted(LOCALE_DIR.glob("*/LC_MESSAGES/messages.po"))
    assert catalogs
    for path in catalogs:
        with path.open("rb") as f:
            catalog = read_po(f)
        for msg in catalog:
            if msg.id:
                strings = msg.string if isinstance(msg.string, tuple) else (msg.string,)
                assert all(strings) and not msg.fuzzy, f"{path}: {msg.id!r}"


@pytest.mark.parametrize("value", [*Status, *Priority, *Color, *Role], ids=repr)
def test_every_enum_value_has_a_german_label(value):
    with use_locale("en"):
        english = label(value)
    assert english and "_" not in english
    with use_locale("de"):
        german = label(value)
    assert german != english or value in {"orange", "pink", "indigo", "admin"}


def test_error_message_keeps_values_when_translated():
    msg = Msg("at most %(max)s characters allowed", max=200)
    assert msg == "at most 200 characters allowed"
    with use_locale("de"):
        assert translate(msg) == "höchstens 200 Zeichen erlaubt"
        assert translate("not in any catalog: 100%") == "not in any catalog: 100%"
