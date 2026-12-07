"""Off-site backup reports, who is mailed when they stop, and the Backups routes."""

from __future__ import annotations

import email
import socket
from typing import Any, cast

import pytest
from aiosmtpd.controller import Controller
from fastapi import Request
from fastapi.testclient import TestClient

from gear_tracker import accounts, events, mail, offsite
from gear_tracker.app import create_app
from gear_tracker.db import open_db
from gear_tracker.errors import BadRequest
from gear_tracker.sync import Principal
from tests.factories import T0

H = offsite.HOUR_MS


class _Mailbox:
    def __init__(self) -> None:
        self.messages: list[email.message.Message] = []
        self.port = 0

    async def handle_DATA(self, _server, _session, envelope) -> str:  # noqa: N802 (aiosmtpd's name)
        self.messages.append(email.message_from_bytes(envelope.content))
        return "250 OK"

    def body(self) -> str:
        return cast(bytes, self.messages[0].get_payload(decode=True)).decode()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def smtp():
    box = _Mailbox()
    controller = Controller(box, hostname="127.0.0.1", port=_free_port(), auth_require_tls=False)
    controller.start()
    box.port = controller.port
    try:
        yield box
    finally:
        controller.stop()


def settings(smtp) -> mail.MailSettings:
    fields: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": smtp.port,
        "encryption": "none",
        "from_address": "gear@example.org",
    }
    return mail.MailSettings(**fields)


def _setup(db_path, smtp=None) -> dict[str, str]:
    with open_db(db_path) as conn:
        events.append_server(
            conn,
            "seed",
            "setting",
            "group",
            "created",
            {"name": "10th Richmond", "code_url": "https://example.org/gear"},
        )
        alex = accounts.install_admin(conn, "Alex", "alex@example.org", "correct horse")
        who = Principal(user_id=alex, device_id="admin-device", role="admin")
        dana, _ = accounts.invite(conn, who, accounts.Invite(name="Dana", email="dana@example.org", role="admin"))
        bea, _ = accounts.invite(conn, who, accounts.Invite(name="Bea", email="bea@example.org"))
        if smtp is not None:
            mail.save(conn, settings(smtp))
    return {"alex": alex, "dana": dana, "bea": bea}


def _choose(db_path, *ids: str, hours: int = 36) -> None:
    with open_db(db_path) as conn:
        offsite.save(conn, offsite.OffsiteSettings(recipients=list(ids), stale_hours=hours))


def test_nothing_is_reported_on_a_fresh_database(db_path):
    with open_db(db_path) as conn:
        assert offsite.describe(conn) == {
            "sent_at": None,
            "destination": "",
            "destination_url": None,
            "stale_hours": 36,
            "overdue": False,
            "recipients": [],
        }


def test_a_report_records_when_and_where(db_path):
    with open_db(db_path) as conn:
        done = offsite.record_sent(conn, "  offsite:gear\n tracker ", now=T0)
    assert done["sent_at"] == T0
    assert done["destination"] == "offsite:gear tracker"


def test_a_report_keeps_a_folder_link(db_path):
    with open_db(db_path) as conn:
        done = offsite.record_sent(conn, "offsite:gear-tracker", link=" https://drive.example.org/f/abc ", now=T0)
        assert done["destination_url"] == "https://drive.example.org/f/abc"
        assert offsite.describe(conn)["destination_url"] == "https://drive.example.org/f/abc"


def test_a_blank_link_is_no_link(db_path):
    with open_db(db_path) as conn:
        assert offsite.record_sent(conn, "offsite:gear-tracker", link="  ", now=T0)["destination_url"] is None


def test_a_report_without_a_link_clears_the_last_one(db_path):
    with open_db(db_path) as conn:
        offsite.record_sent(conn, "offsite:gear-tracker", link="https://drive.example.org/f/abc", now=T0)
        offsite.record_sent(conn, "offsite:gear-tracker", now=T0 + H)
        assert offsite.describe(conn)["destination_url"] is None


@pytest.mark.parametrize(
    "link",
    [
        "http://drive.example.org/f",
        "drive.example.org/f",
        "https://drive.example.org/a b",
        "https://drive.example.org/" + "x" * 2000,
    ],
)
def test_a_report_refuses_a_bad_link(db_path, link):
    with open_db(db_path) as conn:
        with pytest.raises(BadRequest):
            offsite.record_sent(conn, "offsite:gear-tracker", link=link, now=T0)
        assert offsite.describe(conn)["sent_at"] is None
        assert offsite.describe(conn)["destination_url"] is None


