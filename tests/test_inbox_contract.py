"""WitUS Inbox's schema at this app's edge (witus plan 46, 2026-12-09).

Inbox refuses a whole submission (400, `{"ok":false}`) when one field breaks its schema, and its
email rule (zod 4's `z.string().email().max(255)`) is stricter than Django's `EmailField`. These
tests hold the app to Inbox's rule: the email pattern equal to zod's own source, the answers
taken from Inbox's zod; both forms refusing an address Inbox would refuse; one shaping step
that trims, leaves out a blank or unacceptable field and caps lengths; a 4xx kept as refused
and not retried every night; and a refusal logged with its form type and status only.
"""

import json
import logging

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from invest_witus_site.accounts.models import WitusIdentity
from invest_witus_site.pages.models import WaitlistEntry
from invest_witus_site.reports.delivery import Outcome, deliver, send_unsent
from invest_witus_site.reports.forms import EMAIL_INBOX_MESSAGE
from invest_witus_site.reports.inbox import INBOX_EMAIL, Submission, inbox_accepts_email
from invest_witus_site.reports.models import InboxStatus, Report, WaitlistMirror
from tests.test_ch13 import FakeInbox, a_report, fake, owner, write_report

__all__ = ["fake", "owner"]  # fixtures, imported so pytest finds them here

# zod 4.3.6's `regexes.email.source`, copied from witus-inbox's node_modules
# (`zod/v4/core/regexes.js`) on 2026-12-09; its flags are empty. Inbox's package-lock pins 4.3.6.
ZOD_EMAIL_SOURCE = (
    r"^(?!\.)(?!.*\.\.)([A-Za-z0-9_'+\-\.]*)[A-Za-z0-9_+-]"
    r"@([A-Za-z0-9][A-Za-z0-9\-]*\.)+[A-Za-z]{2,}$"
)

# Each address and what `z.string().email().max(255).safeParse(address).success` answered,
# run with Node against witus-inbox's own node_modules on 2026-12-09.
ZOD_ANSWERS: list[tuple[str, bool]] = [
    ("learner@example.com", True),
    ("o'neil@example.com", True),
    ("a+b@example.co.uk", True),
    ("first.last@sub.example.org", True),
    ("UPPER@EXAMPLE.COM", True),
    ("a_b-c@ex-ample.com", True),
    ("x@y.io", True),
    ("a@123.com", True),
    ("first&last@example.com", False),
    ("a!b@example.com", False),
    ("o'@example.com", False),
    ("user@localhost", False),
    ("user@[127.0.0.1]", False),
    ("user@site.xn--p1ai", False),
    (".dot@example.com", False),
    ("a..b@example.com", False),
    ("dot.@example.com", False),
    ("a@-example.com", False),
    ("a@example.c", False),
    ("a@example.com.", False),
    ("a b@example.com", False),
    (" a@example.com", False),
    ("a@example.com ", False),
    ("a@example.com\n", False),
    ("é@example.com", False),
    ("a@exa_mple.com", False),
    ("a@example.c0m", False),
    ("", False),
    ("a" * 64 + "@" + "b" * 186 + ".com", True),  # 255 characters
    ("a" * 64 + "@" + "b" * 187 + ".com", False),  # 256 characters
]

# Addresses Django's `EmailField` takes and Inbox refuses: each one cost a whole submission.
DJANGO_YES_INBOX_NO = [
    "first&last@example.com",
    "a!b@example.com",
    "o'@example.com",
    "user@localhost",
    "user@[127.0.0.1]",
    "user@site.xn--p1ai",
]


# --- The rule itself ----------------------------------------------------------------------------


def test_the_pattern_is_zods_own() -> None:
    assert ZOD_EMAIL_SOURCE == f"^{INBOX_EMAIL.pattern}$"
    assert INBOX_EMAIL.flags & ~32 == 0, "no flags beyond Python's default UNICODE"


@pytest.mark.parametrize(("address", "accepted"), ZOD_ANSWERS)
def test_the_check_answers_as_inboxs_zod_answered(address: str, accepted: bool) -> None:
    assert inbox_accepts_email(address) is accepted


