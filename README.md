# oracle-free-tier-grabber

Retries `LaunchInstance` against OCI until Always-Free A1.Flex capacity appears
in `ap-mumbai-1` AD-1, then opens a GitHub issue with the public IP and disables
its own schedule.

Target shape: `VM.Standard.A1.Flex`, 2 OCPU / 12 GB / 50 GB boot,
Canonical Ubuntu 24.04 Minimal aarch64.

## Setup

```bash
gh auth login
./setup-github.sh          # creates the repo and pushes the six secrets
```

Then watch it:

```bash
gh run list --workflow=grab-free-instance
```

## Secrets used

| Secret | Source |
|---|---|
| `OCI_USER`, `OCI_FINGERPRINT`, `OCI_TENANCY`, `OCI_REGION` | `Config file.txt` |
| `OCI_KEY` | your OCI API private key (`.pem`) |
| `SSH_PUB_KEY` | `ssh-key-2026-08-24.key.pub` |

Nothing sensitive is committed - the `.pem`, `.key`, and config file are all
gitignored.

## Caveats

- **Repo must be public** for unlimited Actions minutes. Private repos get
  2000 min/month, which this schedule exhausts in about two days.
- **GitHub disables scheduled workflows after 60 days with no repo activity.**
  If it is still hunting after two months, push any commit to re-arm it.
- Cron is best-effort; GitHub delays scheduled runs when the queue is busy, so
  15-minute ticks may land further apart in practice.
- A1.Flex capacity in Mumbai is scarce. Expect days to weeks, not hours.

## Running locally instead

```bash
python launch.py            # uses ~/.oci/config, retries forever
```
