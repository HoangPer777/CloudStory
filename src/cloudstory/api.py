"""Authenticated localhost review; no auth credential is put into HTML or URLs."""
import secrets
import re
import unicodedata
import uuid
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware
from pydantic import field_validator, model_validator
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from cloudstory.config import Settings
from cloudstory.persistence.repository import Repository, Conflict

settings = Settings.load()
repo = Repository(settings.database_url)
basic = HTTPBasic(auto_error=False)


def authenticated(credentials: Annotated[HTTPBasicCredentials | None, Depends(basic)]):
    if settings.local_no_auth:
        return
    if credentials is None or not secrets.compare_digest(credentials.username.encode(), b'owner') or not secrets.compare_digest(
            credentials.password.encode(), settings.review_token.encode()):
        raise HTTPException(401, 'Authentication required', headers={'WWW-Authenticate': 'Basic'})


def owner_authenticated(credentials: Annotated[HTTPBasicCredentials | None, Depends(basic)]):
    """Lifecycle administration never inherits the local review auth bypass."""
    if (len(settings.review_token) < 32 or credentials is None
            or not secrets.compare_digest(credentials.username.encode(), b'owner')
            or not secrets.compare_digest(credentials.password.encode(), settings.review_token.encode())):
        raise HTTPException(401, 'Owner authentication required', headers={'WWW-Authenticate': 'Basic'})


app = FastAPI(title='CloudStory episode workflow', docs_url=None, redoc_url=None,
              openapi_url=None, dependencies=[Depends(authenticated)])
app.add_middleware(TrustedHostMiddleware, allowed_hosts=['localhost', '127.0.0.1', 'foundation-api', 'testserver'])
templates = Jinja2Templates(directory=str(Path(__file__).parent / 'templates'))


def validate_theme_text(value: str) -> str:
    value = unicodedata.normalize('NFC', value).strip()
    if not value:
        raise ValueError('Theme cannot be blank')
    if '\ufffd' in value or re.search(r'\w\?+\w', value, flags=re.UNICODE):
        raise ValueError('Chủ đề có dấu hiệu lỗi mã hóa. Hãy gửi lại nội dung bằng UTF-8.')
    return value


@app.get('/openapi.json', include_in_schema=False)
def openapi_schema():
    return app.openapi()


@app.get('/docs', response_class=HTMLResponse, include_in_schema=False)
def swagger_docs():
    return get_swagger_ui_html(
        openapi_url='/openapi.json',
        title=f'{app.title} - Swagger UI',
        swagger_ui_parameters={'withCredentials': True},
    )


@app.middleware('http')
async def browser_guards(request: Request, call_next):
    if settings.local_no_auth and request.url.hostname not in ('localhost', '127.0.0.1'):
        return HTMLResponse('No-login review is restricted to localhost', status_code=403)
    if settings.local_no_auth and request.headers.get('sec-fetch-site') == 'cross-site':
        return HTMLResponse('Cross-site request rejected', status_code=403)
    if request.method == 'POST':
        origin = request.headers.get('origin')
        if origin and origin != f'{request.url.scheme}://{request.headers.get("host", "")}':
            return HTMLResponse('Cross-origin write rejected', status_code=403)
    response = await call_next(request)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    if request.url.path == '/docs':
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "img-src 'self' data: https://fastapi.tiangolo.com; "
            "font-src 'self' data: https://cdn.jsdelivr.net; connect-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'"
        )
    else:
        response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"
    return response


class CreateEpisode(BaseModel):
    theme: str = Field(min_length=1, max_length=500)
    mode: Literal['mock', 'pipeline_mock', 'live'] = 'mock'

    @field_validator('theme')
    @classmethod
    def meaningful_theme(cls, value):
        return validate_theme_text(value)


class GenerateStory(BaseModel):
    theme: str = Field(min_length=1, max_length=500)
    mode: Literal['mock', 'live'] = 'mock'

    @field_validator('theme')
    @classmethod
    def meaningful_theme(cls, value):
        return validate_theme_text(value)


