"""A row in the menu shows its whole text: long lines wrap and make it taller."""
import pr_reviewer as m
from conftest import NOW, key, load, make_pr

LONG_TITLE = "feat(showcase): add event list accordions to the prematch page, with " + "sticky headers " * 8 + "the end"
WHO = "acme/web · ann · Commented 3d 17h ago"
STATUS = [(" · ", None), ("10/10 resolved", m.GREEN), (" · 12 comments · 159.5 AIC", m.GREEN),
          (" · review dismissed", m.GREEN)]


def row(buttons=("Ready to comment", "Approve")):
    view = m.PRRowView.alloc().initWithFrame_(m.NSMakeRect(0, 0, m.ROW_WIDTH, m.ROW_HEIGHT))
    view.setup(lambda: None, [(title, lambda: None) for title in buttons], lambda: None)
    return view


def needed_height(label):
    width = label.frame().size.width
    return label.cell().cellSizeForBounds_(m.NSMakeRect(0, 0, width, 10000)).height


def test_short_text_keeps_the_one_line_height():
    view = row()
    view.fill("#1 Small fix", "acme/web · ann", [], m.ORANGE)
    assert view.frame().size.height == m.ROW_HEIGHT


def test_long_text_makes_the_row_taller_and_fits_whole():
    view = row()
    view.fill(LONG_TITLE, WHO, STATUS, m.ORANGE)
    for label in (view.title_label, view.detail_label):
        assert label.frame().size.height >= needed_height(label)
    assert view.detail_label.frame().origin.y >= view.title_label.frame().origin.y + view.title_label.frame().size.height
    assert view.frame().size.height >= view.detail_label.frame().origin.y + view.detail_label.frame().size.height
    assert view.frame().size.height > 2 * m.ROW_HEIGHT


def test_row_shrinks_again_when_the_text_gets_short():
    view = row()
    view.fill(LONG_TITLE, WHO, STATUS, m.ORANGE)
    view.fill("#1 Small fix", "acme/web · ann", [], m.ORANGE)
    assert view.frame().size.height == m.ROW_HEIGHT


def test_a_wider_button_rewraps_the_text():
    view = row(buttons=("Review",))
    view.fill(LONG_TITLE, WHO, STATUS, m.ORANGE)
    before = view.frame().size.height
    view.set_button(0, "Ready to comment", m.GREEN)
    assert view.frame().size.height >= before
    assert view.title_label.frame().size.height >= needed_height(view.title_label)


def test_a_wider_menu_gives_the_text_more_room():
    view = row()
    view.fill(LONG_TITLE, WHO, STATUS, m.ORANGE)
    before = view.frame().size.height
    view.setFrameSize_(m.NSMakeSize(2 * m.ROW_WIDTH, before))
    assert view.frame().size.width == 2 * m.ROW_WIDTH
    assert view.frame().size.height < before


def test_status_that_fits_stays_on_the_line():
    view = row(buttons=("Review",))
    view.fill("#1 Small fix", "acme/web · ann", [(" · 1/2 resolved", None)], m.ORANGE)
    assert view.detail_label.stringValue() == "acme/web · ann · 1/2\u00a0resolved"
    assert view.frame().size.height == m.ROW_HEIGHT


def test_status_that_does_not_fit_gets_its_own_line():
    view = row()
    view.fill("#1 Small fix", WHO, STATUS, m.ORANGE)
    who, status = view.detail_label.stringValue().split("\n")
    assert who == m.unbroken(WHO)
    assert status.startswith("10/10\u00a0resolved · ")
    assert view.frame().size.height > m.ROW_HEIGHT


def test_status_goes_back_on_the_line_when_there_is_room():
    view = row()
    view.fill("#1 Small fix", WHO, STATUS, m.ORANGE)
    view.setFrameSize_(m.NSMakeSize(2 * m.ROW_WIDTH, view.frame().size.height))
    assert "\n" not in view.detail_label.stringValue()


def test_hovering_keeps_the_status_on_its_own_line():
    view = row()
    view.fill("#1 Small fix", WHO, STATUS, m.ORANGE)
    view._set_hover(True)
    assert "\n" in view.detail_label.stringValue()


def test_who_without_a_status_just_wraps():
    view = row()
    view.fill("#1 Small fix", WHO + " · " + "and a good deal more · " * 6 + "the end", [], m.ORANGE)
    assert "\n" not in view.detail_label.stringValue()
    assert view.detail_label.frame().size.height >= needed_height(view.detail_label)


def test_items_wrap_whole():
    assert m.unbroken(" · 10/10 resolved · 3 comments") == " · 10/10\u00a0resolved · 3\u00a0comments"


def test_fill_row_splits_who_from_the_status(app):
    pr = make_pr(7, review="COMMENTED", threads=(1, 2))
    load(app, pr)
    view = row(buttons=("Review",))
    app._fill_row(view, key(7), app._tracked()[key(7)], True, NOW)
    assert view.who.startswith("acme/web · ann · ") and view.who.endswith(" ago")
    assert view.status == [(" · ", None), ("1/2 resolved", None)]


def test_fill_row_keeps_the_whole_title(app):
    pr = make_pr(7)
    pr["title"] = LONG_TITLE
    load(app, pr)
    view = row(buttons=("Review", "Ignore"))
    app._fill_row(view, key(7), app._tracked()[key(7)], False, NOW)
    assert view.title_label.stringValue() == f"#7 {LONG_TITLE}"
