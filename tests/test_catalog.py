import threading

import pytest
from sqlalchemy import func, select

from ticket.db.models import Tag
from ticket.domain import Color, ConflictError, NotFound, PermissionDenied, ValidationFailed
from ticket.services.catalog import (
    create_category,
    delete_category,
    delete_tag,
    get_or_create_tags,
    list_categories,
    list_tags,
    rename_tag,
    suggest_color,
    tag_usage,
    update_category,
)
from ticket.services.tickets import create_ticket, get_ticket


def test_color_suggestion_avoids_priority_colors(db, admin):
    picked = [create_category(db, admin, f"c{i}").color for i in range(9)]
    assert len(set(picked)) == 9
    assert not {"red", "orange", "blue"} & set(picked)


def test_color_suggestion_uses_priority_colors_last_then_repeats(db, admin):
    picked = [create_category(db, admin, f"c{i}").color for i in range(12)]
    assert set(picked[9:]) == {"red", "orange", "blue"}
    assert suggest_color(db) == "purple"


def test_deleted_category_frees_its_color(db, admin):
    first = create_category(db, admin, "a")
    create_category(db, admin, "b")
    delete_category(db, admin, first.id)
    assert suggest_color(db) == first.color


def test_color_can_be_chosen_and_changed(db, admin):
    c = create_category(db, admin, "Hardware", "red")
    assert c.color == Color.red
    update_category(db, admin, c.id, color="lime")
    assert (c.name, c.color) == ("Hardware", Color.lime)
    update_category(db, admin, c.id, name="Devices")
    assert (c.name, c.color) == ("Devices", Color.lime)


def test_unknown_color_rejected(db, admin):
    with pytest.raises(ValidationFailed):
        create_category(db, admin, "Hardware", "#ff0000")


@pytest.mark.parametrize("name", ["", "  \n ", "x" * 101])
def test_bad_names_rejected(db, admin, name):
    with pytest.raises(ValidationFailed):
        create_category(db, admin, name)
    with pytest.raises(ValidationFailed):
        get_or_create_tags(db, [name])


def test_duplicate_category_is_a_conflict(db, admin):
    create_category(db, admin, "Hardware")
    with pytest.raises(ConflictError):
        create_category(db, admin, " hardware ")
    assert len(list_categories(db)) == 1


def test_category_in_use_cannot_be_deleted(db, admin):
    c = create_category(db, admin, "Hardware")
    create_ticket(db, admin, {"title": "t", "category_id": c.id})
    with pytest.raises(ConflictError, match="1"):
        delete_category(db, admin, c.id)


def test_member_cannot_manage_catalog(db, admin, ben):
    c = create_category(db, admin, "Hardware")
    [tag] = get_or_create_tags(db, ["printer"])
    for call in (
        lambda: create_category(db, ben, "x"),
        lambda: update_category(db, ben, c.id, name="x"),
        lambda: delete_category(db, ben, c.id),
        lambda: rename_tag(db, ben, tag.id, "x"),
        lambda: delete_tag(db, ben, tag.id),
    ):
        with pytest.raises(PermissionDenied):
            call()


def test_unknown_ids(db, admin):
    for call in (
        lambda: update_category(db, admin, 99, name="x"),
        lambda: delete_category(db, admin, 99),
        lambda: rename_tag(db, admin, 99, "x"),
        lambda: delete_tag(db, admin, 99),
    ):
        with pytest.raises(NotFound):
            call()


def test_tags_are_reused_ignoring_case(db):
    [a] = get_or_create_tags(db, ["Printer"])
    assert get_or_create_tags(db, ["printer", " PRINTER "]) == [a]


def test_rename_and_delete_tag(db, admin):
    t = create_ticket(db, admin, {"title": "t", "tags": ["a", "b"]})
    a, b = list_tags(db)
    assert tag_usage(db, a.id) == 1
    rename_tag(db, admin, a.id, "z")
    with pytest.raises(ConflictError):
        rename_tag(db, admin, a.id, "b")
    delete_tag(db, admin, b.id)
    db.commit()
    db.expire_all()
    assert [x.name for x in get_ticket(db, t.id).tags] == ["z"]


# the second pair used to deadlock: both must take the names in the same order
@pytest.mark.parametrize("names", [(["printer"], ["printer"]), (["B", "a"], ["A", "b"])])
def test_same_new_tags_from_two_sessions(factory, names):
    barrier = threading.Barrier(2)
    results: list[object] = []

    def work(wanted: list[str]) -> None:
        try:
            with factory() as s:
                s.scalars(select(Tag)).all()  # both see the tag missing
                barrier.wait(timeout=5)
                ids = frozenset(t.id for t in get_or_create_tags(s, wanted))
                s.commit()
                results.append(ids)
        except Exception as e:
            results.append(e)

    threads = [threading.Thread(target=work, args=(n,)) for n in names]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 2 and len(set(results)) == 1, results
    with factory() as s:
        assert s.scalar(select(func.count()).select_from(Tag)) == len(names[0])
