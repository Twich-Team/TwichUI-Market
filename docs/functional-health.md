# Market functional health

| Surface | Access | Meaning |
| --- | --- | --- |
| `/api/v1/health/live` | Probe | The HTTP process can answer. |
| `/api/v1/health/ready` and `/api/v1/health` | Probe | The API can query the application schema. The latter preserves the existing response contract. |
| `/api/v1/admin/operational-health` | Administrator browser session | Functional checks, timestamps, counts and remediation guidance. |

Set `MARKET_OPERATIONAL_SAMPLER=true` on the production API only. The
sampler runs every five minutes, performs read-only bounded queries, and
atomically replaces its container-local report. Requests read the cached
report. The existing Ops publisher reads that same report through the pinned
VM management channel with `docker exec market-private-api-1 python -m
market.operational_health`. The publisher exposes a status summary to Ops and
keeps application diagnostics behind administrator access. The report
expires after 15 minutes.

| Component | Warning / critical thresholds | First action |
| --- | --- | --- |
| Auction collection | One failure or accepted upstream publication at least 90 minutes old / four consecutive failures or publication age at least three hours. Thresholds also respect configured polling intervals. | Inspect the house validation counters and compare the accepted upstream timestamp with the provider. |
| Enrichment | Name or available artwork coverage below 99%, or unresolved artwork above 1% with a five-item floor. Confirmed missing artwork is excluded from the available-artwork denominator. | Check provider responses, retry times and persistent backlog. |
| Collector | Current cgroup memory at 80% / at 95% or an increased OOM kill count. Samples more than 15 minutes old are unknown. Lifetime peaks remain visible for investigation. | Check cgroup counters and container memory events. |
| Archive | Scheduled job failure or age beyond schedule plus two hours / age at least two schedule intervals. | Check the private backup manager and NAS capacity. |
| Restore | Latest attempt failed or verification expires within four hours / verification has expired. | Verify a current off-VM restore and check capacity before retention runs. |
| Retention | Paused, failed, interrupted or overdue. Completion remains current for 30 hours on the daily schedule. A budgeted pass records progress. | Check the most recent execution, policy authorization and recovery receipt. |
| Storage | Below warning headroom / below required capacity. Database capacity comes from the hourly storage monitor, with warning below 4 GiB and critical below 2 GiB of free space. | Review the capacity decision, database growth and storage budgets. |

House 114 is polled every five minutes and usually publishes hourly.
Conditional unchanged checks are expected. Successful HTTP transport alone does
not move the accepted upstream timestamp. Missing or expired evidence reports
`unknown`, and confirmed component faults still appear in the overall state.
The overview keeps one attention entry per component and clears it on recovery.
Temporary upstream failures do not affect orchestrator health or restart policy.
