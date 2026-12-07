"""gear-admin, as the installing volunteer runs it."""

from __future__ import annotations

import io
import json

import pytest

from gear_tracker import accounts, derived, offsite
from gear_tracker.accounts import Invite, Redeem, SignIn
from gear_tracker.cli import main
from gear_tracker.db import open_db
from gear_tracker.errors import Locked, Unauthorized
from gear_tracker.events import append_server, in_replay_order
from gear_tracker.sync import Principal, log_id


def run(monkeypatch, capsys, *args, stdin=""):
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    code = main(list(args))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_create_admin_migrates_and_creates(tmp_path, monkeypatch, capsys):
    db = tmp_path / "fresh.db"
    code, out, err = run(
        monkeypatch,
        capsys,
        "--db",
        str(db),
        "create-admin",
        "--name",
        "Alex",
        "--email",
        "alex@example.org",
        "--password-stdin",
        stdin="correct horse\n",
    )
    assert code == 0, err
    assert out.startswith("created Admin alex@example.org")

    with open_db(db) as conn:
        session = accounts.sign_in(conn, SignIn(email="alex@example.org", password="correct horse", device_id="p"))
        assert session.user["role"] == "admin"


def test_create_admin_refuses_a_second_time(tmp_path, monkeypatch, capsys):
    db = str(tmp_path / "g.db")
    args = ("--db", db, "create-admin", "--name", "Alex", "--email", "alex@example.org", "--password-stdin")
    assert run(monkeypatch, capsys, *args, stdin="correct horse\n")[0] == 0
    code, _, err = run(monkeypatch, capsys, *args, stdin="correct horse\n")
    assert code == 1
    assert "already exists" in err


def test_create_admin_wants_a_real_password(tmp_path, monkeypatch, capsys):
    code, _, err = run(
        monkeypatch,
        capsys,
        "--db",
        str(tmp_path / "g.db"),
        "create-admin",
        "--name",
        "A",
        "--email",
        "a@example.org",
        "--password-stdin",
        stdin="short\n",
    )
    assert code == 1
    assert "8 characters" in err


def test_reset_link_gets_a_locked_out_admin_back_in(tmp_path, monkeypatch, capsys):
    db = str(tmp_path / "g.db")
    run(
        monkeypatch,
        capsys,
        "--db",
        db,
        "create-admin",
        "--name",
        "Alex",
        "--email",
        "alex@example.org",
        "--password-stdin",
        stdin="forgotten one\n",
    )

    code, out, _ = run(monkeypatch, capsys, "--db", db, "reset-link", "--email", "alex@example.org")
    assert code == 0
    token = out.strip()

    with open_db(db) as conn:
        session = accounts.redeem(conn, Redeem(token=token, password="remembered now", device_id="p"))
        assert session.user["role"] == "admin"
        with pytest.raises(Unauthorized):
            accounts.sign_in(conn, SignIn(email="alex@example.org", password="forgotten one", device_id="p"))


def test_no_reset_link_for_a_deactivated_account(tmp_path, monkeypatch, capsys):
    db = str(with_admin(tmp_path, monkeypatch, capsys))
    with open_db(db) as conn:
        alex = accounts.user_id_of(conn, "alex@example.org")
        assert alex is not None
        admin = Principal(user_id=alex, device_id="server", active=True, role="admin")
        bea_id, _ = accounts.invite(conn, admin, Invite(name="Bea", email="bea@example.org", role="user"))
        accounts.deactivate(conn, admin, bea_id)

    code, out, err = run(monkeypatch, capsys, "--db", db, "reset-link", "--email", "bea@example.org")
    assert code == 1
    assert "reactivate" in err
    assert not out


def test_reset_link_for_nobody(tmp_path, monkeypatch, capsys):
    code, _, err = run(monkeypatch, capsys, "--db", str(tmp_path / "g.db"), "reset-link", "--email", "x@example.org")
    assert code == 1
    assert "no account" in err


def test_grant_admin_gives_the_role_back(tmp_path, monkeypatch, capsys):
    """FR-USR-22's way out: an Admin demoted by another Admin, with nobody left to promote them."""
    db = with_admin(tmp_path, monkeypatch, capsys)
    with open_db(db) as conn:
        alex = accounts.user_id_of(conn, "alex@example.org")
        assert alex is not None
        bea_id, _ = accounts.invite(
            conn,
            Principal(user_id=alex, device_id="server", active=True, role="admin"),
            Invite(name="Bea", email="bea@example.org", role="admin"),
        )
        accounts.set_role(conn, Principal(user_id=bea_id, device_id="p", active=True, role="admin"), alex, "user")

    code, out, err = run(monkeypatch, capsys, "--db", str(db), "grant-admin", "--email", "alex@example.org")
    assert code == 0, err
    assert out.strip() == "alex@example.org is an Admin"

    with open_db(db) as conn:
        assert accounts.get_user(conn, alex)["role"] == "admin"
        change = [e for e in in_replay_order(conn) if e.entity_id == alex][-1]
        assert change.payload == {"field": "role", "value": "admin", "old": "user"}


