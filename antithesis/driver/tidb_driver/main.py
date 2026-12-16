"""The driver: one hegel concurrent state machine over the TiDB stack, run forever.

Startup (no hegel draws before the state machine): wait for PD, TiKV, every TiDB server; run
admin setup; load bulk data; wait for HAProxy; start log backup; measure the TiKV backup
baseline; report setup complete; wait for /workload-active (created by the first_ test command
when fuzzing starts); then run the rules.
"""

from __future__ import annotations

import os
import sys
import time

import hegel
from antithesis.assertions import reachable
from antithesis.lifecycle import setup_complete

from . import rules_data, rules_ddl, rules_ops, rules_sec
from .backup_release import BackupReleaseCheck
from .durability import DurabilityCheck
from .focus import Focus
from .model import Ctx
from .recovery import RecoveryCheck
from .setup import run_setup

ALL_RULES = {**rules_data.RULES, **rules_sec.RULES, **rules_ddl.RULES, **rules_ops.RULES}
ACTIVE_FILE = "/workload-active"
STEPS = 2**63 - 1


def _check_rule_table(focus: Focus) -> None:
    missing = sorted(set(ALL_RULES) - set(focus.weights))
    extra = sorted(set(focus.weights) - set(ALL_RULES))
    if missing or extra:
        raise SystemExit(f"rule/weight tables disagree: missing weights {missing}, unknown {extra}")


def wait_active() -> None:
    print(f"driver: setup complete; waiting for {ACTIVE_FILE}", flush=True)
    while not os.path.exists(ACTIVE_FILE):
        time.sleep(0.1)
    print("driver: workload active", flush=True)


HEGEL_CONTROL = (hegel.HegelError, hegel.StopTest, hegel.AssumeFailed)


def _guarded(ctx: Ctx, name: str, fn):
    """Run a rule; a bug in one rule is logged and the workload goes on (a crashed driver
    would end every timeline)."""

    def apply(tc: hegel.TestCase) -> None:
        try:
            fn(ctx, tc)
        except HEGEL_CONTROL:
            raise
        except Exception as e:
            ctx.record("driver_error", rule=name, error=f"{type(e).__name__}: {e}"[:400])
            print(f"driver: rule {name} raised {type(e).__name__}: {e}", file=sys.stderr, flush=True)

    return apply


def build_machine(tc: hegel.TestCase, ctx: Ctx) -> hegel.Machine:
    machine = hegel.Machine(tc)
    enabled = []
    for name, fn in ALL_RULES.items():
        w = ctx.focus.weights[name]
        if w <= 0:
            continue
        enabled.append(f"{name}={w:g}")
        machine.rule(name, _guarded(ctx, name, fn), groups=["main"], weight=w)
    print(f"driver: rules enabled: {' '.join(enabled)}", flush=True)
    # Guarantee 4: the quiescent recovery check (sampled; paced by cooldowns.recovery_check).
    machine.invariant("recovery_check", RecoveryCheck(ctx), pause_faults=True)
    # Guarantee 2: the quiescent durability check (sampled; paced by cooldowns.durability_check).
    machine.invariant("durability_check", DurabilityCheck(ctx), pause_faults=True)
    # Guarantee 4, backup path: cancelled backups release TiKV and a new backup completes
    # (sampled; paced by cooldowns.backup_release_check).
    machine.invariant("backup_release_check", BackupReleaseCheck(ctx), pause_faults=True)
    machine.steps(STEPS).min_concurrency(1).max_concurrency(max(2, ctx.focus.sizes["max_concurrency"]))
    return machine


CTX: Ctx | None = None


@hegel.main(phases=[hegel.Phase.generate], database="", unbounded_choices=True,
            print_blob=False)
def workload(tc: hegel.TestCase) -> None:
    assert CTX is not None
    reachable("the workload starts", None)
    build_machine(tc, CTX).run()


def main() -> None:
    global CTX
    focus = Focus.load()
    _check_rule_table(focus)
    CTX = Ctx(focus)
    run_setup(CTX)
    setup_complete({"workload": "linkedin-tidb", "profile": focus.profile})
    wait_active()
    workload([])


if __name__ == "__main__":
    sys.exit(main())