@pytest.mark.parametrize("destination", ["  ", "x" * 201])
def test_a_report_needs_a_destination(db_path, destination):
    with open_db(db_path) as conn:
        with pytest.raises(BadRequest):
            offsite.record_sent(conn, destination, now=T0)
        assert offsite.describe(conn)["sent_at"] is None


def test_an_admin_sets_recipients_and_hours(db_path):
    ids = _setup(db_path)
    with open_db(db_path) as conn:
        done = offsite.save(conn, offsite.OffsiteSettings(recipients=[ids["alex"], ids["dana"]], stale_hours=48))
        assert [r["name"] for r in done["recipients"]] == ["Alex", "Dana"]
        assert done["stale_hours"] == 48
        done = offsite.save(conn, offsite.OffsiteSettings(recipients=[ids["dana"]], stale_hours=48))
        assert [r["name"] for r in done["recipients"]] == ["Dana"]


def test_only_an_active_admin_can_be_chosen(db_path):
    ids = _setup(db_path)
    _choose(db_path, ids["alex"])
    with open_db(db_path) as conn:
        who = Principal(user_id=ids["alex"], device_id="admin-device", role="admin")
        accounts.set_role(conn, who, ids["dana"], "admin")
        accounts.deactivate(conn, who, ids["dana"])
        for bad in (ids["bea"], "nobody", ids["dana"]):
            with pytest.raises(BadRequest):
                offsite.save(conn, offsite.OffsiteSettings(recipients=[bad], stale_hours=36))
        assert [r["id"] for r in offsite.describe(conn)["recipients"]] == [ids["alex"]]


def test_a_demoted_admin_drops_out(db_path):
    ids = _setup(db_path)
    _choose(db_path, ids["dana"])
    with open_db(db_path) as conn:
        who = Principal(user_id=ids["alex"], device_id="admin-device", role="admin")
        accounts.set_role(conn, who, ids["dana"], "user")
        assert offsite.describe(conn)["recipients"] == []


def test_overdue_only_past_the_threshold(db_path):
    with open_db(db_path) as conn:
        offsite.record_sent(conn, "offsite:gear-tracker", now=T0)
        assert not offsite.describe(conn, now=T0 + 36 * H)["overdue"]
        assert offsite.describe(conn, now=T0 + 36 * H + 1)["overdue"]


def test_the_chosen_admins_are_mailed_once(db_path, smtp):
    ids = _setup(db_path, smtp)
    _choose(db_path, ids["alex"], ids["dana"])
    with open_db(db_path) as conn:
        offsite.record_sent(conn, "offsite:gear-tracker", now=T0)
        assert not offsite.check(conn, now=T0 + 36 * H)
        assert smtp.messages == []
        assert offsite.check(conn, now=T0 + 37 * H)
        assert sorted(m["To"] for m in smtp.messages) == ["alex@example.org", "dana@example.org"]
        assert smtp.messages[0]["Subject"] == "10th Richmond Gear Tracker: off-site backup overdue"
        body = smtp.body()
        assert "offsite:gear-tracker" in body
        assert "https://example.org/gear/settings/backups" in body
        assert not offsite.check(conn, now=T0 + 48 * H)
        assert len(smtp.messages) == 2


def test_a_new_report_rearms_the_mail(db_path, smtp):
    ids = _setup(db_path, smtp)
    _choose(db_path, ids["alex"], ids["dana"])
    t1 = T0 + 40 * H
    with open_db(db_path) as conn:
        offsite.record_sent(conn, "offsite:gear-tracker", now=T0)
        assert offsite.check(conn, now=T0 + 37 * H)
        offsite.record_sent(conn, "offsite:gear-tracker", now=t1)
        assert not offsite.check(conn, now=t1 + H)
        assert len(smtp.messages) == 2
        assert offsite.check(conn, now=t1 + 37 * H)
        assert len(smtp.messages) == 4


def test_raising_the_hours_after_a_warning_arms_it_again(db_path, smtp):
    ids = _setup(db_path, smtp)
    _choose(db_path, ids["alex"])
    with open_db(db_path) as conn:
        offsite.record_sent(conn, "offsite:gear-tracker", now=T0)
        assert offsite.check(conn, now=T0 + 37 * H)
        offsite.save(conn, offsite.OffsiteSettings(recipients=[ids["alex"]], stale_hours=48), now=T0 + 38 * H)
        assert not offsite.check(conn, now=T0 + 48 * H)
        assert offsite.check(conn, now=T0 + 49 * H)