def test_grant_admin_for_nobody(tmp_path, monkeypatch, capsys):
    code, _, err = run(monkeypatch, capsys, "--db", str(tmp_path / "g.db"), "grant-admin", "--email", "x@example.org")
    assert code == 1
    assert "no account" in err


# --- export and import -------------------------------------------------------------------


def with_admin(tmp_path, monkeypatch, capsys, name="fresh.db"):
    db = tmp_path / name
    code, _, err = run(
        monkeypatch,
        capsys,
        "--db",
        str(db),
        "create-admin",
        "--name",
        "Alex",
        "--email",
        "alex@example.org",
        "--password-stdin",
        stdin="correct horse\n",
    )
    assert code == 0, err
    return db


def test_export_then_import_dry_run_finds_nothing_to_do(tmp_path, monkeypatch, capsys):
    db = with_admin(tmp_path, monkeypatch, capsys)
    out_file = tmp_path / "out.csv"

    code, out, err = run(monkeypatch, capsys, "--db", str(db), "export", "--out", str(out_file))
    assert code == 0, err
    assert out.strip() == f"wrote {out_file}"
    assert out_file.is_file()

    code, out, err = run(monkeypatch, capsys, "--db", str(db), "import", "--file", str(out_file), "--dry-run")
    assert code == 0, err
    assert out.strip() == "0 to add, 0 to change, 0 unchanged"


def test_editing_the_exported_file_and_importing_it_applies_the_change(tmp_path, monkeypatch, capsys):
    db = with_admin(tmp_path, monkeypatch, capsys)
    with open_db(db) as conn:
        actor = accounts.first_admin(conn)
        assert actor is not None
        append_server(conn, actor, "item", "tent-1", "created", {"name": "Tent"})

    out_file = tmp_path / "out.csv"
    run(monkeypatch, capsys, "--db", str(db), "export", "--out", str(out_file))
    edited = out_file.read_text().replace("tent-1,single,Tent,", "tent-1,single,Family tent,")
    out_file.write_text(edited)

    code, out, err = run(monkeypatch, capsys, "--db", str(db), "import", "--file", str(out_file))
    assert code == 0, err
    assert out.strip().startswith("added 0, changed 1")

    with open_db(db) as conn:
        assert derived.snapshot(conn)["item"]["tent-1"]["name"] == "Family tent"


# --- rebuild -------------------------------------------------------------------------------


def test_rebuild_backfills_a_derived_field_added_after_the_fact(tmp_path, monkeypatch, capsys):
    """A user deactivated before `deactivated_at` existed shows a bare "Deactivated" forever,
    because the cache is only ever updated incrementally. `rebuild` is the operator's way out."""
    db = with_admin(tmp_path, monkeypatch, capsys)
    with open_db(db) as conn:
        admin_id = accounts.first_admin(conn)
        assert admin_id is not None
        who = Principal(user_id=admin_id, device_id="server", active=True, role="admin")
        user_id, _ = accounts.invite(conn, who, Invite(name="Bea", email="bea@example.org", role="user"))
        accounts.deactivate(conn, who, user_id)

        # Simulate the pre-upgrade cache: the field the old code never wrote.
        state = derived.get_entity(conn, "user", user_id)
        assert state is not None
        deactivated_at = state["deactivated_at"]
        assert deactivated_at is not None
        del state["deactivated_at"]
        conn.execute(
            "UPDATE entities SET state = ? WHERE entity_type = 'user' AND entity_id = ?",
            (json.dumps(state, sort_keys=True), user_id),
        )
        assert derived.get_entity(conn, "user", user_id) == state

    code, out, err = run(monkeypatch, capsys, "--db", str(db), "rebuild")
    assert code == 0, err
    assert out.strip() == "rebuilt 2 entities"

    with open_db(db) as conn:
        rebuilt = derived.get_entity(conn, "user", user_id)
        assert rebuilt is not None
        assert rebuilt["deactivated_at"] == deactivated_at