# --- The forms refuse what Inbox would refuse ---------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("address", DJANGO_YES_INBOX_NO)
def test_the_report_form_refuses_an_address_inbox_would_refuse(
    client: Client, fake: FakeInbox, address: str
) -> None:
    response = write_report(client, email=address)
    assert response.status_code == 200, "the form again, not the thank-you"
    assert EMAIL_INBOX_MESSAGE in response.content.decode().replace("&#x27;", "'")
    assert Report.objects.count() == 0
    assert fake.requests == []


@pytest.mark.django_db
@pytest.mark.parametrize("address", DJANGO_YES_INBOX_NO)
def test_the_waitlist_refuses_an_address_inbox_would_refuse(
    client: Client, fake: FakeInbox, address: str
) -> None:
    response = client.post("/waitlist/", {"name": "Pat Learner", "email": address})
    assert response.status_code == 200
    assert EMAIL_INBOX_MESSAGE in response.content.decode().replace("&#x27;", "'")
    assert WaitlistEntry.objects.count() == 0
    assert fake.requests == []


@pytest.mark.django_db
def test_an_ordinary_address_with_an_apostrophe_still_joins(
    client: Client, fake: FakeInbox
) -> None:
    response = client.post("/waitlist/", {"name": "Pat", "email": "o'neil@example.com"})
    assert response["Location"] == "/waitlist/thanks/"
    assert WaitlistMirror.objects.get().inbox_status == InboxStatus.SENT
    assert fake.bodies()[0]["submitter_email"] == "o'neil@example.com"


# --- One shaping step before the send -----------------------------------------------------------


def body_of(submission: Submission) -> dict[str, object]:
    return json.loads(submission.body())


def test_a_whitespace_only_name_and_email_are_left_out() -> None:
    body = body_of(Submission("contact", {}, submitter_email="   ", submitter_name=" \t "))
    assert "submitter_name" not in body
    assert "submitter_email" not in body


def test_a_name_and_email_are_trimmed_and_the_name_capped() -> None:
    body = body_of(
        Submission("contact", {}, submitter_email="  pat@example.com ", submitter_name="  Pat  ")
    )
    assert (body["submitter_email"], body["submitter_name"]) == ("pat@example.com", "Pat")
    long_name = body_of(Submission("contact", {}, submitter_name=" " + "n" * 300))
    assert long_name["submitter_name"] == "n" * 255


def test_an_email_inbox_would_refuse_is_left_out_and_the_rest_goes() -> None:
    for address in [*DJANGO_YES_INBOX_NO, "a" * 64 + "@" + "b" * 187 + ".com"]:
        body = body_of(Submission("contact", {"message": "hi"}, submitter_email=address))
        assert "submitter_email" not in body
        assert body["payload"] == {"message": "hi"}


def test_the_form_type_is_capped_at_120() -> None:
    assert body_of(Submission("f" * 130, {}))["form_type"] == "f" * 120


def test_a_long_emoji_name_is_capped_as_inbox_counts_it() -> None:
    """zod's `.max(255)` reads JavaScript's `.length`, where an emoji is two UTF-16 code units:
    Inbox's own zod refused 128 emoji (256 units) and took 127 and a letter (255), run against
    witus-inbox's node_modules on 2026-12-09. A WitUS name can hold 150 characters, so a name of
    150 emoji would be 300 units and cost the whole report a 400 if it were cut at 255
    characters."""
    name = body_of(Submission("contact", {}, submitter_name="\U0001f600" * 150))["submitter_name"]
    assert name == "\U0001f600" * 127, "cut at 254 units, never half an emoji"
    edge = body_of(Submission("contact", {}, submitter_name="\U0001f600" * 127 + "ab"))
    assert edge["submitter_name"] == "\U0001f600" * 127 + "a"
    accented = body_of(Submission("contact", {}, submitter_name="é" * 300))["submitter_name"]
    assert accented == "é" * 255, "a character inside the Basic Multilingual Plane counts once"