def test_changing_the_hours_while_overdue_does_not_mail_again(db_path, smtp):
    ids = _setup(db_path, smtp)
    _choose(db_path, ids["alex"])
    with open_db(db_path) as conn:
        offsite.record_sent(conn, "offsite:gear-tracker", now=T0)
        assert offsite.check(conn, now=T0 + 37 * H)
        offsite.save(conn, offsite.OffsiteSettings(recipients=[ids["alex"]], stale_hours=24), now=T0 + 38 * H)
        assert not offsite.check(conn, now=T0 + 38 * H)


def test_nothing_is_mailed_before_the_first_report(db_path, smtp):
    ids = _setup(db_path, smtp)
    _choose(db_path, ids["alex"])
    with open_db(db_path) as conn:
        assert not offsite.check(conn, now=T0 + 1000 * H)
    assert smtp.messages == []


def test_no_recipients_mails_nobody_and_tries_again(db_path, smtp):
    ids = _setup(db_path, smtp)
    with open_db(db_path) as conn:
        offsite.record_sent(conn, "offsite:gear-tracker", now=T0)
        assert not offsite.check(conn, now=T0 + 37 * H)
        offsite.save(conn, offsite.OffsiteSettings(recipients=[ids["alex"]], stale_hours=36))
        assert offsite.check(conn, now=T0 + 38 * H)
    assert len(smtp.messages) == 1


def test_no_mail_account_mails_nobody_and_tries_again(db_path, smtp):
    ids = _setup(db_path)
    _choose(db_path, ids["alex"])
    with open_db(db_path) as conn:
        offsite.record_sent(conn, "offsite:gear-tracker", now=T0)
        assert not offsite.check(conn, now=T0 + 37 * H)
        mail.save(conn, settings(smtp))
        assert offsite.check(conn, now=T0 + 38 * H)


# --- routes ---------------------------------------------------------------------------------


def authenticate(request: Request, _conn) -> Principal | None:
    user = request.headers.get("X-Test-User")
    if user is None:
        return None
    return Principal(user_id=user, device_id="phone", role=request.headers.get("X-Test-Role", "user"))


@pytest.fixture
def client(db_path):
    return TestClient(create_app(db_path, authenticate))


def _as(role: str, user: str = "u") -> dict[str, str]:
    return {"X-Test-User": user, "X-Test-Role": role}


def test_backups_routes_need_sign_in(client):
    assert client.get("/backups").status_code == 401
    assert client.put("/backups", json={"recipients": [], "stale_hours": 36}).status_code == 401


def test_backups_routes_are_admin_only(client):
    assert client.get("/backups", headers=_as("user")).status_code == 403
    assert client.put("/backups", json={"recipients": [], "stale_hours": 36}, headers=_as("user")).status_code == 403


def test_an_admin_reads_and_sets_backups(db_path, client):
    ids = _setup(db_path)
    headers = _as("admin", ids["alex"])
    assert client.get("/backups", headers=headers).json()["backups"]["stale_hours"] == 36
    put = client.put("/backups", json={"recipients": [ids["alex"]], "stale_hours": 48}, headers=headers)
    assert put.status_code == 200
    assert [r["name"] for r in put.json()["backups"]["recipients"]] == ["Alex"]
    assert put.json()["backups"]["stale_hours"] == 48
    assert client.get("/backups", headers=headers).json()["backups"] == put.json()["backups"]


def test_get_backups_route_returns_the_folder_link(db_path, client):
    ids = _setup(db_path)
    with open_db(db_path) as conn:
        offsite.record_sent(conn, "offsite:gear-tracker", link="https://drive.example.org/f/abc")
    body = client.get("/backups", headers=_as("admin", ids["alex"])).json()["backups"]
    assert body["destination_url"] == "https://drive.example.org/f/abc"


@pytest.mark.parametrize("hours", [0, 721, "48"])
def test_put_backups_refuses_hours_out_of_range(db_path, client, hours):
    ids = _setup(db_path)
    put = client.put("/backups", json={"recipients": [], "stale_hours": hours}, headers=_as("admin", ids["alex"]))
    assert put.status_code == 400
    with open_db(db_path) as conn:
        assert offsite.describe(conn)["stale_hours"] == 36
