# Market artwork recovery

The enrichment worker resolves artwork independently of item names and auction
collection. It uses a stored provider artwork reference when one exists. For
Blizzard it can also use the authenticated Forever item-media endpoint to
discover a reference. Only the metadata request carries provider credentials.
Image downloads use the enrichment proxy with the Market user agent and exact
HTTPS icon paths. Each redirect is checked before use and must stay within
the same artwork provider. Blizzard's legacy regional CDN origins redirect
to the canonical render host. ForeverDB also redirects matching icon paths
on its API origin to its artwork origin. The worker accepts at most three
redirects.

The VM 934 proxy initially rejected the artwork hosts at CONNECT, before
establishing TLS. The correction is in
[home-infrastructure pull request 38](https://github.com/rldiamond/home-infrastructure/pull/38).
On December 13 the corrected proxy returned genuine Blizzard JPEG and
ForeverDB WebP bytes and followed a Blizzard regional redirect through the
proxy. Requests used the Market user agent. ForeverDB returned HTTP 403 for
the Python urllib default user agent in the initial verification probe.

The worker selects uncached items from the latest enabled and verified market
snapshots. It persists a short per-item lease before network activity and
reclaims expired leases on a subsequent tick. Workers share the configured
provider pacing and quotas. Each worker handles one artwork request at a time.
A retry can reuse a previously verified Blizzard media reference and does not
have to request its metadata again.

When a current item has a verified supplemental reference to an asset already
cached for the same provider and region, the worker can reuse the bytes
without a new provider request. It checks the exact source URL, stored digest,
age and available cache capacity, then reuses at most 64 records per tick.
The copied record retains the original upstream validation time and refresh
deadline. The initial production snapshot had 5,303 ForeverDB references to
863 distinct URLs.

| Item artwork state | Evidence and action |
| --- | --- |
| `available` | Validated image bytes and digest are committed. A failed refresh preserves them. |
| `pending` | No verified image yet or provider quota deferred the request. Retry after the lease or provider window. |
| `source_missing` | A supplemental provider returned 404 or 410. Try Blizzard before declaring the asset missing. |
| `missing` | The last eligible provider confirmed HTTP 404 or 410, or a verified media document had no icon. Recheck after seven days for upstream changes. |
| `unavailable` | Transport failure, rate limit, or upstream 5xx response. Retry with exponential backoff from fifteen minutes up to six hours and honor a longer provider `Retry-After`. |
| `error` | Proxy authorization, provider access, unsafe redirect, invalid image, or invalid media response. Inspect the latest media and artwork attempts for the specific cause. Retry is bounded. |
| `budget` | The 32 MiB cache limit blocked this write. Check active-item coverage and cache use before adjusting storage. |

Cache bytes live in PostgreSQL `item_media`, on the same persistent database
storage and in the same backups as Market data. The authenticated API serves
bytes by regional item ID with a content-hash ETag. The catalogue and detail
views can render the icon before the item name is available. Browser requests
use the same-origin Market API.

Measure coverage over distinct base item IDs in the latest production
observations, separately by region. Count rows with nonempty bytes, a positive
byte count and a digest. Report confirmed missing items and pending or failing
items separately. The coverage goal is 99% for items with upstream artwork.
A temporarily failed or untried request remains unresolved when measuring
that goal.

Backfill runs automatically at the existing quotas. At 200 requests per hour,
863 ForeverDB assets would take over four hours if downloading each one once.
Already cached files reduce that work. Marketplace metadata and other
ForeverDB work share the same budget. Track progress, cache size and error
reasons in the authenticated item-enrichment endpoint and Market operational
health.
