"""Separate deterministic orchestrator: one paid boundary at most per activity."""
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError


@workflow.defn
class AutoEpisodeWorkflow:
    @workflow.run
    async def run(self, eid: str) -> str:
        while True:
            try:
                status = await workflow.execute_activity(
                    'advance_auto_episode', eid, start_to_close_timeout=timedelta(seconds=240),
                    retry_policy=RetryPolicy(maximum_attempts=1))
            except ActivityError:
                # Do not retry the activity or resend. Quarantine is a DB-only transition.
                return await workflow.execute_activity(
                    'quarantine_auto_episode', eid, start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=1))
            # Only the new activity result closes a reader. Older runs still use their original wait loop.
            if status in ('READER_READY', 'COMPLETE', 'CANCELLED', 'UNKNOWN') or status.startswith('BLOCKED_'):
                return status
            await workflow.sleep(timedelta(seconds=5 if status == 'AWAITING_FINAL_APPROVAL'
                                           and workflow.patched('auto-v2-review-wait') else 1))
