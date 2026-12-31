"""The burst alert the Error bridge keeps on every server project.

A server project's Errors reach a person through the daily filing, a day late
at worst. The **burst alert** closes that gap: GlitchTip itself posts to Slack
#alerts when a server project has 5 or more events in 10 minutes. Web projects
get none, since anyone can send their events.

The bridge owns exactly one alert per server project, found by its name
(:data:`NAME`). Each run it creates the alert when it is missing and corrects
it when its numbers, environments or recipient differ; any other alert on the
project is someone else's and is never read past its name.

GlitchTip's project alert API (``/code/apps/alerts/api.py`` and ``schema.py``
in the pod), fields camelCase as served ``by_alias``:

  * ``GET projects/<org>/<project>/alerts/`` lists them. A token without
    ``project:write`` sees each recipient URL cut to its host, so the bridge's
    token has ``project:write``;
  * ``POST`` there creates one, ``PUT .../alerts/<id>/`` replaces its fields and
    its recipient list (recipients matched by type and URL, the rest deleted);
  * recipient type ``slack`` posts Block Kit to a Slack incoming webhook.

Pure: the caller reads the alerts and sends the write this module decides.
"""
from dataclasses import dataclass

NAME = "error-bridge burst"
QUANTITY = 5
TIMESPAN_MINUTES = 10
RECIPIENT_TYPE = "slack"


@dataclass(frozen=True)
class Create:
    payload: dict


@dataclass(frozen=True)
class Update:
    alert_id: int
    payload: dict


AlertChange = Create | Update | None


def payload(webhook: str, environment: str) -> dict:
    """The burst alert as GlitchTip's ``ProjectAlertIn`` body."""
    return {
        "name": NAME,
        "quantity": QUANTITY,
        "timespanMinutes": TIMESPAN_MINUTES,
        "uptime": False,
        "environments": [environment],
        "alertRecipients": [{"recipientType": RECIPIENT_TYPE, "url": webhook}],
    }


def _matches(alert: dict, want: dict) -> bool:
    recipients = sorted((str(r.get("recipientType")), str(r.get("url")))
                        for r in alert.get("alertRecipients") or [])
    return (alert.get("quantity") == want["quantity"]
            and alert.get("timespanMinutes") == want["timespanMinutes"]
            and bool(alert.get("uptime")) == want["uptime"]
            and list(alert.get("environments") or []) == want["environments"]
            and recipients == [(RECIPIENT_TYPE, want["alertRecipients"][0]["url"])])


def decide(existing: list[dict], webhook: str, environment: str) -> AlertChange:
    """What to write so the project has the bridge's burst alert, or None."""
    want = payload(webhook, environment)
    ours = sorted((a for a in existing if a.get("name") == NAME), key=lambda a: int(a["id"]))
    if not ours:
        return Create(want)
    if _matches(ours[0], want):
        return None
    return Update(int(ours[0]["id"]), want)
