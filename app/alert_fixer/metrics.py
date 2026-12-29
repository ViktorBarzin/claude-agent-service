"""The alert fixer's series for ``GET /metrics`` (C4), in text exposition format."""
from app.alert_fixer.state import State

_STATES = ("queued", "running", "watching", "escalated")
_RUN_RESULTS = ("completed", "failed", "lost")
_ESCALATION_RESULTS = ("ok", "failed", "expired")


def _num(value: float | int | None) -> str:
    return repr(float(value)) if isinstance(value, float) else str(value or 0)


def render(state: State | None, now: float) -> str:
    s = state or State()
    counts = {name: 0 for name in _STATES}
    for rec in s.records.values():
        if rec.state in counts:
            counts[rec.state] += 1
    ready = sum(1 for rec in s.records.values()
                if rec.state == "queued" and rec.eligible
                and (rec.backoff_until is None or rec.backoff_until <= now))
    lines = [
        "# HELP alert_fixer_last_poll_success_timestamp_seconds When a poll last succeeded.",
        "# TYPE alert_fixer_last_poll_success_timestamp_seconds gauge",
        f"alert_fixer_last_poll_success_timestamp_seconds {_num(s.last_poll_success)}",
        "# HELP alert_fixer_last_run_start_timestamp_seconds When a run last started.",
        "# TYPE alert_fixer_last_run_start_timestamp_seconds gauge",
        f"alert_fixer_last_run_start_timestamp_seconds {_num(s.last_run_start)}",
        "# HELP alert_fixer_alerts Alertnames in each state.",
        "# TYPE alert_fixer_alerts gauge",
        *(f'alert_fixer_alerts{{state="{name}"}} {counts[name]}' for name in _STATES),
        "# HELP alert_fixer_ready_alerts Queued alertnames a run could take now (eligible, past backoff).",
        "# TYPE alert_fixer_ready_alerts gauge",
        f"alert_fixer_ready_alerts {ready}",
        "# HELP alert_fixer_runs_total Runs that ended, by result.",
        "# TYPE alert_fixer_runs_total counter",
        *(f'alert_fixer_runs_total{{result="{r}"}} {s.runs_total.get(r, 0)}' for r in _RUN_RESULTS),
        "# HELP alert_fixer_escalations_total Escalation sends over SSH (ok, failed) and escalations dropped unsent (expired).",
        "# TYPE alert_fixer_escalations_total counter",
        *(f'alert_fixer_escalations_total{{result="{r}"}} {s.escalations_total.get(r, 0)}'
          for r in _ESCALATION_RESULTS),
        "# HELP alert_fixer_pending_escalations Escalations not yet taken by the devvm.",
        "# TYPE alert_fixer_pending_escalations gauge",
        f"alert_fixer_pending_escalations {len(s.pending_escalations)}",
    ]
    return "\n".join(lines) + "\n"