@pytest.mark.django_db
def test_a_signed_in_identity_with_an_emoji_name_still_reaches_inbox(
    client: Client, fake: FakeInbox, django_user_model: type[User]
) -> None:
    person = django_user_model.objects.create_user("emoji", "", "pw")
    WitusIdentity.objects.create(
        user=person,
        sub="sub-2",
        email="pat@example.com",
        name="\U0001f600" * 150,
        last_login_at=timezone.now(),
    )
    client.force_login(person)
    response = client.post("/report/", {"kind": "question", "message": "Where is the log?"})
    assert response["Location"] == "/report/thanks/"
    row = Report.objects.get()
    assert row.inbox_status == InboxStatus.SENT, row.last_error
    assert row.name == "\U0001f600" * 150, "the row here keeps the whole name"


@pytest.mark.django_db
def test_a_signed_in_identity_with_an_odd_email_still_reaches_inbox(
    client: Client, fake: FakeInbox, django_user_model: type[User]
) -> None:
    """The identity's address comes from the IdP, not the form; one Inbox would refuse is left
    out of the copy instead of costing the whole report a 400."""
    person = django_user_model.objects.create_user("pat", "", "pw")
    WitusIdentity.objects.create(
        user=person,
        sub="sub-1",
        email="first&last@example.com",
        name="  ",
        last_login_at=timezone.now(),
    )
    client.force_login(person)
    response = client.post("/report/", {"kind": "question", "message": "Where is the log?"})
    assert response["Location"] == "/report/thanks/"
    row = Report.objects.get()
    assert row.inbox_status == InboxStatus.SENT, row.last_error
    body = fake.bodies()[0]
    assert "submitter_email" not in body
    assert "submitter_name" not in body, "a blank display name is left out, not sent as ''"


# --- A 4xx is permanent -------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_refused_row_is_not_retried_by_the_nightly_job(fake: FakeInbox) -> None:
    fake.answer = 400
    row = a_report()
    assert deliver(row) == Outcome.REFUSED
    assert row.inbox_status == InboxStatus.REFUSED
    assert InboxStatus(row.inbox_status).label == "Refused by Inbox, not retried"
    assert "Not retried" in row.last_error
    fake.answer = None
    assert send_unsent().checked == 0
    assert len(fake.requests) == 1, "one try, not one a night"


@pytest.mark.django_db
@pytest.mark.parametrize("status", [408, 429, 503])
def test_a_try_again_later_answer_is_retried(fake: FakeInbox, status: int) -> None:
    fake.answer = status
    row = a_report()
    assert deliver(row) == Outcome.UNAVAILABLE
    assert row.inbox_status == InboxStatus.FAILED
    fake.answer = None
    assert send_unsent().sent == 1


@pytest.mark.django_db
def test_send_again_in_the_admin_still_tries_a_refused_row(
    client: Client, owner: User, fake: FakeInbox
) -> None:
    fake.answer = 401
    row = a_report()
    deliver(row)
    fake.answer = None
    client.force_login(owner)
    response = client.post(
        "/admin/reports/report/",
        {"action": "send_selected_again", "_selected_action": [row.pk]},
        follow=True,
    )
    assert "Send again: 1 sent." in response.content.decode()
    row.refresh_from_db()
    assert row.inbox_status == InboxStatus.SENT


# --- A refusal is logged, without the person ----------------------------------------------------


@pytest.mark.django_db
def test_a_refusal_is_logged_with_form_type_and_status_only(
    client: Client, fake: FakeInbox, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    fake.answer = 400
    client.post("/waitlist/", {"name": "Pat Learner", "email": "pat@example.com"})
    assert WaitlistMirror.objects.get().inbox_status == InboxStatus.REFUSED
    logged = caplog.text
    assert "inbox: failed source=invest-witus form_type=waitlist-signup status=400" in logged
    for private in ("pat@example.com", "Pat Learner", "127.0.0.1"):
        assert private not in logged
