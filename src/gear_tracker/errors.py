"""Errors that become HTTP responses. Each carries a status and a short code the client can switch on."""

from __future__ import annotations


class ApiError(Exception):
    status = 500
    code = "error"

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class BadRequest(ApiError):
    status = 400
    code = "bad_request"


class Unauthorized(ApiError):
    status = 401
    code = "unauthorized"


class InviteUsed(Unauthorized):
    """An invite link that already worked. The account exists; sign in instead of joining again."""

    code = "invite_used"


class ResetUsed(Unauthorized):
    """A reset link that already worked, or was replaced by a later one. Sign in, or ask an Admin for a new link."""

    code = "reset_used"


class CommonPassword(BadRequest):
    """A new password on the common-password list (NFR-SEC-22)."""

    code = "common_password"


class Forbidden(ApiError):
    status = 403
    code = "forbidden"


class Deactivated(Forbidden):
    code = "deactivated"


class NotFound(ApiError):
    status = 404
    code = "not_found"


class TooLarge(ApiError):
    status = 413
    code = "too_large"


class Conflict(ApiError):
    status = 409
    code = "conflict"


class TooMany(ApiError):
    status = 429
    code = "rate_limited"


class Locked(TooMany):
    """Too many wrong passwords for this email (NFR-SEC-12). Says how long until it may try again."""

    code = "locked"


class Unavailable(ApiError):
    """The database could not take the write in time. Nothing is refused; the device sends it all again."""

    status = 503
    code = "unavailable"


class Rebootstrap(ApiError):
    """The cursor cannot be honoured. Not silence: the device must start again from a snapshot."""

    status = 410
    code = "re-bootstrap"


class LateEvent(Rebootstrap):
    """An event sorts before one already in the device's snapshot. The device starts again and keeps its history."""

    code = "late-event"