class Approval(BaseModel):
    kind: Literal['story', 'reference', 'anchor', 'final']
    revision: int = Field(ge=1)
    sha256: str = Field(pattern=r'^[a-f0-9]{64}$')


class GeneratePanelBatch(BaseModel):
    confirm_live: bool = False


class GeneratePanelWithDialogue(BaseModel):
    confirm_live: bool = False


class ReleaseLiveSlot(BaseModel):
    episode_id: uuid.UUID
    confirm_abandon: Literal[True]
    reconcile_blocked_config: bool = Field(default=False, strict=True)
    reason: str = Field(min_length=1, max_length=300)


class AbandonEpisode(BaseModel):
    model_config = {'extra': 'forbid'}
    confirm_abandon: Literal[True]
    reason: str = Field(min_length=1, max_length=300)
    revision: int = Field(ge=1, strict=True)

    @field_validator('confirm_abandon', mode='before')
    @classmethod
    def explicit_confirmation(cls, value):
        if value is not True:
            raise ValueError('Explicit boolean confirmation is required')
        return value

    @field_validator('reason')
    @classmethod
    def nonblank_reason(cls, value):
        value = value.strip()
        if not value:
            raise ValueError('A non-empty abandonment reason is required')
        return value


class LiveGrant(BaseModel):
    model_config = {'extra': 'forbid'}
    revision: int = Field(ge=1, strict=True)
    confirm_live: Literal[True]
    data_consent: Literal[True]
    budget_mode: Literal['stop-between-calls']
    stop_usd: Decimal = Field(gt=0, le=Decimal('0.50'), allow_inf_nan=False)
    expires_at: datetime

    @field_validator('confirm_live', 'data_consent', mode='before')
    @classmethod
    def exact_consent(cls, value):
        if value is not True:
            raise ValueError('Explicit boolean consent required')
        return value


class FinalizeEpisode(BaseModel):
    model_config = {'extra': 'forbid'}
    revision: int = Field(ge=1, strict=True)


class ImageDialogueFork(BaseModel):
    model_config = {'extra': 'forbid'}
    revision: int = Field(ge=1, strict=True)
    story_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    reference_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    confirm_paid: Literal[True]

    @field_validator('confirm_paid', mode='before')
    @classmethod
    def explicit_paid_confirmation(cls, value):
        if value is not True:
            raise ValueError('Explicit paid image-mode fork confirmation required')
        return value


class FinalQcRecovery(BaseModel):
    model_config = {'extra': 'forbid'}
    revision: int = Field(ge=1, strict=True)
    source_input_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    source_fence: uuid.UUID
    generation_id: str = Field(pattern=r'^gen-[A-Za-z0-9_-]{1,124}$')
    expires_at: datetime
    key_usage_before: Decimal = Field(ge=0, allow_inf_nan=False)
    trial_spent_before: Decimal = Field(ge=0, lt=Decimal('.50'), allow_inf_nan=False)
    confirm_paid: Literal[True]
    accept_unresolved_source_cost: Literal[True]
    confirm_inspected_413: Literal[True]

    @field_validator('confirm_paid', 'accept_unresolved_source_cost', 'confirm_inspected_413', mode='before')
    @classmethod
    def strict_recovery_consent(cls, value):
        if value is not True:
            raise ValueError('Explicit recovery consent required')
        return value


class AutoEpisodeRun(BaseModel):
    model_config = {'extra': 'forbid'}
    theme: str = Field(min_length=1, max_length=500)
    mode: Literal['mock', 'live'] = 'mock'
    approval_mode: Literal['auto']
    confirm_paid: bool = Field(default=False, strict=True)
    data_consent: bool = Field(default=False, strict=True)
    budget_mode: Literal['stop-between-calls'] = 'stop-between-calls'
    stop_usd: Decimal = Field(gt=0, le=Decimal('.50'), allow_inf_nan=False)
    accept_soft_overrun: bool = Field(default=False, strict=True)

    @field_validator('theme')
    @classmethod
    def valid_theme(cls, value):
        return validate_theme_text(value)

    @model_validator(mode='after')
    def validate_policy_consent(self):
        from cloudstory.evaluation.auto_policy import validate_request
        validate_request(self.model_dump(mode='json'))
        return self


