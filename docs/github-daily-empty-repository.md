# Daily v2: opt-in empty-repository observation (#337)

The normal Collector and the v1 HTTP client are unchanged. An isolated v2
consumer can supply `EmptyAwareDailyClient(token=...)` in the existing
`client=` argument to `collect_fresh_verified_routes`. Do not wire this client
to a production job or expand an existing token's permissions without a
separate acceptance decision.

Only a `409` on **page 1 of the default-branch commits list for the requested
day** is a candidate. Do not read the rejected response body, even on the REST
TLS fallback. `409` on an Issue/PR endpoint, a branch/SHA-specific query, or
later pagination never establishes an empty result.

1. A fixed authenticated [GraphQL repository query](https://docs.github.com/en/graphql/reference/repos#repository)
   must identify the exact `nameWithOwner` and node ID, report `isEmpty: true`,
   `isLocked: false`, and `defaultBranchRef: null`. A null ref alone is
   insufficient. Reject partial GraphQL data/errors. A repository created less
   than five minutes ago stays pending rather than guessing about initialization.
2. An independent `GET /repos/{owner}/{name}/branches?per_page=1` using the
   same identity must return `200 []`. Missing Contents access, a missing repo
   or a nonempty result is **not** an empty repo.
3. Repeat the fixed query once. The immutable ID and creation time must match,
   and all emptiness checks must still pass. Only then return an empty **commit
   page**; previously collected Issue activity is not discarded.

Each of the three proof observations must have exactly one canonical ASCII
decimal `Content-Length` from 1 through 8192 (no sign or leading zeros),
no transfer encoding or content range, and no content coding other than
a single `identity`. A branch page with a `Link` header is not accepted as
proof of a complete empty listing; links are never followed. The body must
contain exactly that many bytes before JSON is parsed. Unparseable header
blocks, duplicate/comma-list/malformed lengths, missing
framing, chunked or otherwise ambiguous metadata, and truncated representations
stay typed `PENDING`, even when the received prefix is plausible valid JSON;
they never count as zero changes. This is a conservative local qualification,
not a claim about live GitHub response framing.

There are at most three additional requests, each limited to 8 KiB. There is
no proxy, redirect, polling loop, probe retry, token logging or error-body
fallback. Access/identity failures are `BLOCKED`; rate limits, instability,
changed observations and ambiguous metadata fail closed. This evidence describes
an observation interval, not a lock against a push occurring after the final
read. No new CAS receipt or live GitHub canary is implied by a fixture pass.
