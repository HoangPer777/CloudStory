from datetime import timedelta, timezone
from temporalio import workflow
from temporalio.common import RetryPolicy


@workflow.defn
class EpisodeWorkflow:
    @workflow.run
    async def run(self, eid: str) -> str:
        while True:
            # Real side effects write IN_FLIGHT before network; maximum attempts=1.
            status = await workflow.execute_activity(
                'advance_episode', eid, start_to_close_timeout=timedelta(seconds=240),
                retry_policy=RetryPolicy(maximum_attempts=1))
            if status in ('MOCK_PREVIEW_COMPLETE', 'UNKNOWN', 'BLOCKED_COST', 'BLOCKED_CONTENT', 'COMPLETE'):
                return status
            # Durable timer; approvals are persisted in Postgres, not process RAM.
            await workflow.sleep(timedelta(seconds=2))


@workflow.defn
class StoryGenerationWorkflow:
    @workflow.run
    async def run(self, request_id: str) -> str:
        return await _run_generation_request(request_id)


@workflow.defn
class PanelGenerationWorkflow:
    @workflow.run
    async def run(self, request_id: str) -> str:
        return await _run_generation_request(request_id)


@workflow.defn
class PanelBatchGenerationWorkflow:
    @workflow.run
    async def run(self, batch_request_id: str) -> str:
        while True:
            step = await workflow.execute_activity(
                'panel_batch_next_step', batch_request_id,
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=1))
            phase = step['phase']
            if phase == 'COMPLETE':
                return 'COMPLETE'
            if phase == 'STOPPED':
                return step.get('status', 'UNKNOWN')
            if phase == 'WAIT_FOR_ANCHOR_APPROVAL' or phase == 'WAIT':
                await workflow.sleep(timedelta(seconds=2))
                continue
            if phase != 'GENERATE_PANEL':
                return 'UNKNOWN'
            request = step['request']
            await workflow.execute_child_workflow(
                PanelGenerationWorkflow.run, request['id'], id=request['workflow_id'])


async def _run_generation_request(request_id: str) -> str:
    while True:
        result = await workflow.execute_activity(
            'process_generation_request', request_id,
            start_to_close_timeout=timedelta(seconds=240),
            retry_policy=RetryPolicy(maximum_attempts=1))
        if result != 'WAITING':
            return result
        await workflow.sleep(timedelta(seconds=2))


@workflow.defn
class DailyGenerationWorkflow:
    @workflow.run
    async def run(self, day_override: str | None = None) -> str:
        # Vietnam stays at UTC+07:00 without daylight-saving transitions.
        day = day_override or workflow.now().astimezone(timezone(timedelta(hours=7))).date().isoformat()
        story = await workflow.execute_activity(
            'create_daily_story_request', day, start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=1))
        await workflow.execute_child_workflow(
            StoryGenerationWorkflow.run, story['request_id'], id=story['workflow_id'])
        for sequence in range(1, 6):
            panel = await workflow.execute_activity(
                'create_daily_panel_request', args=[day, story['episode_id'], sequence],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=1))
            if panel['existing']:
                continue
            await workflow.execute_child_workflow(
                PanelGenerationWorkflow.run, panel['request_id'], id=panel['workflow_id'])
        return await workflow.execute_activity(
            'finish_daily_episode', story['episode_id'], start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=1))