class CancelAutoRun(BaseModel):
    model_config = {'extra': 'forbid'}
    confirm_cancel: Literal[True]
    reason: str = Field(min_length=1, max_length=300)

    @field_validator('confirm_cancel', mode='before')
    @classmethod
    def explicit_cancel(cls, value):
        if value is not True:
            raise ValueError('Explicit boolean cancellation required')
        return value

    @field_validator('reason')
    @classmethod
    def nonblank_reason(cls, value):
        if not value.strip():
            raise ValueError('A cancellation reason is required')
        return value.strip()


@app.exception_handler(Conflict)
async def conflict(request, exc):
    from fastapi.responses import JSONResponse
    return JSONResponse({'detail': str(exc)}, status_code=409)


@app.exception_handler(KeyError)
async def missing(request, exc):
    from fastapi.responses import JSONResponse
    return JSONResponse({'detail': 'Episode not found'}, status_code=404)


@app.post('/episodes', status_code=202)
def create(body: CreateEpisode, idempotency_key: Annotated[str, Header(min_length=1, max_length=128)]):
    if body.mode == 'live' and not settings.live_enabled:
        raise HTTPException(403, 'Live generation disabled; explicit owner authorization required')
    if body.mode == 'live':
        raise HTTPException(409, 'Live trial requires /api/v1/stories/generate and an explicit live grant')
    row = repo.create(idempotency_key, body.theme, body.mode, settings.canon_root)
    return {'episode_id': str(row['id']), 'workflow_id': row['workflow_id'],
            'status': row['status'], 'review_url': '/review/' + str(row['id']), 'provider': row['provider']}


@app.post('/api/v1/stories/generate', status_code=202)
def generate_story(body: GenerateStory, idempotency_key: Annotated[str, Header(min_length=1, max_length=128)]):
    if idempotency_key.startswith('daily:'):
        raise HTTPException(400, 'The daily idempotency namespace is reserved')
    if body.mode == 'live' and not settings.live_enabled:
        raise HTTPException(403, 'Live generation disabled; explicit owner authorization required')
    row = repo.create_generation_story(idempotency_key, body.theme, settings.canon_root, body.mode)
    request = repo.story_generation_request(str(row['id']))
    return {'episode_id': str(row['id']), 'request_id': str(request['id']),
            'workflow_id': request['workflow_id'], 'status': request['status'],
            'review_url': '/review/' + str(row['id']),
             'provider': 'live' if body.mode == 'live' else 'mock'}


@app.post('/api/v1/episodes/run', status_code=202, dependencies=[Depends(owner_authenticated)])
def run_auto_episode(body: AutoEpisodeRun,
                     idempotency_key: Annotated[str, Header(min_length=1, max_length=128)]):
    if body.mode == 'live' and not settings.live_enabled:
        raise HTTPException(403, 'Live generation disabled')
    spec = body.model_dump(mode='json')
    spec['stop_usd'] = str(body.stop_usd.normalize())
    eid = repo.create_auto_run(idempotency_key, spec, settings.canon_root)
    row = repo.get(eid)
    return {'episode_id': eid, 'status': row['status'], 'approval_mode': 'auto',
            'policy_version': row['policy_version'], 'status_url': f'/episodes/{eid}',
            'download_url': row['download_url']}


@app.post('/api/v1/episodes/{eid}/run/cancel', status_code=202, dependencies=[Depends(owner_authenticated)])
def cancel_auto_episode(eid: uuid.UUID, body: CancelAutoRun):
    return repo.cancel_auto_run(str(eid), body.reason)


