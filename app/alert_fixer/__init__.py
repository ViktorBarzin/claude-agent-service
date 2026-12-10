"""The alert fixer: an agent run for every firing warning and critical alert.

Design record: infra ``docs/plans/2026-12-10-alert-fixer-design.md``.

The pieces, pure logic first and IO last:

  * ``state``       the record kept on ``/persistent``: one entry per alertname,
                    the run in flight, and the silences and escalations still to
                    send. JSON, written atomically by one writer.
  * ``sources``     reads Prometheus, the Loki ruler and Alertmanager, and joins
                    them into the alerts that are eligible this poll.
  * ``verdict``     parses the agent's verdict block and checks the silence it
                    asks for.
  * ``prompt``      the run's prompt and the escalation's title and body.
  * ``transitions`` the pure state machine: each rule of the plan's table.
  * ``escalation``  the SSH call to ``t3-escalate`` on the devvm.
  * ``loop``        one tick every two minutes, started by ``app.main`` when
                    ``ALERT_FIXER_ENABLED=1``.
  * ``metrics``     the ``/metrics`` text.
"""
