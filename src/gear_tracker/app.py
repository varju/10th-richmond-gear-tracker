"""HTTP in front of sync.py and accounts.py. JSON in and out.

create_app takes an `authenticate` callable so tests can say who is calling
without a password. The default is the real one: a bearer token from
accounts.authenticate.
"""

import ipaddress
import json
import logging
import re
import sqlite3
import sys
import time
from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import date, datetime, timedelta
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Annotated, Any, Literal, TextIO
from urllib.parse import parse_qsl, urlencode

from fastapi import Body, Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import Field, StringConstraints
from starlette.middleware.base import RequestResponseEndpoint
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp

from gear_tracker import (
    accounts,
    assistant,
    calendars,
    clients,
    codes,
    derived,
    events,
    inventory_csv,
    labels,
    mail,
    notify,
    offsite,
    privacy,
    sync,
)
from gear_tracker import photos as photo_files
from gear_tracker.db import connect
from gear_tracker.errors import (
    ApiError,
    BadRequest,
    Conflict,
    Deactivated,
    Locked,
    NotFound,
    TooLarge,
    TooMany,
    Unauthorized,
)
from gear_tracker.events import PUBLIC_ACTOR, Strict, now_ms
from gear_tracker.ratelimit import RateLimit
from gear_tracker.sync import Principal, _require_active
from gear_tracker.ulid import is_ulid, new_ulid

Authenticator = Callable[[Request, sqlite3.Connection], Principal | None]
LinkKind = Literal["invite", "reset"]

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS

FOUND_PER_ADDRESS = (5, HOUR_MS)
FOUND_PER_CODE = (3, DAY_MS)
FOUND_IN_ALL = (30, HOUR_MS)
"""How often a stranger may report gear found (FR-PUB-04): per address, per sticker, and in total."""

JOIN_PER_ADDRESS = (5, HOUR_MS)
JOIN_IN_ALL = (30, HOUR_MS)
"""Joining is unauthenticated too (FR-USR-19), so it gets the same shape of limit as a found report:
per address, and in total. There is no per-code limit; a standing link has no code to key on."""

SIGN_IN_PER_ADDRESS = (30, 15 * 60_000)
"""Wrong passwords and locked refusals from one address, across every account (NFR-SEC-18). The per-email
lock is in accounts.py."""

FORGOT_PER_ADDRESS = (5, HOUR_MS)
FORGOT_PER_EMAIL = (3, DAY_MS)
"""Asking for a reset link is unauthenticated and sends mail (FR-USR-45): per address, like a found report,
and per email, so nobody's inbox can be filled (NFR-SEC-37, NFR-SEC-38)."""

HEALTH_PATH = "/health"
"""Where the container's health check asks (Dockerfile). Kept out of the access log: a line a
minute, forever, would bury everything worth reading."""

APP_ORIGIN = "capacitor://localhost"
"""The iPhone app's page (NFR-DEP-11). It serves the client from disk, so every call it makes is
cross-origin. The only origin let in: the web client is same-origin and needs nothing."""

DATE_FORMAT = "%Y-%m-%dT%H:%M:%S%z"
"""Date, time and offset, so an error log line reads like an access log line."""

LOGS = "logs"
"""The directory the log files live in, beside the database, so a copy of the data directory
carries them too (NFR-OPS-06)."""

ACCESS_LOG = "access.log"
ERROR_LOG = "error.log"
FAILED_SIGN_INS = "failed-sign-ins.log"

KEEP_LOG_DAYS = 30
"""Days of rolled log files kept, the same window as the backups (NFR-DATA-05)."""

SECRET_QUERY_KEYS = frozenset({"token", "link"})
"""An invite or reset link lands on /join?token=... (FR-USR-12), a standing join link on
?link=... (FR-USR-19). Both are client routes this server answers, so the value reaches the log
unless it is taken out, and it is enough to set someone's password."""

access_logger = logging.getLogger("gear_tracker.access")
access_logger.setLevel(logging.INFO)
access_logger.propagate = False
if not access_logger.handlers:
    # Our own handler, not uvicorn's: an INFO record on a logger uvicorn does not know about
    # goes nowhere without one. Plain %(message)s; the line is built already formatted below.
    _access_handler = logging.StreamHandler(sys.stdout)
    _access_handler.setFormatter(logging.Formatter("%(message)s"))
    access_logger.addHandler(_access_handler)


def logged_target(request: Request) -> str:
    """The path and query string for a log line, with any secret in the query taken out.

    The query string carries half the meaning of a request: `since` is what
    tells a first pull from a later one.
    """
    query = request.url.query
    if not query:
        return request.url.path
    pairs = [
        (key, "[redacted]" if key in SECRET_QUERY_KEYS else value)
        for key, value in parse_qsl(query, keep_blank_values=True)
    ]
    return f"{request.url.path}?{urlencode(pairs, safe='[]')}"


def access_line(request: Request, status: int, started: float) -> None:
    """One line per request, to stdout, for `docker logs` (docs/deploy.md).

    The time is the container's own local time, so set TZ where it runs; how
    long it took, then the signed-in person's email, or "-" for a public route
    or a call that never got that far.
    """
    email = getattr(request.state, "user_email", None) or "-"
    access_logger.info(
        '%s %s "%s %s" %s %dms %s',
        datetime.now().astimezone().isoformat(timespec="seconds"),
        client_address(request),
        request.method,
        logged_target(request),
        status,
        round((time.perf_counter() - started) * 1000),
        email,
    )