@app.post('/api/v1/episodes/{eid}/panels/generate-all', status_code=202)
def generate_panel_batch(eid: uuid.UUID, body: GeneratePanelBatch,
                         idempotency_key: Annotated[str, Header(min_length=1, max_length=128)]):
    if idempotency_key.startswith(('daily:', 'batch:')):
        raise HTTPException(400, 'This idempotency namespace is reserved')
    try:
        episode = repo.get(str(eid))
        if episode['provider'] == 'live':
            if not settings.live_enabled:
                raise HTTPException(403, 'Live generation disabled; explicit owner authorization required')
            if not body.confirm_live:
                raise HTTPException(400, 'Explicit confirmation is required for a Live panel batch')
        result = repo.create_panel_batch_generation(str(eid), idempotency_key)
    except Conflict as exc:
        raise HTTPException(409, str(exc)) from None
    request = result['request']
    payload = {'episode_id': str(eid), 'request_id': str(request['id']),
               'workflow_id': request['workflow_id'], 'status': request['status'],
               'review_url': '/review/' + str(eid), 'waits_for_anchor_approval': True}
    if result['existing'] and request['status'] == 'COMPLETE':
        return JSONResponse(payload, status_code=200)
    return payload


@app.post('/api/v1/episodes/{eid}/panels/{sequence}/generate', status_code=202)
def generate_panel(eid: uuid.UUID, sequence: int,
                   idempotency_key: Annotated[str, Header(min_length=1, max_length=128)]):
    if idempotency_key.startswith('daily:'):
        raise HTTPException(400, 'The daily idempotency namespace is reserved')
    try:
        result = repo.create_panel_generation(str(eid), sequence, idempotency_key)
    except Conflict as exc:
        raise HTTPException(409, str(exc)) from None
    if result['existing']:
        return JSONResponse({'episode_id': str(eid), 'panel_sequence': sequence, 'status': 'COMPLETE',
                             'artifact_url': f'/episodes/{eid}/artifacts/{result["artifact"]["kind"]}'},
                            status_code=200)
    request = result['request']
    return {'episode_id': str(eid), 'panel_sequence': sequence, 'request_id': str(request['id']),
            'workflow_id': request['workflow_id'], 'status': request['status'],
            'review_url': '/review/' + str(eid)}


@app.post('/api/v1/episodes/{eid}/panels/{sequence}/generate-with-dialogue', status_code=202)
def generate_panel_with_dialogue(
        eid: uuid.UUID, sequence: int, body: GeneratePanelWithDialogue,
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128)]):
    if idempotency_key.startswith(('daily:', 'batch:', 'dialogue:')):
        raise HTTPException(400, 'This idempotency namespace is reserved')
    try:
        episode = repo.get(str(eid))
        if episode['provider'] == 'live':
            if not settings.live_enabled:
                raise HTTPException(403, 'Live generation disabled; explicit owner authorization required')
            if not body.confirm_live:
                raise HTTPException(400, 'Explicit confirmation is required for live image generation')
        result = repo.create_panel_generation(str(eid), sequence, 'dialogue:' + idempotency_key,
                                              include_dialogue=True)
    except Conflict as exc:
        raise HTTPException(409, str(exc)) from None
    if result['existing']:
        return JSONResponse({'episode_id': str(eid), 'panel_sequence': sequence, 'status': 'COMPLETE',
                             'artifact_url': f'/episodes/{eid}/artifacts/{result["artifact"]["kind"]}'},
                            status_code=200)
    request = result['request']
    return {'episode_id': str(eid), 'panel_sequence': sequence, 'request_id': str(request['id']),
            'workflow_id': request['workflow_id'], 'status': request['status'],
            'review_url': '/review/' + str(eid), 'dialogue_in_image': True}


