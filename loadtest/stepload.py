"""Step-up stress shape for locustfile.py: add users in steps until the server breaks.

Each step adds STEP users (35 users ~ 1 checkout/s + its browsing) and holds for STEP_SECONDS.
The run stops at the end of the first step whose rolling p95 is above P95_LIMIT_MS or when the
failure ratio since the start of that step is above FAIL_LIMIT, or after MAX_USERS.

  locust -f loadtest/locustfile.py,loadtest/stepload.py --host http://127.0.0.1:8100 --headless \
      --csv out/stress --csv-full-history

Environment: ARIA_STEP_USERS (35), ARIA_STEP_SECONDS (60), ARIA_STEP_MAX_USERS (1050),
ARIA_STEP_START (70: half of the 140-user peak).
"""
import os

from locust import LoadTestShape

STEP = int(os.environ.get('ARIA_STEP_USERS', '35'))
STEP_SECONDS = int(os.environ.get('ARIA_STEP_SECONDS', '60'))
MAX_USERS = int(os.environ.get('ARIA_STEP_MAX_USERS', '1050'))
START = int(os.environ.get('ARIA_STEP_START', '70'))
P95_LIMIT_MS = 2000
FAIL_LIMIT = 0.01


class StepLoad(LoadTestShape):
    def __init__(self):
        super().__init__()
        self.step = 0
        self.base = (0, 0)  # (requests, failures) at the start of the current step

    def _step_failure_ratio(self):
        total = self.runner.stats.total
        requests, failures = total.num_requests - self.base[0], total.num_failures - self.base[1]
        return failures / requests if requests else 0.0

    def tick(self):
        run_time = self.get_run_time()
        step = int(run_time // STEP_SECONDS)
        if step != self.step:  # a step just ended: judge it
            total = self.runner.stats.total
            p95 = total.get_current_response_time_percentile(0.95) or 0
            users = START + self.step * STEP
            ratio = self._step_failure_ratio()
            print(f'STEP users={users} p95_rolling_ms={p95:.0f} step_fail_ratio={ratio:.4f} '
                  f'rps={total.current_rps:.1f}', flush=True)
            if p95 > P95_LIMIT_MS or ratio > FAIL_LIMIT or users >= MAX_USERS:
                return None
            self.step = step
            self.base = (total.num_requests, total.num_failures)
        users = START + self.step * STEP
        return users, max(STEP / 10, 5)
