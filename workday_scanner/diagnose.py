"""Check whether this machine can reach Workday's public jobs API (one request per test tenant)."""

from __future__ import annotations

import asyncio

from .http import BOT_CHALLENGE, RateLimiter, workday_client
from .patterns import WorkdaySite
from .settings import Settings
from .verify import verify_site

TEST_SITES = [
    WorkdaySite("workday", "wd5", "myworkdayjobs", "Workday"),
    WorkdaySite("boeing", "wd1", "myworkdayjobs", "EXTERNAL_CAREERS"),
]


async def run_diagnose(settings: Settings | None = None, client=None) -> list[tuple[str, str]]:
    """Returns [(site label, 'OK (n jobs)' | 'BLOCKED (security check)' | 'ERROR: ...')]."""
    settings = settings or Settings()
    limiter = RateLimiter(settings.rate_per_host, settings.workday_rate, max_pauses=0)  # report, don't wait
    out = []
    async with (client if client is not None else workday_client(settings)) as client:
        for s in TEST_SITES:
            r = await verify_site(client, limiter, s, retries=0)
            label = f"{s.tenant}.{s.wd}/{s.site}"
            if r.ok:
                out.append((label, f"OK ({r.total} jobs)"))
            elif r.error == BOT_CHALLENGE:
                out.append((label, "BLOCKED (Workday security check)"))
            else:
                out.append((label, f"ERROR: {r.error}"))
    return out


def summary(results: list[tuple[str, str]]) -> str:
    lines = [f"{label}: {status}" for label, status in results]
    if all(s.startswith("OK") for _, s in results):
        lines.append("\nWorkday API reachable. Scans and job pulls should work.")
    elif any(s.startswith("BLOCKED") for _, s in results):
        lines.append("\nWorkday is showing a security check to this network. Wait a while and test again; "
                     "if it persists, this network/IP is flagged by Workday.")
    else:
        lines.append("\nCould not reach Workday (check internet connection / firewall).")
    return "\n".join(lines)


def main() -> int:
    print(summary(asyncio.run(run_diagnose())))
    return 0