@app.get('/episodes/{eid}')
def get(eid: uuid.UUID):
    row = repo.get(str(eid))
    if row['provider'] != 'mock':
        row['context'] = repo.context(str(eid))['snapshot']
    return row


@app.get('/episodes/{eid}/artifacts/{kind}')
def download(eid: uuid.UUID, kind: str):
    from cloudstory.rendering.storage import Storage
    row = repo.get(str(eid))
    selected = next((a for a in row['artifacts'] if a['kind'] == kind and a['revision'] == row['revision']), None)
    if not selected or 'blob' not in selected['content']:
        raise HTTPException(404, 'Binary artifact not found')
    if kind == 'bundle' and row['status'] != 'COMPLETE':
        raise HTTPException(409, 'Final approval and export not complete')
    raw = Storage(settings.media_root).read(str(eid), selected['content']['blob'])
    zipped = kind == 'bundle'
    extension = 'zip' if zipped else 'png'
    disposition = 'attachment' if zipped else 'inline'
    return Response(raw, media_type='application/zip' if zipped else 'image/png',
                    headers={'Content-Disposition': f'{disposition}; filename="{kind}.{extension}"'})


@app.post('/episodes/{eid}/approvals', status_code=202)
def approve(eid: uuid.UUID, body: Approval):
    repo.approve(str(eid), body.kind, body.revision, body.sha256)
    return {'approval': 'recorded', 'note': 'Workflow will observe the durable record'}


@app.get('/api/v1/live-slots/current', dependencies=[Depends(owner_authenticated)])
def current_live_slot():
    return repo.current_live_slot()


@app.post('/api/v1/episodes/{eid}/live-grant', dependencies=[Depends(owner_authenticated)])
def grant_live(eid: uuid.UUID, body: LiveGrant):
    if not settings.live_enabled:
        raise HTTPException(403, 'Live generation disabled')
    return repo.create_live_grant(str(eid), body.revision, body.stop_usd, body.expires_at,
                                  settings.openrouter_key_fingerprint)


@app.post('/api/v1/episodes/{eid}/finalize', status_code=202, dependencies=[Depends(owner_authenticated)])
def finalize_live(eid: uuid.UUID, body: FinalizeEpisode):
    if not settings.live_enabled:
        raise HTTPException(403, 'Live generation disabled')
    return repo.queue_live_finalize(str(eid), body.revision)


@app.post('/api/v1/episodes/{eid}/final-qc-recovery', status_code=202,
          dependencies=[Depends(owner_authenticated)])
def recover_final_qc(eid: uuid.UUID, body: FinalQcRecovery,
                     idempotency_key: Annotated[str, Header(min_length=1, max_length=128)]):
    if not settings.live_enabled:
        raise HTTPException(403, 'Live generation disabled')
    from cloudstory.persistence.control import record_final_qc_413_evidence
    record_final_qc_413_evidence(settings.database_url, str(eid), body.revision,
                                 body.source_input_sha256, body.source_fence, body.generation_id,
                                 owner_confirmed=True)
    result = repo.final_qc_recovery(str(eid), body.revision, body.source_input_sha256,
                                    body.source_fence, body.generation_id, idempotency_key,
                                    settings.openrouter_key_fingerprint, body.expires_at,
                                    body.key_usage_before, body.trial_spent_before)
    return JSONResponse(result, status_code=200 if result['existing'] else 202)


@app.post('/api/v1/episodes/{eid}/image-dialogue-fork', status_code=201,
          dependencies=[Depends(owner_authenticated)])
def fork_image_dialogue(eid: uuid.UUID, body: ImageDialogueFork,
                       idempotency_key: Annotated[str, Header(min_length=1, max_length=128)]):
    if not settings.live_enabled:
        raise HTTPException(403, 'Live generation disabled')
    result = repo.fork_image_dialogue(str(eid), body.revision, body.story_sha256, body.reference_sha256,
                                      idempotency_key, settings.media_root, settings.openrouter_key_fingerprint)
    return JSONResponse(result, status_code=200 if result['existing'] else 201)


