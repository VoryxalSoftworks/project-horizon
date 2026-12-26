"""Typed errors of the notifications module. Raise them instead of returning error codes."""

from horizon.core.errors import HorizonError


class NotificationsError(HorizonError):
    """Base of every notifications error; subclasses set a stable `code`."""

    code = "notifications_error"
    status = 400
    title = "Notifications request rejected"


class NotificationNotFound(NotificationsError):
    code = "notification_not_found"
    status = 404
    title = "Notification not found"
