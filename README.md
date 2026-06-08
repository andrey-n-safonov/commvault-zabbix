# commvault-zabbix

Monitoring integration between **Commvault Backup & Recovery** and **Zabbix** via Commvault REST API v2.

Designed to run on a Zabbix server that has direct network access to the CommServer (no proxy needed).

## How it works

- Authenticates to Commvault REST API v2 (`port 81 / SearchSvc / CVWebService.svc`)
- Collects metrics: active jobs, finished jobs (24h), critical events, per-subclient status
- Sends data to Zabbix via `zabbix_sender`
- Supports Zabbix LLD (Low-Level Discovery) for automatic subclient monitoring

## Requirements

- Python 3.9+
- `curl` available in PATH
- `zabbix_sender` available in PATH
- Commvault user with **Master** role (or at least read access to Jobs, Events, Clients)

## Setup

**1. Clone and configure:**
```bash
git clone https://github.com/andrey-n-safonov/commvault-zabbix
cd commvault-zabbix
cp config.ini.example config.ini
# edit config.ini with your CommServer host and credentials
```

**2. Test connectivity:**
```bash
python3 commvault_zabbix.py test
```

**3. Add to cron (every 5 minutes):**
```bash
*/5 * * * * /usr/bin/python3 /opt/commvault-zabbix/commvault_zabbix.py collect
```

**4. Import Zabbix template** from `zabbix_template.yaml` and assign to the host defined in `config.ini → [zabbix] host`.

## Metrics collected

| Key | Description |
|-----|-------------|
| `commvault.jobs.active.count` | Total active (running) jobs |
| `commvault.jobs.active.stale.count` | Active jobs running longer than `stale_job_hours` |
| `commvault.jobs.active.pending.count` | Jobs stuck in Pending state |
| `commvault.jobs.24h.total` | Total finished jobs in last 24h |
| `commvault.jobs.24h.completed` | Successfully completed jobs |
| `commvault.jobs.24h.errors` | Completed with errors |
| `commvault.jobs.24h.failed` | Failed / Killed / Failed to Start |
| `commvault.jobs.24h.success_rate` | Success rate (%) |
| `commvault.events.critical.1h` | Critical events in last 1h |
| `commvault.events.mediaagent_errors.1h` | MediaAgent pipeline failures (30:316) |
| `commvault.events.vcenter_errors.1h` | vCenter-related errors (91:*) |
| `commvault.events.snapshot_nospace.1h` | Snapshot failures due to low disk space (91:146) |
| `commvault.lastjob.status[client,subclient]` | Last job status per subclient (1=OK, 2=Warn, 3=Fail) |
| `commvault.lastjob.elapsed_hours[client,subclient]` | Last job duration |

## Commvault API notes

- API v2 requires password in **base64** encoding
- The token returned already contains the `QSDK ` prefix — use it as-is in `Authtoken` header
- API v4 (`/commandcenter/api/v4`) may not work depending on user capability flags
