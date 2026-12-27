# Service graph fixture

`graph.example.json` is a verbatim copy of the shared contract fixture in the
infra repo, `specs/009-service-graph/contracts/graph.example.json`: the body of
`GET /v1/graph` that the Goldmane edge aggregator serves. The aggregator, the
extractor, `homelab edges`, the hook and this prompt all test against it, so
copy it again when the contract changes instead of editing it here.