def test_new_log_gives_the_database_a_new_log_id(tmp_path, monkeypatch, capsys):
    db = with_admin(tmp_path, monkeypatch, capsys)
    with open_db(db) as conn:
        before = log_id(conn)

    code, out, err = run(monkeypatch, capsys, "--db", str(db), "new-log")
    assert code == 0, err
    with open_db(db) as conn:
        after = log_id(conn)
    assert out.strip() == f"new log id {after}"
    assert after != before
    assert len(after) == 32 and after == after.lower()
    int(after, 16)

    run(monkeypatch, capsys, "--db", str(db), "new-log")
    with open_db(db) as conn:
        assert log_id(conn) != after


def test_unlock_ends_a_lock_from_the_keyboard(tmp_path, monkeypatch, capsys):
    """For when every Admin is locked out (FR-USR-28)."""
    db = with_admin(tmp_path, monkeypatch, capsys)
    with open_db(db) as conn:
        for _ in range(5):
            with pytest.raises((Unauthorized, Locked)):
                accounts.sign_in(conn, SignIn(email="alex@example.org", password="wrong guess", device_id="p"))

    code, out, err = run(monkeypatch, capsys, "--db", str(db), "unlock", "--email", "Alex@example.org")
    assert code == 0, err
    assert out.strip() == "alex@example.org is unlocked"
    with open_db(db) as conn:
        accounts.sign_in(conn, SignIn(email="alex@example.org", password="correct horse", device_id="p"))

    code, out, _ = run(monkeypatch, capsys, "--db", str(db), "unlock", "--email", "alex@example.org")
    assert code == 0
    assert out.strip() == "alex@example.org was not locked"


def test_create_admin_refuses_a_common_password(tmp_path, monkeypatch, capsys):
    code, _, err = run(
        monkeypatch,
        capsys,
        "--db",
        str(tmp_path / "c.db"),
        "create-admin",
        "--name",
        "Alex",
        "--email",
        "alex@example.org",
        "--password-stdin",
        stdin="password123\n",
    )
    assert code == 1
    assert "too common" in err


def test_unlock_says_a_count_with_no_lock_was_not_locked(tmp_path, monkeypatch, capsys):
    db = with_admin(tmp_path, monkeypatch, capsys)
    with open_db(db) as conn, pytest.raises(Unauthorized):
        accounts.sign_in(conn, SignIn(email="alex@example.org", password="wrong guess", device_id="p"))

    code, out, _ = run(monkeypatch, capsys, "--db", str(db), "unlock", "--email", "alex@example.org")
    assert code == 0
    assert out.strip() == "alex@example.org was not locked"


def test_unlock_refuses_what_is_not_an_email(tmp_path, monkeypatch, capsys):
    db = with_admin(tmp_path, monkeypatch, capsys)
    code, _, err = run(monkeypatch, capsys, "--db", str(db), "unlock", "--email", "nobody")
    assert code == 1
    assert "not an email address" in err


def test_backup_sent_records_the_copy(tmp_path, monkeypatch, capsys):
    db = with_admin(tmp_path, monkeypatch, capsys)
    code, out, _ = run(monkeypatch, capsys, "--db", str(db), "backup-sent", "--to", "offsite:gear-tracker")
    assert code == 0
    assert out.strip() == "recorded an off-site copy to offsite:gear-tracker"
    with open_db(db) as conn:
        assert offsite.describe(conn)["destination"] == "offsite:gear-tracker"
        assert offsite.describe(conn)["destination_url"] is None


def test_backup_sent_records_a_folder_link(tmp_path, monkeypatch, capsys):
    db = with_admin(tmp_path, monkeypatch, capsys)
    args = ("backup-sent", "--to", "offsite:gear-tracker", "--link", "https://drive.example.org/f/abc")
    code, _, _ = run(monkeypatch, capsys, "--db", str(db), *args)
    assert code == 0
    with open_db(db) as conn:
        assert offsite.describe(conn)["destination_url"] == "https://drive.example.org/f/abc"


def test_backup_sent_refuses_a_link_that_is_not_https(tmp_path, monkeypatch, capsys):
    db = with_admin(tmp_path, monkeypatch, capsys)
    args = ("backup-sent", "--to", "offsite:gear-tracker", "--link", "http://drive.example.org/f")
    code, _, err = run(monkeypatch, capsys, "--db", str(db), *args)
    assert code == 1
    assert err.startswith("error: ")


def test_backup_sent_refuses_a_blank_destination(tmp_path, monkeypatch, capsys):
    db = with_admin(tmp_path, monkeypatch, capsys)
    code, _, err = run(monkeypatch, capsys, "--db", str(db), "backup-sent", "--to", "  ")
    assert code == 1
    assert err.startswith("error: ")
