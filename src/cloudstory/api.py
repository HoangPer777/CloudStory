"""Authenticated localhost review; no auth credential is put into HTML or URLs."""
import secrets
import re
import unicodedata
import uuid
from pathlib import Path
from typing import Annotated, Literal
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware
from pydantic import field_validator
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
    reason: str = Field(min_length=1, max_length=300)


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


@app.post('/api/v1/live-slots/release')
def release_live_slot(body: ReleaseLiveSlot):
    result = repo.release_live_slot(str(body.episode_id), body.reason)
    return {'episode_id': str(body.episode_id), 'slot': 'released', 'episode_status': result['status'],
            'history_retained': True}


@app.get('/review', response_class=HTMLResponse)
def review(request: Request):
    return templates.TemplateResponse(request=request, name='episodes.html', context={'episodes': repo.list()})


@app.get('/review/{eid}', response_class=HTMLResponse)
def episode(request: Request, eid: uuid.UUID):
    return templates.TemplateResponse(request=request, name='episode.html', context={'episode': get(eid)})


@app.get('/manual', response_class=HTMLResponse)
def manual(request: Request):
    return templates.TemplateResponse(request=request, name='manual.html', context={})