class DailyLog(TimedRotatingFileHandler):
    """A log file that turns over at midnight, keeping KEEP_LOG_DAYS older ones named by date (NFR-OPS-06)."""

    def __init__(self, path: Path, delay: bool = False) -> None:
        super().__init__(path, when="midnight", backupCount=KEEP_LOG_DAYS, encoding="utf-8", delay=delay)
        self.setFormatter(logging.Formatter("%(message)s"))

    # The stdlib's midnight rollover misnames and mistimes files across a clock change.
    def computeRollover(self, currentTime: int) -> int:  # noqa: N802, N803 - the stdlib's names
        tomorrow = date.fromtimestamp(currentTime) + timedelta(days=1)  # noqa: DTZ012 - local midnight
        return int(datetime.combine(tomorrow, datetime.min.time()).timestamp())

    def rotation_filename(self, default_name: str) -> str:
        """Named for the last day the file covers; rolloverAt is still that day's end."""
        covered = date.fromtimestamp(self.rolloverAt) - timedelta(days=1)  # noqa: DTZ012
        return f"{self.baseFilename}.{covered:%Y-%m-%d}"


class FailedSignIns(DailyLog):
    """The failed sign-in file (NFR-SEC-11). One per app, so the server writes it whether or not
    main() set up the other files.

    No size cap: every refused sign-in also writes a longer line to access.log, so a cap here would
    not keep a flood off the disk.
    """

    def __init__(self, path: Path) -> None:
        super().__init__(path, delay=True)

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802 - the stdlib's name
        # A refused sign-in still has to be refused: a full disk must not turn a 401 into a 500.
        logging.getLogger(__name__).warning("could not write %s: %s", self.baseFilename, sys.exception())


def record_failed_sign_in(log: FailedSignIns, request: Request, email: str, reason: str) -> None:
    """One line per sign-in that did not open a session (NFR-SEC-11).

    The access log already says a sign-in was refused. This says which address
    tried which account, which is what tells a forgotten password from someone
    working through a list.
    """
    at = datetime.now().astimezone().isoformat(timespec="seconds")
    log.handle(logging.makeLogRecord({"msg": f"{at} {client_address(request)} {email} {reason}"}))
    # Closed after each line, so a test's many apps hold no files open. It opens again on the next.
    log.close()


def log_directory(db_path: str | Path) -> Path:
    """Where the log files live: a logs/ directory beside the database, made if it is not there."""
    directory = Path(db_path).parent / LOGS
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def log_to_files(db_path: str | Path, output: TextIO | None = None) -> None:
    """Also write the access log and our warnings to files under logs/ (NFR-OPS-06).

    Without this the only copy is the container's output, which `docker logs`
    caps and which goes when the container is recreated. The files sit in the
    data directory, so whatever carries that off the machine carries them too
    (NFR-DATA-06).

    Called by main(), not create_app: these loggers are process-wide, and a
    test builds many apps in one process. `output` is where warnings go as
    well as the file; stderr unless a test says otherwise.
    """
    directory = log_directory(db_path)

    # The line already starts with its own time; a DailyLog puts nothing in front of it.
    access_logger.addHandler(DailyLog(directory / ACCESS_LOG))

    shape = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s", DATE_FORMAT)
    # The root logger, so every module's warnings land in both. A level on each handler, not the
    # logger: a record that passed its own logger reaches every ancestor's handlers whatever those
    # loggers are set to, and the libraries under us chatter at INFO. These are for what went wrong.
    #
    # The output too, not only the file, and set up before create_app: the MCP server's
    # constructor calls logging.basicConfig, which does nothing once root has a handler. Left to
    # it, warnings would go to the file and stop reaching `docker logs`.
    for handler in (DailyLog(directory / ERROR_LOG), logging.StreamHandler(output or sys.stderr)):
        handler.setFormatter(shape)
        handler.setLevel(logging.WARNING)
        logging.getLogger().addHandler(handler)


def _trusted_proxy(host: str | None) -> bool:
    """Whether the immediate peer is close enough to us to believe what it says about who is behind it.

    A public peer could put anything in X-Forwarded-For, including a fresh
    address on every request, which would let the found-report rate limit be
    dodged for free (FR-PUB-04). An unparseable host, such as the TestClient's
    "testclient", counts as untrusted.
    """
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.is_loopback or addr.is_private


def client_address(request: Request) -> str:
    """The address a found-report is rate-limited on (FR-PUB-04).

    X-Forwarded-For is trusted only from a loopback or private peer, as in
    deployment behind our own proxy, and then only its last entry: the one the
    proxy appended, not whatever an earlier hop claimed. Anyone else's header
    is ignored and the peer address is used instead.
    """
    host = request.client.host if request.client else None
    if _trusted_proxy(host):
        forwarded = request.headers.get("X-Forwarded-For", "")
        last = forwarded.rsplit(",", 1)[-1].strip()
        if last:
            return last
    return host or "?"


def group_name(conn: sqlite3.Connection) -> str:
    return (derived.get_entity(conn, "setting", "group") or {}).get("name") or ""


def bearer(request: Request) -> str | None:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    return token if scheme.lower() == "bearer" and token else None


