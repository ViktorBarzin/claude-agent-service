# GlitchTip fixtures

Responses of the GlitchTip 7.0.0 API the Error bridge reads, saved for the tests.

They are shaped from GlitchTip's own serializers in the running pod
(`/code/apps/issue_events/schema.py`: `IssueSchema`, `IssueStatsResponse`,
`CommentSchema`, all served `by_alias`), with field values taken from real rows
in the `viktor` organization on 2026-12-03 (the `ConnectionRefusedError` of
health is the real one). Ids and times are set so the tests' clock,
2026-12-03 12:00 UTC, splits them into "seen in the last 24 hours" and older.

`issues_tripit.json` carries a forged browser Error on purpose: markdown, HTML,
a mention and an instruction in its message, to prove none of it reaches a title
or an outage issue.

Replace them with live captures once a read-only GlitchTip token exists:
`GET /api/0/projects/viktor/<slug>/issues/?query=is:unresolved&environment=production&sort=-last_seen&limit=100`
and `GET /api/0/organizations/viktor/issues-stats/?groups=<id>&statsPeriod=24h`.