@app.get('/api/v1/requests/{request_id}', dependencies=[Depends(owner_authenticated)])
def generation_request_status(request_id: uuid.UUID):
    try:
        return repo.generation_request_status(str(request_id))
    except KeyError:
        raise HTTPException(404, 'Generation request not found') from None


@app.post('/api/v1/episodes/{eid}/abandon', dependencies=[Depends(owner_authenticated)])
def abandon_episode(eid: uuid.UUID, body: AbandonEpisode):
    return repo.abandon_episode(str(eid), body.revision, body.reason)


async def _completed_preflight(eid):
    from temporalio.client import Client, WorkflowExecutionStatus
    client = await Client.connect(settings.temporal_address)
    workflow_id = 'auto-episode-' + eid
    handle = client.get_workflow_handle(workflow_id)
    description = await handle.describe()
    if (description.workflow_type != 'AutoEpisodeWorkflow' or not description.run_id or
            description.status != WorkflowExecutionStatus.COMPLETED):
        raise Conflict('Auto workflow not completed')
    pinned = client.get_workflow_handle(workflow_id, run_id=description.run_id)
    if (await pinned.result(follow_runs=False) != 'BLOCKED_CONFIG' or
            (await handle.describe()).run_id != description.run_id):
        raise Conflict('Auto workflow outcome not reconciled')
    return description.run_id


@app.post('/api/v1/live-slots/release', dependencies=[Depends(owner_authenticated)])
def release_live_slot(body: ReleaseLiveSlot):
    eid = str(body.episode_id)
    if body.reconcile_blocked_config:
        import asyncio
        try:
            run_id = asyncio.run(asyncio.wait_for(_completed_preflight(eid), timeout=10))
        except Exception:
            raise Conflict('Cannot confirm completed BLOCKED_CONFIG workflow') from None
        result = repo.release_live_slot(eid, body.reason, preflight_run_id=run_id)
    else:
        result = repo.release_live_slot(eid, body.reason)
    return {'episode_id': str(body.episode_id), 'slot': 'released', 'episode_status': result['status'],
            'history_retained': True}


@app.get('/review', response_class=HTMLResponse)
def review(request: Request):
    return templates.TemplateResponse(request=request, name='episodes.html', context={'episodes': repo.list()})


@app.get('/review/{eid}', response_class=HTMLResponse)
def episode(request: Request, eid: uuid.UUID):
    return templates.TemplateResponse(request=request, name='episode.html', context={'episode': get(eid)})


@app.get('/auto-run', response_class=HTMLResponse, dependencies=[Depends(owner_authenticated)])
def auto_console(request: Request):
    from cloudstory.evaluation.auto_policy import policy_snapshot
    from cloudstory.providers.live_budget import MAX_STOP_USD

    defaults = AutoEpisodeRun(theme='Preview', approval_mode='auto', stop_usd=MAX_STOP_USD)
    policy = policy_snapshot(defaults.model_dump(mode='json'), '', '')
    return templates.TemplateResponse(request=request, name='auto_run.html', context={
        'eid': None, 'policy': policy, 'live_enabled': settings.live_enabled,
    })


@app.get('/auto-run/{eid}', response_class=HTMLResponse, dependencies=[Depends(owner_authenticated)])
def auto_monitor(request: Request, eid: uuid.UUID):
    from cloudstory.evaluation.auto_policy import TERMINAL

    run = repo.auto_run(str(eid))
    if not run:
        raise HTTPException(404, 'Auto Run not found')
    return templates.TemplateResponse(request=request, name='auto_run.html', context={
        'eid': str(eid), 'policy': run['policy'], 'terminal': sorted(TERMINAL),
    })


@app.get('/manual', response_class=HTMLResponse)
def manual(request: Request):
    return templates.TemplateResponse(request=request, name='manual.html', context={})
