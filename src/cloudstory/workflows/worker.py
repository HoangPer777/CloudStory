import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from temporalio.client import (
    Client, Schedule, ScheduleActionStartWorkflow, ScheduleAlreadyRunningError,
    SchedulePolicy, ScheduleSpec, ScheduleOverlapPolicy, ScheduleUpdate,
)
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.worker import Worker
from cloudstory.config import Settings
from cloudstory.persistence.repository import Repository
from cloudstory.workflows.activities import (
    advance_episode, process_generation_request, create_daily_story_request,
    create_daily_panel_request, finish_daily_episode, panel_batch_next_step,
    advance_auto_episode, quarantine_auto_episode,
)
from cloudstory.workflows.auto import AutoEpisodeWorkflow
from cloudstory.workflows.definitions import (
    EpisodeWorkflow, StoryGenerationWorkflow, PanelGenerationWorkflow,
    PanelBatchGenerationWorkflow, DailyGenerationWorkflow,
)


async def dispatch_once(client, settings, repo):
    """Reservations commit before Temporal; stale candidate lists cannot defeat abandonment."""
    for row in await asyncio.to_thread(repo.pending):
        if not await asyncio.to_thread(repo.reserve_episode_dispatch, row['id'], row['workflow_id']):
            continue
        try:
            await client.start_workflow(
                AutoEpisodeWorkflow.run if row.get('auto_run') else EpisodeWorkflow.run,
                str(row['id']), id=row['workflow_id'],
                task_queue=settings.task_queue,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE)
        except WorkflowAlreadyStartedError:
            pass
        await asyncio.to_thread(repo.delivered, row['id'], row['workflow_id'])
    for request in await asyncio.to_thread(repo.pending_generation_requests):
        if not await asyncio.to_thread(repo.reserve_generation_dispatch, request['id']):
            continue
        workflow_type = (
            StoryGenerationWorkflow if request['kind'] == 'story' else
            PanelBatchGenerationWorkflow if request['kind'] == 'panel_batch' else
            PanelGenerationWorkflow
        )
        try:
            await client.start_workflow(
                workflow_type.run, str(request['id']), id=request['workflow_id'],
                task_queue=settings.task_queue,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE)
        except WorkflowAlreadyStartedError:
            pass
        await asyncio.to_thread(repo.mark_generation_delivered, request['id'])


async def dispatch(client, settings):
    repo = Repository(settings.database_url)
    while True:
        try:
            await dispatch_once(client, settings, repo)
        except Exception:
            print('Dispatch unavailable; durable pending records retained', flush=True)
        await asyncio.sleep(2)


async def main():
    settings = Settings.load()
    client = await Client.connect(settings.temporal_address)
    schedule = Schedule(
        action=ScheduleActionStartWorkflow(
            DailyGenerationWorkflow.run, id='cloudstory-daily-run', task_queue=settings.task_queue),
        spec=ScheduleSpec(cron_expressions=['0 9 * * *'], time_zone_name='Asia/Ho_Chi_Minh'),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP, catchup_window=timedelta(minutes=5)),
    )
    schedule_id = os.environ.get('CLOUDSTORY_DAILY_SCHEDULE_ID', 'cloudstory-daily-review')
    try:
        await client.create_schedule(schedule_id, schedule)
    except ScheduleAlreadyRunningError:
        handle = client.get_schedule_handle(schedule_id)

        async def update_schedule(input):
            return ScheduleUpdate(schedule=Schedule(
                action=schedule.action, spec=schedule.spec, policy=schedule.policy,
                state=input.description.schedule.state))

        await handle.update(update_schedule)
    with ThreadPoolExecutor(max_workers=4) as executor:
        async with Worker(client, task_queue=settings.task_queue,
                          workflows=[EpisodeWorkflow, StoryGenerationWorkflow, PanelGenerationWorkflow,
                                      PanelBatchGenerationWorkflow, DailyGenerationWorkflow, AutoEpisodeWorkflow],
                          activities=[advance_episode, process_generation_request, create_daily_story_request,
                                      create_daily_panel_request, finish_daily_episode, panel_batch_next_step,
                                      advance_auto_episode, quarantine_auto_episode],
                          activity_executor=executor):
            await dispatch(client, settings)


if __name__ == '__main__':
    asyncio.run(main())