def client_of(request: Request) -> accounts.Client:
    """The version header and a device label from the User-Agent (FR-USR-32, NFR-DEP-16)."""
    version = clients.version(request.headers.get(clients.HEADER))
    return accounts.Client(version=version, label=clients.label(request.headers.get("User-Agent"), version))


def by_token(request: Request, conn: sqlite3.Connection) -> Principal | None:
    return accounts.authenticate(conn, bearer(request), seen=client_of(request))


class GearApp(FastAPI):
    """FastAPI with CORS for the iPhone app outside everything else.

    `add_middleware` would put it inside Starlette's error middleware, so an unhandled 500 would
    reach the app with no CORS header, and the app would read a server bug as no signal.
    """

    def build_middleware_stack(self) -> ASGIApp:
        # A bearer header, never a cookie, so no credentials mode.
        return CORSMiddleware(
            super().build_middleware_stack(),
            allow_origins=[APP_ORIGIN],
            allow_methods=["GET", "POST", "PUT", "DELETE"],
            allow_headers=["Authorization", "Content-Type", clients.HEADER],
        )


def create_app(
    db_path: str | Path,
    authenticate: Authenticator = by_token,
    static: str | Path | None = None,
    photos: str | Path | None = None,
) -> FastAPI:
    """`static` is the built client (client/dist). Without it the server is API only, as in development.

    `photos` is the file store (FR-INV-11). By default a directory beside the database, so
    whatever backs up the one backs up the other.
    """
    photo_dir = photo_files.store_dir(db_path, photos)
    # The assistant's endpoint, and the transport it needs running behind it (FR-MCP-01).
    mcp = assistant.Endpoint(db_path, authenticate, photo_dir)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        # Refreshes every feed hourly for as long as the server runs (FR-RES-20). Harmless in
        # tests: a fresh database has no feeds, so each tick finds nothing to fetch, and the
        # thread stops the moment this context manager exits.
        stop_calendar_refresh = calendars.start_background_refresh(db_path)
        # A fresh database has no off-site report, so that check does nothing.
        stop_offsite_check = offsite.start_background_check(db_path)
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            stop_calendar_refresh()
            stop_offsite_check()

    app = GearApp(title="Gear Tracker", lifespan=lifespan)
    app.router.routes.append(assistant.route(mcp))
    failed_sign_ins = FailedSignIns(log_directory(db_path) / FAILED_SIGN_INS)

    # In memory, in this process. One uvicorn worker serves the group, so that is the whole picture.
    found_limits = {
        "address": RateLimit(*FOUND_PER_ADDRESS),
        "code": RateLimit(*FOUND_PER_CODE),
        "all": RateLimit(*FOUND_IN_ALL),
    }
    join_limits = {
        "address": RateLimit(*JOIN_PER_ADDRESS),
        "all": RateLimit(*JOIN_IN_ALL),
    }
    sign_in_limit = RateLimit(*SIGN_IN_PER_ADDRESS)
    forgot_limits = {
        "address": RateLimit(*FORGOT_PER_ADDRESS),
        "email": RateLimit(*FORGOT_PER_EMAIL),
    }

    def db() -> Iterator[sqlite3.Connection]:
        conn = connect(db_path)
        try:
            yield conn
        finally:
            conn.close()

    Db = Annotated[sqlite3.Connection, Depends(db)]  # noqa: N806 - a type alias

    def principal(request: Request, conn: Db) -> Principal:
        p = authenticate(request, conn)
        if p is None:
            raise Unauthorized("sign in first")
        request.state.user_email = accounts.email_or_none(conn, p.user_id)
        return p

    Who = Annotated[Principal, Depends(principal)]  # noqa: N806

    @app.middleware("http")
    async def log_access(request: Request, call_next: RequestResponseEndpoint) -> Response:
        """A line for every request but the health check's; see access_line."""
        if request.url.path == HEALTH_PATH:
            return await call_next(request)
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            # An unhandled exception reaches no exception handler, so without this the requests
            # most worth reading about are the only ones with no line. uvicorn turns it into the
            # 500 the caller gets, which is what the line says.
            access_line(request, 500, started)
            # And the traceback, named with the request that caused it. uvicorn prints its own
            # copy to stderr, but only there: its loggers do not reach ours (see log_to_files).
            logging.getLogger(__name__).exception("%s %s crashed", request.method, logged_target(request))
            raise
        access_line(request, response.status_code, started)
        return response

    def error(status: int, code: str, message: str) -> JSONResponse:
        return JSONResponse({"error": code, "message": message, "server_time": now_ms()}, status_code=status)

    @app.exception_handler(ApiError)
    async def api_error(_request: Request, exc: ApiError) -> JSONResponse:
        return error(exc.status, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0]
        loc = ".".join(str(part) for part in first["loc"] if part != "body")
        return error(400, "bad_request", f"{loc}: {first['msg']}")

    def stamped(payload: dict[str, Any]) -> dict[str, Any]:
        return {**payload, "server_time": now_ms()}

    def posted(conn: sqlite3.Connection, kind: LinkKind, to: str, link: str | None) -> dict[str, Any]:
        """Try to mail a one-time link (FR-USR-15).

        Never fatal. The link is in the reply either way, so a wrong SMTP
        password costs an Admin a copy and paste, not the invite (FR-USR-12).
        """
        if link is None or not mail.configured(conn):
            return {"emailed": False}
        subject, body = mail.link_message(kind, group_name(conn), link)
        try:
            mail.send(conn, to, subject, body)
        except ApiError as exc:
            return {"emailed": False, "mail_error": exc.message}
        return {"emailed": True}

    # --- health -------------------------------------------------------------------

    @app.get(HEALTH_PATH, include_in_schema=False)
    def health(conn: Db) -> dict[str, Any]:
        """What the container's health check asks (NFR-OPS-05).

        It opens the database, because an unreachable database is the failure
        worth catching; the old check read index.html, which did that by
        accident. Left out of the access log.
        """
        conn.execute("SELECT 1").fetchone()
        return {"ok": True}

    # --- sync ---------------------------------------------------------------------

    @app.get("/sync/bootstrap")
    def bootstrap(conn: Db, who: Who) -> dict[str, Any]:
        return sync.bootstrap(conn, who)

    @app.post("/sync/push")
    def push(request: Request, conn: Db, who: Who, body: Annotated[Any, Body()]) -> dict[str, Any]:
        result = sync.push(conn, who, body)
        if not who.active:
            # A deactivated account's device may push until its session is revoked; the first push
            # that lands revokes it (FR-OFF-06). Two pushes in flight at once can both land.
            accounts.sign_out(conn, bearer(request) or "")
        return result

    @app.get("/sync/pull")
    def pull(
        conn: Db,
        who: Who,
        since: Annotated[int, Query(ge=0)],
        log: Annotated[str | None, Query()] = None,
        snapshot: Annotated[int | None, Query(ge=0)] = None,
    ) -> dict[str, Any]:
        return sync.pull(conn, who, since, log=log, snapshot=snapshot)

    # --- history -----------------------------------------------------------------

    def _entity_type(entity_type: str) -> str:
        if entity_type not in events.ENTITY_TYPES:
            raise BadRequest(f"entity_type must be one of {', '.join(sorted(events.ENTITY_TYPES))}")
        return entity_type

    @app.get("/history/{entity_type}/{entity_id}")
    def history(conn: Db, _who: Who, entity_type: str, entity_id: str) -> dict[str, Any]:
        """One entity's whole slice of the log, in replay order (FR-INV-31).

        A device keeps 90 days (NFR-DATA-03); the server keeps everything. The
        events are shaped as pull sends them, so the screen that renders what
        the device holds renders this without knowing the difference. A merged
        duplicate is its own entity, so a reader that follows the pointer asks
        again for that id.
        """
        _require_active(_who)
        return stamped(
            {"events": [asdict(e) for e in events.in_replay_order(conn, _entity_type(entity_type), entity_id)]}
        )

    @app.get("/history/{entity_type}")
    def history_of_type(conn: Db, _who: Who, entity_type: str) -> dict[str, Any]:
        """Every event of one kind, in replay order. The repair report reads its whole record this way."""
        _require_active(_who)
        return stamped({"events": [asdict(e) for e in events.in_replay_order(conn, _entity_type(entity_type))]})

    # --- audit (Admins) ------------------------------------------------------------

    @app.get("/audit")
    def audit(
        conn: Db,
        who: Who,
        type: Annotated[str | None, Query()] = None,
        actor: Annotated[str | None, Query()] = None,
        entity_type: Annotated[str | None, Query()] = None,
        first: Annotated[date | None, Query(alias="from")] = None,
        last: Annotated[date | None, Query(alias="to")] = None,
        item: Annotated[str | None, Query()] = None,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> dict[str, Any]:
        """The whole log for an Admin, newest first, filtered (FR-USR-24).

        `from` and `to` are calendar days where the group is, both inclusive.
        `item` narrows to one item and what hangs off it (FR-USR-37).
        One page at a time: `more` says whether another follows this offset.
        The first page also lists `actors`, everyone the Person filter offers (FR-USR-36).
        """
        accounts._require_admin(who)
        scope = None
        if item:
            state = derived.snapshot(conn)
            if item not in (state.get("item") or {}):
                raise NotFound("no such item")
            scope = derived.item_scope(conn, state, item)
        page, more = events.audit_page(
            conn,
            type=type,
            actor_id=actor,
            entity_type=entity_type,
            first=first,
            last=last,
            item=scope,
            offset=offset,
        )
        body: dict[str, Any] = {"events": [asdict(e) for e in page], "more": more}
        if offset == 0:
            body["actors"] = events.actors(conn)
        return stamped(body)

    # --- auth ----------------------------------------------------------------------

    def session_response(session: accounts.Session) -> dict[str, Any]:
        return stamped({"token": session.token, "user": session.user})

    @app.post("/auth/sign-in")
    def sign_in(request: Request, conn: Db, body: accounts.SignIn) -> dict[str, Any]:
        """Only refused attempts count toward the address's limit, so a hall on one Wi-Fi can all sign in
        (NFR-SEC-18). The attempt is counted before the password is checked, so parallel guesses cannot
        all pass, and given back when it turns out not to be a wrong password or a lock."""
        now = now_ms()
        address = client_address(request)
        try:
            if not sign_in_limit.allow(address, now):
                wait = accounts.wait_text(sign_in_limit.wait_ms(address, now))
                raise TooMany(f"Too many attempts from this network. Try again in {wait}.")
            try:
                session = accounts.sign_in(conn, body, now, address, client_of(request))
            except Unauthorized, Locked:
                raise
            except BaseException:
                sign_in_limit.refund(address, now)
                raise
            sign_in_limit.refund(address, now)
            return session_response(session)
        except ApiError as exc:
            # Lowercased, the way the lookup is, so counting attempts per account is a sort.
            record_failed_sign_in(failed_sign_ins, request, body.email.lower(), exc.code)
            raise

    @app.post("/auth/redeem")
    def redeem(request: Request, conn: Db, body: accounts.Redeem) -> dict[str, Any]:
        return session_response(accounts.redeem(conn, body, client=client_of(request)))

    @app.post("/auth/forgot-password")
    def forgot_password(request: Request, conn: Db, body: accounts.ForgotPassword) -> dict[str, Any]:
        """Mail a reset link to whoever has this email (FR-USR-45). The same reply for every email
        (NFR-SEC-36): everything that depends on the account happens off this thread."""
        group = derived.get_entity(conn, "setting", "group") or {}
        if not mail.configured(conn) or not group.get("code_url"):
            raise Conflict("This group cannot mail reset links. Ask an Admin for one.")
        now = now_ms()
        address = client_address(request)
        email = body.email.lower()
        by_address, by_email = forgot_limits["address"], forgot_limits["email"]
        # Both checked before either records, so a refusal by one does not spend the other.
        if not by_address.would_allow(address, now):
            wait = accounts.wait_text(by_address.wait_ms(address, now))
            raise TooMany(f"Too many reset requests from this network. Try again in {wait}.")
        if not by_email.would_allow(email, now):
            wait = accounts.wait_text(by_email.wait_ms(email, now))
            raise TooMany(
                f"Too many reset requests for this email. Try again in {wait}. "
                "Check your mail for an earlier link, or ask an Admin."
            )
        by_address.record(address, now)
        by_email.record(email, now)
        accounts.forgot_password(conn, email, now)
        return stamped({})

    @app.post("/join")
    def do_join(request: Request, conn: Db, body: accounts.Join) -> dict[str, Any]:
        """Whoever opens a standing join link makes their own account (FR-USR-19).

        Unauthenticated, like a found report, so it is rate-limited the same way (FR-PUB-04's
        pattern, not its numbers): per address, and in total.
        """
        now = now_ms()
        address = client_address(request)
        if not (join_limits["address"].would_allow(address, now) and join_limits["all"].would_allow("all", now)):
            raise TooMany("too many join attempts; try again later")
        join_limits["address"].record(address, now)
        join_limits["all"].record("all", now)
        return session_response(accounts.join(conn, body, now, client_of(request)))

    @app.post("/auth/sign-out")
    def sign_out(request: Request, conn: Db, _who: Who) -> dict[str, Any]:
        accounts.sign_out(conn, bearer(request) or "")
        return stamped({})

    # --- assistants ------------------------------------------------------------------------

    @app.post("/assistant/connect")
    def connect_assistant(conn: Db, who: Who, request: Request) -> dict[str, Any]:
        """A token for an MCP client, minted by whoever is signed in (FR-MCP-01).

        Shown once, like an invite link. It is a device session, so it is in the
        user's device list and revoked the same way (FR-MCP-02).
        """
        device_id, session = accounts.connect_assistant(conn, who, bearer(request) or "")
        return stamped({"token": session.token, "device_id": device_id, "path": assistant.MCP_PATH})

    # --- users (Admins) ------------------------------------------------------------------

    @app.get("/users")
    def users(conn: Db, who: Who) -> dict[str, Any]:
        accounts._require_admin(who)
        return stamped({"users": accounts.list_users(conn)})

    @app.post("/users/invite")
    def invite(conn: Db, who: Who, body: accounts.Invite) -> dict[str, Any]:
        user_id, token = accounts.invite(conn, who, body)
        link = body.link.replace("TOKEN", token) if body.link else None
        return stamped({"user_id": user_id, "token": token, **posted(conn, "invite", str(body.email), link)})

    @app.post("/users/{user_id}/edit")
    def edit_user(conn: Db, who: Who, user_id: str, body: accounts.UserEdit) -> dict[str, Any]:
        accounts.edit_user(conn, who, user_id, body)
        return stamped({"user": accounts.get_user(conn, user_id)})

    @app.post("/users/{user_id}/role")
    def set_role(conn: Db, who: Who, user_id: str, body: accounts.RoleChange) -> dict[str, Any]:
        accounts.set_role(conn, who, user_id, body.role)
        return stamped({"user": accounts.get_user(conn, user_id)})

    @app.post("/users/{user_id}/deactivate")
    def deactivate(conn: Db, who: Who, user_id: str) -> dict[str, Any]:
        accounts.deactivate(conn, who, user_id)
        return stamped({"user": accounts.get_user(conn, user_id)})

    @app.post("/users/{user_id}/reactivate")
    def reactivate(conn: Db, who: Who, user_id: str) -> dict[str, Any]:
        accounts.reactivate(conn, who, user_id)
        return stamped({"user": accounts.get_user(conn, user_id)})

    @app.post("/users/{user_id}/unlock")
    def unlock(conn: Db, who: Who, user_id: str) -> dict[str, Any]:
        """End a sign-in lock early (FR-USR-29)."""
        accounts.unlock(conn, who, user_id)
        return stamped({"user": accounts.get_user(conn, user_id)})

    @app.post("/users/{user_id}/reset-link")
    def reset_link(conn: Db, who: Who, user_id: str, body: accounts.ResetRequest | None = None) -> dict[str, Any]:
        token = accounts.reset_link(conn, who, user_id)
        link = body.link.replace("TOKEN", token) if body and body.link else None
        return stamped({"token": token, **posted(conn, "reset", accounts.email_of(conn, user_id), link)})

    @app.get("/users/{user_id}/devices")
    def devices(conn: Db, who: Who, user_id: str) -> dict[str, Any]:
        return stamped({"devices": accounts.list_devices(conn, who, user_id)})

    @app.post("/users/{user_id}/devices/{device_id}/revoke")
    def revoke_device(conn: Db, who: Who, user_id: str, device_id: str) -> dict[str, Any]:
        """One device, not the person (FR-USR-14).

        Anyone can do it for their own account; an Admin, for anyone (FR-USR-17).
        """
        return stamped({"devices": accounts.revoke_device(conn, who, user_id, device_id)})

    @app.post("/me/deactivate")
    def deactivate_self(request: Request, conn: Db, who: Who) -> dict[str, Any]:
        """Delete my account (FR-USR-25). Anyone signed in, for themself only."""
        accounts.deactivate_self(conn, who, bearer(request) or "")
        return stamped({})

    # --- notifications (anyone signed in) ---------------------------------------------------

    @app.get("/me/notifications")
    def get_notifications(conn: Db, who: Who) -> dict[str, Any]:
        _require_active(who)
        return stamped({"categories": notify.get(conn, who.user_id), "mail_configured": mail.configured(conn)})

    @app.put("/me/notifications")
    def set_notifications(conn: Db, who: Who, body: notify.Preferences) -> dict[str, Any]:
        _require_active(who)
        categories = notify.set_categories(conn, who.user_id, body)
        return stamped({"categories": categories, "mail_configured": mail.configured(conn)})

    # --- join links (Admins) ---------------------------------------------------------------

    @app.post("/join-links")
    def create_join_link(conn: Db, who: Who, body: accounts.CreateJoinLink) -> dict[str, Any]:
        """A standing link and its QR (FR-USR-19). The URL is built here, from the app's own
        template, the same way an invite link is; the QR is drawn from it so nothing else can
        carry the bearer token that an `<img src>` would need."""
        made = accounts.create_join_link(conn, who, body)
        url = body.link.replace("TOKEN", made["token"]) if body.link else None
        return stamped({**made, "url": url, "qr_svg": labels.qr_svg(url) if url else None})

    @app.get("/join-links")
    def join_links(conn: Db, who: Who) -> dict[str, Any]:
        return stamped({"links": accounts.list_join_links(conn, who)})

    @app.post("/join-links/{link_id}/label")
    def label_join_link(conn: Db, who: Who, link_id: str, body: accounts.RenameJoinLink) -> dict[str, Any]:
        accounts.rename_join_link(conn, who, link_id, body.label)
        return stamped({"links": accounts.list_join_links(conn, who)})

    @app.post("/join-links/{link_id}/revoke")
    def revoke_join_link(conn: Db, who: Who, link_id: str) -> dict[str, Any]:
        accounts.revoke_join_link(conn, who, link_id)
        return stamped({"links": accounts.list_join_links(conn, who)})

    # --- mail (Admins) --------------------------------------------------------------------

    @app.get("/mail")
    def mail_settings(conn: Db, who: Who) -> dict[str, Any]:
        accounts._require_admin(who)
        return stamped({"mail": mail.describe(conn)})

    @app.put("/mail")
    def set_mail(conn: Db, who: Who, body: mail.MailSettings) -> dict[str, Any]:
        accounts._require_admin(who)
        mail.save(conn, body)
        return stamped({"mail": mail.describe(conn)})

    @app.delete("/mail")
    def clear_mail(conn: Db, who: Who) -> dict[str, Any]:
        """Stop sending. Links go back to being copied by hand (FR-USR-12)."""
        accounts._require_admin(who)
        mail.forget(conn)
        return stamped({"mail": None})

    @app.post("/mail/test")
    def test_mail(conn: Db, who: Who) -> dict[str, Any]:
        """To the Admin\'s own address, so a wrong password is found now rather than at a reset (FR-USR-16)."""
        accounts._require_admin(who)
        to = accounts.email_of(conn, who.user_id)
        subject, body = mail.test_message(group_name(conn))
        mail.send(conn, to, subject, body)
        return stamped({"sent_to": to})

    # --- calendars (Admins) ---------------------------------------------------------------

    @app.get("/calendars")
    def list_calendars(conn: Db, who: Who) -> dict[str, Any]:
        """Feeds an Admin has added, with a redacted URL (FR-RES-20, NFR-SEC-10)."""
        accounts._require_admin(who)
        return stamped({"feeds": calendars.list_feeds(conn)})

    @app.post("/calendars")
    def add_calendar(conn: Db, who: Who, body: calendars.FeedInput) -> dict[str, Any]:
        """Add a feed and fetch it once right away, so a bad URL shows up immediately."""
        accounts._require_admin(who)
        return stamped({"feed": calendars.add_feed(conn, body)})

    @app.delete("/calendars/{feed_id}")
    def remove_calendar(conn: Db, who: Who, feed_id: str) -> dict[str, Any]:
        accounts._require_admin(who)
        calendars.remove_feed(conn, feed_id)
        return stamped({})

    @app.post("/calendars/refresh")
    def refresh_calendars(conn: Db, who: Who) -> dict[str, Any]:
        """The Refresh now button: fetch every feed again, on the spot."""
        accounts._require_admin(who)
        return stamped({"feeds": calendars.refresh_all(conn)})

    # --- backups (Admins) -----------------------------------------------------------------

    @app.get("/backups")
    def backups(conn: Db, who: Who) -> dict[str, Any]:
        """The last off-site copy, and who hears when they stop (FR-SET-15 to FR-SET-17)."""
        accounts._require_admin(who)
        return stamped({"backups": offsite.describe(conn)})

    @app.put("/backups")
    def set_backups(conn: Db, who: Who, body: offsite.OffsiteSettings) -> dict[str, Any]:
        accounts._require_admin(who)
        return stamped({"backups": offsite.save(conn, body)})

    # --- codes ----------------------------------------------------------------------------

    @app.post("/codes/sheets")
    def code_sheets(conn: Db, who: Who, body: SheetRequest) -> Response:
        """Print a batch of unassigned codes (FR-TAG-02). Admins only."""
        accounts._require_admin(who)
        group = derived.get_entity(conn, "setting", "group") or {}
        if not group.get("name") or not group.get("code_url") or not group.get("contact"):
            # Every sticker is a public page from the moment it goes on gear, and a
            # public page with no way to reach us is no use to a finder (FR-PUB-01).
            raise Conflict("set the group name, site address and contact in Settings first")
        made = codes.create_codes(conn, who.user_id, body.sheets * labels.LAYOUTS[body.layout].labels_per_sheet)
        pdf = labels.sheet(made, group["code_url"], body.layout)
        return Response(
            content=pdf,
            media_type="application/pdf",
            headers={"Content-Disposition": 'attachment; filename="codes.pdf"'},
        )

    @app.get("/codes/{code}")
    def code(conn: Db, _who: Who, code: str) -> dict[str, Any]:
        _require_active(_who)
        if not codes.is_code(code):
            raise BadRequest("not a code")
        state = codes.resolve(conn, code)
        if state is None:
            raise NotFound("not one of our codes")
        return stamped({"code": code, "item_id": state.get("item_id")})

    # --- photos ----------------------------------------------------------------------------

    @app.put("/photos/{photo_id}")
    async def put_photo(
        request: Request, conn: Db, who: Who, photo_id: str, entity_type: str, entity_id: str
    ) -> dict[str, Any]:
        """A device sends the bytes with an id it made; the server keeps the file and records the event (FR-INV-11).

        Idempotent on the id, like push: a retry after a dropped connection finds the upload
        already on the log and writes nothing.
        """
        if not who.active:
            raise Deactivated("this account has been deactivated")
        content_type = request.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if photo_files.already(conn, photo_id, entity_type, entity_id, content_type):
            return stamped({})
        declared = request.headers.get("Content-Length")
        if declared is not None and declared.isdigit() and int(declared) > photo_files.MAX_BYTES:
            raise TooLarge(photo_files.TOO_LARGE)
        data = await request.body()
        photo_files.save(conn, photo_dir, who.user_id, photo_id, entity_type, entity_id, content_type, data)
        return stamped({})

    @app.get("/photos/{photo_id}")
    def get_photo(_who: Who, photo_id: str) -> FileResponse:
        """Never cached, anywhere: the offline copy stays small (FR-INV-11, NFR-PERF-07)."""
        _require_active(_who)
        if not is_ulid(photo_id):
            raise BadRequest("photo_id must be a ULID")
        path = photo_files.path_of(photo_dir, photo_id)
        if path is None:
            raise NotFound("no such photo")
        return FileResponse(path, media_type=photo_files.content_type_of(path), headers={"Cache-Control": "no-store"})

    # --- public -------------------------------------------------------------------------

    @app.get("/public/codes/{code}")
    def public_code(conn: Db, code: str) -> dict[str, Any]:
        """The one route with no account behind it: what a stranger who scans a sticker sees.

        The group name and how to reach us (FR-PUB-01). The item itself is never
        named: a stranger who scans a sticker must not be able to browse our
        inventory that way (NFR-SEC-03).
        """
        if not codes.is_code(code):
            raise BadRequest("not a code")
        state = codes.resolve(conn, code)
        if state is None:
            raise NotFound("not one of our codes")
        group = derived.get_entity(conn, "setting", "group") or {}
        return stamped({"group": {"name": group.get("name", ""), "contact": group.get("contact", "")}})

    @app.get("/privacy", include_in_schema=False)
    def privacy_policy(conn: Db) -> HTMLResponse:
        """The privacy policy, with no sign-in (FR-PUB-07). The contact is the address the group's mail is sent from."""
        settings = mail.get(conn)
        text = privacy.page(group_name(conn), settings["from_address"] if settings else None)
        return HTMLResponse(text, headers={"Cache-Control": "no-cache"})

    @app.post("/public/codes/{code}/found")
    def report_found(request: Request, conn: Db, code: str, body: FoundBody) -> dict[str, Any]:
        """A stranger says where our gear is (FR-PUB-02). Written to the log, so it reaches the app (FR-PUB-03).

        The server records the event itself, under the actor `public`. Nothing else about
        the item is read here, and nothing is returned (NFR-SEC-03).
        """
        if not codes.is_code(code):
            raise BadRequest("not a code")
        if body.website:
            # No person sees that field. A bot filled it: say thanks and keep nothing (FR-PUB-04).
            return stamped({})
        state = codes.resolve(conn, code)
        if state is None:
            raise NotFound("not one of our codes")
        now = now_ms()
        address = client_address(request)
        # Checked before any of them records a hit, so a report refused by one limiter does not
        # spend the budget of the others (the address limiter, in particular, is a stranger's own).
        if not (
            found_limits["address"].would_allow(address, now)
            and found_limits["code"].would_allow(code, now)
            and found_limits["all"].would_allow("all", now)
        ):
            raise TooMany("too many reports; try again later")
        found_limits["address"].record(address, now)
        found_limits["code"].record(code, now)
        found_limits["all"].record("all", now)
        events.append_server(
            conn,
            PUBLIC_ACTOR,
            "found_report",
            new_ulid(now),
            "created",
            {"code": code, "item_id": state.get("item_id"), "note": body.note, "contact": body.contact},
            now,
        )
        notify.gear_found(conn, state.get("item_id"), body.note, body.contact)
        return stamped({})

    # --- inventory CSV -----------------------------------------------------------------

    @app.get("/inventory.csv")
    def export_inventory(conn: Db, who: Who) -> Response:
        """A spreadsheet of the whole inventory (FR-RPT-03). Read-only, so any signed-in active person may pull it."""
        _require_active(who)
        text = inventory_csv.export(derived.snapshot(conn))
        return Response(
            content=text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="inventory.csv"'},
        )

    @app.post("/inventory/import/preview")
    async def preview_import(conn: Db, who: Who, request: Request) -> dict[str, Any]:
        """What a file would do, without writing it (FR-SET-11). Admins only."""
        accounts._require_admin(who)
        body = await request.body()
        if not body:
            raise BadRequest("the file is empty")
        plan = inventory_csv.plan(derived.snapshot(conn), body.decode("utf-8"))
        return stamped(plan.summary())

    @app.post("/inventory/import")
    async def do_import(conn: Db, who: Who, request: Request) -> dict[str, Any]:
        """Write a file's adds and changes as the Admin who ran it (FR-SET-11)."""
        accounts._require_admin(who)
        body = await request.body()
        if not body:
            raise BadRequest("the file is empty")
        return stamped(inventory_csv.apply(conn, body.decode("utf-8"), who.user_id))

    if static is not None:
        serve_client(app, Path(static), db)
    return app


class SheetRequest(Strict):
    sheets: Annotated[int, Field(ge=1, le=10)] = 1
    layout: labels.LayoutName = "standard"


class FoundBody(Strict):
    """What a finder types. `website` is a honeypot: no person sees the field, so anything in it is a bot."""

    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    contact: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""
    website: str = ""


def manifest(file: Path, group: str) -> JSONResponse:
    """The name under the home-screen icon is the group's, and the group is a setting (NFR-DEP-06).

    The build cannot know it, so it is written in here. Never cached: a group
    that renames itself should see the new name on the next install.
    """
    body = json.loads(file.read_text())
    if group:
        body["name"] = body["short_name"] = f"{group} Gear"
    return JSONResponse(body, media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})


