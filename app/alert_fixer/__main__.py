"""``python -m app.alert_fixer show [run_id]``: print the fixer's state in the pod.

With a run id it prints only that run: the run if it is in flight, the records
it touched, and its silences and escalations still to send.
"""
import json
import sys

from app.alert_fixer import config
from app.alert_fixer.state import State, StateStore, to_json

USAGE = "usage: python -m app.alert_fixer show [run_id]"


def narrow(state: State, run_id: str) -> dict[str, object]:
    in_flight = state.run if state.run is not None and state.run.run_id == run_id else None
    names = set(in_flight.alertnames if in_flight else [])
    names |= {name for name, rec in state.records.items()
              if any(h.run_id == run_id for h in rec.history)}
    names |= {name for e in state.pending_escalations if e.escalation_id == run_id for name in e.reasons}
    full = to_json(state)
    records = full["records"]
    assert isinstance(records, dict)
    return {
        "run": full["run"] if in_flight else None,
        "records": {name: rec for name, rec in records.items() if name in names},
        "pending_silences": [raw for s, raw in zip(state.pending_silences,
                                                   _items(full, "pending_silences"))
                             if s.run_id == run_id],
        "pending_escalations": [raw for e, raw in zip(state.pending_escalations,
                                                      _items(full, "pending_escalations"))
                                if e.escalation_id == run_id],
    }


def _items(full: dict[str, object], key: str) -> list[object]:
    items = full[key]
    assert isinstance(items, list)
    return items


def main(argv: list[str]) -> int:
    if not argv or argv[0] != "show" or len(argv) > 2:
        print(USAGE, file=sys.stderr)
        return 2
    path = config.from_env().state_path
    try:
        state = StateStore(path).read()
    except FileNotFoundError:
        print(f"no state file at {path}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"state file {path} unreadable: {exc}", file=sys.stderr)
        return 1
    shown: object = narrow(state, argv[1]) if len(argv) == 2 else to_json(state)
    print(json.dumps(shown, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
