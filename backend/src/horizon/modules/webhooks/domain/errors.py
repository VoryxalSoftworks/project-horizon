"""Typed errors of the webhooks module. Raise them instead of returning error codes."""

from horizon.core.errors import HorizonError


class WebhooksError(HorizonError):
    """Base of every webhooks error; subclasses set a stable `code`."""

    code = "webhooks_error"
    status = 400
    title = "Webhooks request rejected"


class WebhookNotFound(WebhooksError):
    code = "webhook_not_found"
    status = 404
    title = "Webhook not found"


class WebhookLimitReached(WebhooksError):
    code = "webhook_limit_reached"
    status = 409
    title = "Too many webhooks"


class InvalidWebhookUrl(WebhooksError):
    code = "invalid_webhook_url"
    status = 422
    title = "Invalid webhook URL"


class WebhooksUnavailable(WebhooksError):
    """The environment has no key service, so no signing secret can be stored."""

    code = "webhooks_unavailable"
    status = 503
    title = "Webhooks unavailable"
