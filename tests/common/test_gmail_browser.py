"""A native Gmail signature is allowed; unexpected pitch/footer changes are not."""
from types import SimpleNamespace

import pytest

from common.gmail_browser import GmailDrafts, body_matches


class Body:
    def __init__(self, text, signatures=()):
        self.text, self.signatures = text, signatures

    def get_attribute(self, _):
        return self.text

    def find_elements(self, _by, selector):
        if 'gmail_signature' not in selector:
            return []
        return [SimpleNamespace(get_attribute=lambda _, text=text: text) for text in self.signatures]


@pytest.mark.parametrize('text,signatures,expected', [
    ('My résumé is attached.', (), True),
    ('My résumé is attached.\n\nJane Doe\nhttps://jane.dev', ('Jane Doe\nhttps://jane.dev',), True),
    ('My résumé is attached.\n\nJane Doe', (), False),
    ('My résumé is attached.\nBest regards,\nJane Doe', ('Jane Doe',), False),
    ('My résumé is attached.\nJane Doe\nUnexpected extra text', ('Jane Doe',), False),
    ('A changed pitch.\nJane Doe', ('Jane Doe',), False),
    ('Jane Doe', ('Jane Doe',), False),
    ('My résumé is attached.\nJane Doe\nJane Doe', ('Jane Doe',), False),
])
def test_reconcile_only_accepts_exact_pitch_and_native_signature(text, signatures, expected):
    assert body_matches(Body(text, signatures), 'My résumé is attached.') is expected


def test_existing_signed_drafts_still_reconcile_without_rewriting():
    body = 'My résumé is attached.\n\nJane Doe'
    assert body_matches(Body(body), body)


def test_missing_signature_fails_when_verifying_the_complete_new_draft():
    assert not body_matches(Body('My résumé is attached.'), 'My résumé is attached.\n\nJane Doe')


class GmailBody:
    """A compose body as Gmail builds it: the text, then its "-- " prefix and signature in their own elements,
    and, a few seconds after typing stops, Gemini's hint in a non-editable span. Like the browser, it hands
    back only the elements the CSS selector names."""
    PARTS = (("gmail_signature_prefix", "-- "), ("gmail_signature", "Jane Doe\nhttps://jane.dev"))
    HINT = "Tab to improve,Esc to dismiss"

    def __init__(self, text):
        self.text = text

    def get_attribute(self, name):
        return self.text if name == "innerText" else ""

    def find_elements(self, _by, selector):
        classes = {part.strip()[1:] for part in selector.split(",") if part.strip().startswith(".")}
        found = [(kind, text) for kind, text in self.PARTS if kind in classes]
        if '[contenteditable="false"]' in selector and self.HINT in self.text:
            found.append(("hint", self.HINT))
        return [SimpleNamespace(get_attribute=lambda name, kind=kind, text=text:
                                text if name == "innerText" else '<span class="%s">%s</span>' % (kind, text))
                for kind, text in found]

    def send_keys(self, typed):
        self.text = typed + self.text


SIGNED = "\n\n-- \nJane Doe\nhttps://jane.dev"


def test_gmails_signature_prefix_counts_as_the_signature_in_a_saved_draft():
    assert body_matches(GmailBody("My résumé is attached." + SIGNED), "My résumé is attached.")
    assert not body_matches(GmailBody("My résumé is attached.\nBest," + SIGNED), "My résumé is attached.")


def test_a_new_compose_window_with_the_signature_prefix_takes_the_pitch():
    gmail = GmailDrafts(None, "jane@example.com")
    gmail.driver = SimpleNamespace(execute_script=lambda *args: None)
    message = GmailBody(SIGNED)
    expected = gmail.insert_pitch(message, "My résumé is attached.")
    assert message.text.startswith("My résumé is attached.\n\n") and body_matches(message, "My résumé is attached.")
    assert expected == "My résumé is attached.\n\n" + SIGNED


def test_geminis_hint_in_the_body_is_not_read_as_part_of_the_pitch():
    hinted = "My résumé is attached.\nTab to improve,Esc to dismiss" + SIGNED
    assert body_matches(GmailBody(hinted), "My résumé is attached.")
    assert not body_matches(GmailBody("My résumé is attached.\nTab to improve" + SIGNED), "My résumé is attached.")
