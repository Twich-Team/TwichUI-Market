# Auction collector integrity and performance

## Publication policy

A verified feed is a complete set of asking-price observations. The upstream
auction ID identifies one listing within a feed. Identical records with the same
ID contribute one listing, with the original quantity and price. Equality
covers every JSON source field and is independent of JSON object-key order.
The accepted listing digest still uses canonical normalized rows in auction-ID
order, which keeps content hashes and existing snapshot references compatible.

Conflicting records with the same ID, malformed listing fields, incomplete
JSON, and missing auction arrays reject the affected source response. Omitting
even one unresolved record can remove an item's sole listing or lowest asking
price. Unified markets retain valid peer captures but defer publishing a
complete market until both feeds can be matched. Legacy markets keep the last
valid observation and store an error receipt. Until a valid replacement is
received, the published quantity, listing count, statistics, and history
remain available from that observation.

The collector records the validation outcome and counts for identical
duplicates, conflicting alternatives, malformed listing records, and scanned
records withheld from a rejected source response. Counts for historical runs
and checks that did not inspect a body can be blank. A malformed or truncated
JSON envelope cannot establish the number of unseen records. Raw feed captures
remain available where the market already uses unified collection. Legacy
collection retains published rows and raw payload hashes, but its rejected
response body is not stored.

Snapshot rows, summaries, the observation and the market freshness markers
become visible together at transaction commit. The worker's global PostgreSQL
advisory transaction lock also prevents replicas or simultaneously due auction
houses from parsing and writing in parallel. Losing the process before commit
releases the lock and rolls the transaction back. The next worker retries
under the persisted schedule.

## Schedule and freshness

House 114 uses a five-minute conditional check. The Forever feed publishes
roughly hourly, so a steady hour normally includes one new publication and
around eleven unchanged checks. The audit's 632 unchanged checks for 60
accepted ingestions are consistent with that relationship. A 304 updates
check availability and can reference the previously accepted snapshot. Market
freshness uses the upstream Last-Modified timestamp. Unified coverage uses
the older of the two feed timestamps.

A failed fetch or validation retains the accepted validators and upstream
timestamp. The recovery attempt omits validators so an anomalous newer
response cannot be hidden by a conditional cache hit. A 304 during this
unconditional recovery is a failure and leaves the last accepted observation
in place. Exponential backoff starts at five minutes. A rejected HTTP 200
snapshot body retries within 30 minutes, so a conflict cannot schedule
past the next expected hourly publication. Transport, HTTP rate limits and
capacity failures keep their existing backoff, including Retry-After values
up to one day. The existing network read timeout remains 45 seconds.
Other configured auction houses use the same record policy and
serialization. Only house 114 was enabled in the initial production review.

The verified Market mapping exposes the current active-auction set only.
Preserve retained Market observations and use recoverable original captures
only when their source and timestamps can be established.

[Blizzard publication timestamp documentation](https://us.forums.blizzard.com/en/blizzard/t/world-of-warcraft-api-update-visions-of-nzoth/3461) ·
[Forever endpoint and observed cadence](https://wowdb.dev/forever-api)

## Isolated benchmark

The non-unified worker was exercised against PostgreSQL 17.12 and Python 3.12
with synthetic auctions using the observed shape, 5,921 item IDs and
approximately 30,000 item variants. The run included response validation,
normalization, row insertion, summary insertion and transaction commit. The
comparison used the same fixture bytes for both revisions. Collector process
RSS excludes the database process and cgroup file cache.

| Incoming records | Result | Baseline peak RSS | Candidate peak RSS | Baseline wall / CPU | Candidate wall / CPU |
| ---: | --- | ---: | ---: | ---: | ---: |
| 197,342 including one identical duplicate | Old rejected. New published 197,341 unique rows | 272.05 MiB | 203.67 MiB | 0.726 / 0.723 s, rejected | 8.647 / 6.858 s |
| 200,000 unique (20,948,219 bytes) | Both published 200,000 | 327.59 MiB | 205.91 MiB | 6.826 / 4.940 s | 9.006 / 7.009 s |
| 300,000 including one identical duplicate (31,473,221 bytes) | New published 299,999 unique rows | Above old admission cap | 255.47 MiB | — | 12.837 / 10.150 s |

The 200,000-row candidate reduced peak process RSS by 37 percent. Streaming
and full-record duplicate checks cost about two seconds more CPU. The
300,000-row stress case used 128.53 MiB less process RSS than the 384 MiB
production cgroup memory limit. The 32 MiB request limit remains in place
alongside the tested 300,000-record limit. The record bound counts original
array entries before deduplication. Live cgroup counters and headroom must
be checked separately because other processes and cache contribute to
cgroup usage. No memory allocation increase is required for the measured
workload.

A separate repeat put the collector process in a transient cgroup with the
exact 402,653,184-byte production limit. The 300,000-record response again
published 299,999 listings. Cgroup `memory.peak` was 248,369,152 bytes
(236.86 MiB), with zero limit hits, OOM events, or OOM kills. The cycle took
13.172 seconds. Streaming validation and deduplication took 4.628 seconds,
content hashing 0.969 seconds, raw insertion 6.793 seconds, grouping 0.033
seconds and statistic calculation plus insertion 0.675 seconds.

A dense single-feed variant of the stress fixture gave 299,999 unique
auctions distinct item variants and recorded a 322.18 MiB cgroup peak in
20.593 seconds. A unified-market stress run combined that fixture with
300,000 distinct commodity item variants. It published 599,999 listings
and matching statistic counts in 148.858 seconds. Cgroup peak was
360,116,224 bytes (343.43 MiB) against the same 384 MiB ceiling, with zero
limit hits, OOM events or OOM kills. Large unified captures are replayed
sequentially and their overlap and coverage checks use bounded indexed
database batches. Only house 114's single auction feed was enabled in
production at the initial review.

Run the production-shaped tests in an isolated market_test database with
the normal backend migrations and dependencies installed.

```bash
pytest -q tests/test_collector_performance.py
MARKET_COLLECTOR_TEST_LISTINGS=299999 pytest -q tests/test_collector_performance.py
```

## Deployment and diagnosis

Apply additive migration `collector_20261213` before replacing the API or
collector images. Roll back by pinning the previous verified images through
Komodo and retaining the additive schema. Confirm a recoverable backup
before rollout. No schema downgrade is needed for image rollback.

Use CollectionRun validation, HTTP status, payload size, elapsed seconds and
memory evidence before scheduling a separate diagnostic fetch. The process
peak and cgroup peak are lifetime high-water marks. Compare successive cgroup
`memory.events` counters to identify new limit hits or OOM kills. Structural
or performance probes against full payloads belong in an isolated validation
process. Keep the ordinary collector cgroup reserved for collection.

After rollout, verify that a live 200 publishes a snapshot with the upstream
timestamp, query stored listing and statistic counts for the same snapshot,
and check subsequent unchanged and collected cycles. A continuing conflict
needs the old snapshot and error receipt preserved while the upstream source
is checked. Repeated capacity failures need a new isolated profile against
captured response sizes and variant density before increasing limits.
