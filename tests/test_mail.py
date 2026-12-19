"""Mail, against a real SMTP server listening on localhost."""

from __future__ import annotations

import email
import re
import socket
import time
from typing import Any, cast

import pytest
from aiosmtpd.controller import Controller
from aiosmtpd.smtp import AuthResult, LoginPassword
from fastapi.testclient import TestClient

from gear_tracker import accounts, events, mail
from gear_tracker.app import create_app
from gear_tracker.db import open_db
from gear_tracker.errors import BadRequest, Conflict
from gear_tracker.sync import Principal
from tests.test_app import sign_in
from tests.test_notify import wait_for

PASSWORD = "app-password"


class Mailbox:
    """Every message the server accepted, parsed."""

    def __init__(self) -> None:
        self.messages: list[email.message.Message] = []
        self.port = 0

    async def handle_DATA(self, _server, _session, envelope) -> str:  # noqa: N802 (aiosmtpd's name)
        self.messages.append(email.message_from_bytes(envelope.content))
        return "250 OK"

    def only(self) -> email.message.Message:
        assert len(self.messages) == 1, self.messages
        return self.messages[0]

    def body(self) -> str:
        """Decoded: a long link is soft-wrapped on the wire, and would not match otherwise."""
        return cast(bytes, self.only().get_payload(decode=True)).decode()


def authenticator(_server, _session, _envelope, _mechanism, auth_data):
    ok = isinstance(auth_data, LoginPassword) and auth_data.password == PASSWORD.encode()
    # handled=False both ways: it tells aiosmtpd to send the reply itself. Left
    # to the default the server says nothing and the client waits for a timeout.
    return AuthResult(success=ok, handled=False)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def smtp():
    """A real SMTP server. Plain, since TLS on localhost tests the certificate store, not us."""
    box = Mailbox()
    controller = Controller(
        box,
        hostname="127.0.0.1",
        port=free_port(),
        authenticator=authenticator,
        auth_require_tls=False,
    )
    controller.start()
    box.port = controller.port
    try:
        yield box
    finally:
        controller.stop()


def settings(smtp, **overrides) -> mail.MailSettings:
    fields: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": smtp.port,
        "encryption": "none",
        "from_address": "gear@example.org",
        **overrides,
    }
    return mail.MailSettings(**fields)


def test_a_saved_account_sends(db, smtp):
    mail.save(db, settings(smtp))
    mail.send(db, "bea@example.org", "Subject line", "Body line\n")

    message = smtp.only()
    assert message["From"] == "gear@example.org"
    assert message["To"] == "bea@example.org"
    assert message["Subject"] == "Subject line"
    assert "Body line" in smtp.body()


def test_it_logs_in_when_a_username_is_set(db, smtp):
    mail.save(db, settings(smtp, username="gear@example.org", password=PASSWORD))
    mail.send(db, "bea@example.org", "Hello", "Hello\n")
    assert len(smtp.messages) == 1


def test_a_wrong_password_is_a_bad_request(db, smtp):
    mail.save(db, settings(smtp, username="gear@example.org", password="wrong"))
    with pytest.raises(BadRequest):
        mail.send(db, "bea@example.org", "Hello", "Hello\n")
    assert smtp.messages == []


def test_a_subject_with_a_line_break_is_sent_as_one_line(db, smtp):
    """A group name is free text; nothing stops someone putting a line break in it (an invite must not 500)."""
    mail.save(db, settings(smtp))
    mail.send(db, "bea@example.org", "10th Richmond\r\nBcc: evil@example.org", "Body line\n")

    subject = smtp.only()["Subject"]
    assert "\r" not in subject and "\n" not in subject
    assert subject == "10th Richmond Bcc: evil@example.org"


def test_nothing_is_sent_until_an_account_is_set_up(db):
    assert mail.configured(db) is False
    assert mail.describe(db) is None
    with pytest.raises(Conflict):
        mail.send(db, "bea@example.org", "Hello", "Hello\n")