def index_html(file: Path, group: str) -> Response:
    """The home-screen title is read from this file at install, so the group's name has to be in it (NFR-DEP-06)."""
    text = file.read_text()
    if group:
        # A function, not a template: a group name is free text and may hold a backslash.
        text = re.sub(
            r'(<meta name="apple-mobile-web-app-title" content=")[^"]*(")', lambda m: f"{m[1]}{group} Gear{m[2]}", text
        )
        text = re.sub(r"(<title>).*?(</title>)", lambda m: f"{m[1]}{group} · Gear Tracker{m[2]}", text)
    return HTMLResponse(text, headers={"Cache-Control": "no-cache"})


def serve_client(app: FastAPI, root: Path, db: Callable[[], Iterator[sqlite3.Connection]]) -> None:
    """Files from the build, and index.html for anything else so the client owns its own routes."""
    root = root.resolve()
    index = root / "index.html"
    Conn = Annotated[sqlite3.Connection, Depends(db)]  # noqa: N806

    @app.get("/{path:path}", include_in_schema=False)
    def client(path: str, conn: Conn) -> Response:
        target = (root / path).resolve()
        if path and target.is_file() and target.is_relative_to(root):
            if target.name == "manifest.webmanifest":
                return manifest(target, group_name(conn))
            if target.name != "index.html":
                return FileResponse(target)
        return index_html(index, group_name(conn))


def main(argv: list[str] | None = None) -> int:
    """Run the server for development. Deployment is M9's problem."""
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="Serve Gear Tracker.")
    parser.add_argument("--db", required=True, help="path to the SQLite file")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--static", help="serve the built client from this directory")
    parser.add_argument("--photos", help="where photos are kept; default is a photos/ directory beside the database")
    args = parser.parse_args(argv)
    log_to_files(args.db)
    uvicorn.run(
        create_app(args.db, static=args.static, photos=args.photos), host=args.host, port=args.port, access_log=False
    )
    return 0
