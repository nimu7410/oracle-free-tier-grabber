# oracle-free-tier-grabber

Retries `LaunchInstance` against OCI until Always-Free A1.Flex capacity appears
in `ap-mumbai-1`, then opens a GitHub issue with the public IP.

Runs on a schedule via GitHub Actions. See `.github/workflows/launch.yml`.