def test_the_password_is_kept_but_never_read_back(db, smtp):
    mail.save(db, settings(smtp, username="gear@example.org", password=PASSWORD))
    described = mail.describe(db)
    assert described is not None
    assert "password" not in described
    assert described["has_password"] is True

    # A blank password on a later save means "leave it alone", so an Admin can
    # change the port without retyping a secret they cannot read.
    mail.save(db, settings(smtp, username="gear@example.org"))
    saved = mail.get(db)
    assert saved is not None
    assert saved["password"] == PASSWORD
    mail.send(db, "bea@example.org", "Hello", "Hello\n")
    assert len(smtp.messages) == 1


def test_forgetting_the_account_stops_sending(db, smtp):
    mail.save(db, settings(smtp))
    mail.forget(db)
    assert mail.configured(db) is False


@pytest.fixture
def admin_client(db_path):
    with open_db(db_path) as conn:
        accounts.create_admin(conn, "Alex", "alex@example.org", "correct horse")
    return TestClient(create_app(db_path))


def set_up_mail(client, auth, smtp, **overrides):
    r = client.put("/mail", json=settings(smtp, **overrides).model_dump(), headers=auth)
    assert r.status_code == 200, r.text
    return r.json()["mail"]


def test_an_admin_sets_up_mail_and_sends_a_test(admin_client, smtp):
    auth = sign_in(admin_client)
    assert admin_client.get("/mail", headers=auth).json()["mail"] is None

    described = set_up_mail(admin_client, auth, smtp, username="gear@example.org", password=PASSWORD)
    assert described == {
        "host": "127.0.0.1",
        "port": smtp.port,
        "encryption": "none",
        "username": "gear@example.org",
        "from_address": "gear@example.org",
        "has_password": True,
    }

    r = admin_client.post("/mail/test", headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["sent_to"] == "alex@example.org"
    assert smtp.only()["To"] == "alex@example.org"

    assert admin_client.delete("/mail", headers=auth).json()["mail"] is None
    assert admin_client.get("/mail", headers=auth).json()["mail"] is None


def test_mail_settings_are_admin_only(admin_client, smtp):
    admin = sign_in(admin_client)
    set_up_mail(admin_client, admin, smtp)
    invited = admin_client.post("/users/invite", json={"name": "Bea", "email": "bea@example.org"}, headers=admin).json()
    bea = admin_client.post(
        "/auth/redeem", json={"token": invited["token"], "password": "battery staple", "device_id": "phone-b"}
    ).json()
    auth = {"Authorization": f"Bearer {bea['token']}"}

    assert admin_client.get("/mail", headers=auth).status_code == 403
    assert admin_client.put("/mail", json=settings(smtp).model_dump(), headers=auth).status_code == 403
    assert admin_client.post("/mail/test", headers=auth).status_code == 403
    assert admin_client.delete("/mail", headers=auth).status_code == 403


def test_an_invite_is_mailed_when_a_link_is_given(admin_client, smtp):
    auth = sign_in(admin_client)
    set_up_mail(admin_client, auth, smtp)

    r = admin_client.post(
        "/users/invite",
        json={"name": "Bea", "email": "bea@example.org", "link": "https://example.org/gear/join?t=TOKEN"},
        headers=auth,
    )
    body = r.json()
    assert body["emailed"] is True
    assert smtp.only()["To"] == "bea@example.org"
    assert f"https://example.org/gear/join?t={body['token']}" in smtp.body()


def test_a_reset_link_is_mailed_when_a_link_is_given(admin_client, smtp):
    auth = sign_in(admin_client)
    set_up_mail(admin_client, auth, smtp)
    alex_id = admin_client.get("/users", headers=auth).json()["users"][0]["id"]

    body = admin_client.post(
        f"/users/{alex_id}/reset-link", json={"link": "https://example.org/gear/join?t=TOKEN"}, headers=auth
    ).json()
    assert body["emailed"] is True
    assert smtp.only()["To"] == "alex@example.org"
    assert f"t={body['token']}" in smtp.body()


def test_a_broken_mail_account_still_hands_back_the_link(admin_client, smtp):
    auth = sign_in(admin_client)
    set_up_mail(admin_client, auth, smtp, username="gear@example.org", password="wrong")

    body = admin_client.post(
        "/users/invite",
        json={"name": "Bea", "email": "bea@example.org", "link": "https://example.org/gear/join?t=TOKEN"},
        headers=auth,
    ).json()
    assert body["emailed"] is False
    assert "mail_error" in body
    assert body["token"], "the invite still worked; the Admin copies the link"


def test_an_invite_sends_even_when_the_group_name_has_a_line_break(admin_client, smtp, db_path):
    """Before the fix, a subject built from a group name with a line break in it raised, and the invite was a 500."""
    auth = sign_in(admin_client)
    set_up_mail(admin_client, auth, smtp)
    with open_db(db_path) as conn:
        events.append_server(conn, "alice", "setting", "group", "created", {"name": "10th Richmond\r\nEvil"})

    r = admin_client.post(
        "/users/invite",
        json={"name": "Bea", "email": "bea@example.org", "link": "https://example.org/gear/join?t=TOKEN"},
        headers=auth,
    )
    assert r.status_code == 200, r.text
    assert r.json()["emailed"] is True
    subject = smtp.only()["Subject"]
    assert "\r" not in subject and "\n" not in subject


def test_no_mail_account_means_no_mail_and_no_error(admin_client):
    auth = sign_in(admin_client)
    body = admin_client.post(
        "/users/invite",
        json={"name": "Bea", "email": "bea@example.org", "link": "https://example.org/gear/join?t=TOKEN"},
        headers=auth,
    ).json()
    assert body["emailed"] is False
    assert "mail_error" not in body
    assert body["token"]


# --- a reset link asked for by email (FR-USR-45) -------------------------------------------------


def _forgot_setup(db_path, smtp, *, code_url="https://example.org/gear", mail_settings=None):
    with open_db(db_path) as conn:
        if mail_settings is not False:
            mail.save(conn, mail_settings or settings(smtp))
        group: dict[str, Any] = {"name": "10th Richmond"}
        if code_url:
            group["code_url"] = code_url
        events.append_server(conn, "seed", "setting", "group", "created", group)
        admin_id = accounts.install_admin(conn, "Alex", "alex@example.org", "correct horse")
        who = Principal(user_id=admin_id, device_id="admin-device", role="admin")
        ids = {}
        for name in ("Bea", "Dee"):
            ids[name], token = accounts.invite(
                conn, who, accounts.Invite(name=name, email=f"{name.lower()}@example.org")
            )
            accounts.redeem(conn, accounts.Redeem(token=token, password="battery staple", device_id="p"))
        accounts.deactivate(conn, who, ids["Dee"])
        accounts.invite(conn, who, accounts.Invite(name="Cal", email="cal@example.org"))
    return TestClient(create_app(db_path))


def _forgot(client, email):
    return client.post("/auth/forgot-password", json={"email": email})


def test_forgot_password_mails_a_reset_link(db_path, smtp):
    client = _forgot_setup(db_path, smtp)

    r = _forgot(client, "bea@example.org")

    assert r.status_code == 200
    assert set(r.json()) == {"server_time"}
    wait_for(smtp)
    message = smtp.only()
    assert message["To"] == "bea@example.org"
    assert message["Subject"] == "Password reset for 10th Richmond Gear Tracker"
    body = smtp.body()
    assert "https://example.org/gear/join?token=" in body
    found = re.search(r"join\?token=([\w-]+)", body)
    assert found
    redeemed = client.post(
        "/auth/redeem", json={"token": found.group(1), "password": "a new password", "device_id": "q"}
    )
    assert redeemed.status_code == 200


def test_forgot_password_answers_alike_for_every_email(db_path, smtp):
    client = _forgot_setup(db_path, smtp)

    for address in ("bea@example.org", "nobody@example.org", "cal@example.org", "dee@example.org"):
        r = _forgot(client, address)
        assert r.status_code == 200
        assert set(r.json()) == {"server_time"}

    wait_for(smtp)
    time.sleep(0.2)
    assert smtp.only()["To"] == "bea@example.org"


def test_forgot_password_does_not_wait_for_the_mail_server(db_path, smtp):
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen()
    try:
        client = _forgot_setup(db_path, smtp, mail_settings=settings(smtp, port=silent.getsockname()[1]))
        start = time.monotonic()
        r = _forgot(client, "bea@example.org")
        assert r.status_code == 200
        assert time.monotonic() - start < 2
    finally:
        silent.close()


def test_forgot_password_with_no_mail_says_to_ask_an_admin(db_path, smtp):
    client = _forgot_setup(db_path, smtp, mail_settings=False)

    for address in ("bea@example.org", "nobody@example.org"):
        r = _forgot(client, address)
        assert r.status_code == 409
        assert r.json()["error"] == "conflict"
        assert "Ask an Admin" in r.json()["message"]


def test_forgot_password_with_no_site_address_says_to_ask_an_admin(db_path, smtp):
    client = _forgot_setup(db_path, smtp, code_url=None)

    r = _forgot(client, "bea@example.org")

    assert r.status_code == 409
    assert "Ask an Admin" in r.json()["message"]


def test_forgot_password_is_limited_per_address(db_path, smtp):
    client = _forgot_setup(db_path, smtp)

    for n in range(5):
        assert _forgot(client, f"nobody{n}@example.org").status_code == 200
    r = _forgot(client, "nobody5@example.org")

    assert r.status_code == 429
    assert r.json()["error"] == "rate_limited"
    assert r.json()["message"].startswith("Too many reset requests from this network.")


def test_forgot_password_is_limited_per_email(db_path, smtp):
    client = _forgot_setup(db_path, smtp)

    for _ in range(3):
        assert _forgot(client, "bea@example.org").status_code == 200
    r = _forgot(client, "BEA@example.org")

    assert r.status_code == 429
    message = r.json()["message"]
    assert message.startswith("Too many reset requests for this email.")
    assert "Check your mail for an earlier link, or ask an Admin." in message
    wait_for(smtp, 3)
    time.sleep(0.2)
    assert len(smtp.messages) == 3


def test_forgot_password_with_a_refused_mail_account_still_answers(db_path, smtp, caplog):
    client = _forgot_setup(db_path, smtp, mail_settings=settings(smtp, username="gear@example.org", password="wrong"))

    r = _forgot(client, "bea@example.org")

    assert r.status_code == 200
    assert set(r.json()) == {"server_time"}
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and not any(
        rec.levelname == "WARNING"
        and rec.name == "gear_tracker.accounts"
        and "could not mail a reset link to bea@example.org" in rec.getMessage()
        for rec in caplog.records
    ):
        time.sleep(0.01)
    assert any("could not mail a reset link to bea@example.org" in rec.getMessage() for rec in caplog.records)
    assert smtp.messages == []


def test_a_refusal_for_an_email_does_not_spend_the_address_limit(db_path, smtp):
    client = _forgot_setup(db_path, smtp)

    for _ in range(3):
        assert _forgot(client, "bea@example.org").status_code == 200
    assert _forgot(client, "bea@example.org").status_code == 429
    assert _forgot(client, "nobody1@example.org").status_code == 200
    assert _forgot(client, "nobody2@example.org").status_code == 200

    assert _forgot(client, "nobody3@example.org").status_code == 429
