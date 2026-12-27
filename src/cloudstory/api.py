"""Authenticated localhost review; no auth credential is put into HTML or URLs."""
import re
import secrets
import unicodedata
import uuid
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator, model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from cloudstory.config import Settings
from cloudstory.persistence.repository import Conflict, Repository
from cloudstory.story.story_v2 import Mode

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
    creative_mode: Mode | None = None
    writer_vision: bool = Field(default=False, strict=True)
    panel_references: bool = Field(default=False, strict=True)

    @model_validator(mode='after')
    def require_creative_scope(self):
        if (self.writer_vision or self.panel_references) and self.creative_mode is None:
            raise ValueError('Additional references require a V2 creative mode')
        return self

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


class _AutoRunOptions(BaseModel):
    model_config = {'extra': 'forbid'}
    theme: str = Field(min_length=1, max_length=500)
    mode: Literal['mock', 'live'] = 'mock'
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
        validate_request(self.model_dump(mode='json', exclude_none=True), before_binding=True)
        return self


class AutoEpisodeRun(_AutoRunOptions):
    approval_mode: Literal['auto']


class AutoEpisodeRunV2(_AutoRunOptions):
    approval_mode: Literal['auto_until_final']
    # Unversioned clients retain their existing request hash and V2.1 grant.
    pipeline: Literal['2.2'] | None = None
    canary_id: str | None = Field(default=None, strict=True, max_length=64)
    live_profile: Literal['owner-v2.2'] | None = None
    auto_repair: bool = Field(default=False, strict=True)
    creative_mode: Mode = 'AUTO'
    writer_vision: bool = Field(default=False, strict=True)
    panel_references: bool = Field(default=False, strict=True)
    theme: str = Field(default='Tự chọn một câu chuyện mới cho Mây', max_length=500)

    @model_validator(mode='before')
    @classmethod
    def directed_defaults(cls, value):
        if isinstance(value, dict) and value.get('pipeline') == '2.2':
            return {'writer_vision': True, 'panel_references': True, 'auto_repair': True, **value}
        return value

    @field_validator('theme', mode='before')
    @classmethod
    def optional_theme(cls, value):
        return 'Tự chọn một câu chuyện mới cho Mây' if isinstance(value, str) and not value.strip() else value


class FinalReviewV2(BaseModel):
    model_config = {'extra': 'forbid'}
    revision: int = Field(ge=1, strict=True)
    sha256: str = Field(pattern='^[a-f0-9]{64}$')


class AnchorRecoveryV2(FinalReviewV2):
    qc_sha256: str = Field(pattern='^[a-f0-9]{64}$')
    confirm_paid_resume_one_hour: bool = Field(strict=True)
    data_consent: bool = Field(strict=True)
    accept_soft_overrun: bool = Field(strict=True)


class AzureAnchorReview(AnchorRecoveryV2):
    source_sha256: str = Field(pattern='^[a-f0-9]{64}$')
    accept_unresolved_reservation: bool = Field(strict=True)
    invalid_report_sha256: str | None = Field(default=None, pattern='^[a-f0-9]{64}$')
    confirm_labeled_review: bool = Field(default=False, strict=True)


class ManualAnchorReview(AnchorRecoveryV2):
    checked_image_and_dialogue: bool = Field(strict=True)
    source_workflow: str = Field(min_length=1, max_length=100)
    target: Literal['anchor','panel_02','panel_03','panel_04','panel_05','final'] = 'anchor'
    confirm_final_export: bool = Field(default=False, strict=True)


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
    options = {} if body.creative_mode is None else {
        'creative_mode': body.creative_mode, 'writer_vision': body.writer_vision,
        'panel_references': body.panel_references}
    row = repo.create_generation_story(idempotency_key, body.theme, settings.canon_root, body.mode, **options)
    request = repo.story_generation_request(str(row['id']))
    return {'episode_id': str(row['id']), 'request_id': str(request['id']),
            'workflow_id': request['workflow_id'], 'status': request['status'],
            'review_url': '/review/' + str(row['id']),
             'provider': 'live' if body.mode == 'live' else 'mock'}


@app.post('/api/v1/episodes/run', status_code=202, dependencies=[Depends(owner_authenticated)])
def run_auto_episode(body: AutoEpisodeRun,
                     idempotency_key: Annotated[str, Header(min_length=1, max_length=128)]):
    return _start_auto_episode(body, idempotency_key)


def _start_auto_episode(body: AutoEpisodeRun | AutoEpisodeRunV2, idempotency_key: str):
    if body.mode == 'live' and not settings.live_enabled:
        raise HTTPException(403, 'Live generation disabled')
    spec = body.model_dump(mode='json', exclude_none=True)
    spec['stop_usd'] = str(body.stop_usd.normalize())
    if spec.get('live_profile'):
        from cloudstory.evaluation.auto_policy import live_run_key
        spec['live_run_id'] = idempotency_key
        try:
            live_run_key(spec)
        except ValueError:
            raise HTTPException(422, 'Mã chống trùng Live V2.2 phải là UUID4.') from None
    eid = repo.create_auto_run(idempotency_key, spec, settings.canon_root)
    row = repo.get(eid)
    return {'episode_id': eid, 'status': row['status'], 'approval_mode': body.approval_mode,
            'policy_version': row['policy_version'], 'status_url': f'/episodes/{eid}',
            'download_url': row['download_url']}


@app.post('/api/v2/episodes/run', status_code=202, dependencies=[Depends(owner_authenticated)])
def run_auto_episode_v2(body: AutoEpisodeRunV2,
                        idempotency_key: Annotated[str, Header(min_length=1, max_length=128)]):
    result = _start_auto_episode(body, idempotency_key)
    if body.pipeline:
        result.update(pipeline=body.pipeline, reader_url=f"/api/v2/episodes/{result['episode_id']}/reader.pdf")
    return {**result, 'review_url': '/auto-run-v2/' + result['episode_id']}


class StoryQcRecovery(FinalReviewV2):
    confirm_paid_resume: bool = Field(strict=True)
    data_consent: bool = Field(strict=True)
    accept_soft_overrun: bool = Field(strict=True)


class PanelRevalidation(StoryQcRecovery):
    target: Literal['anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05']
    qc_sha256: str = Field(pattern='^[a-f0-9]{64}$')
    source_workflow: str = Field(max_length=100)


class SilentPanelReview(PanelRevalidation):
    confirm_no_text: bool = Field(strict=True)


@app.post('/api/v2/episodes/{eid}/confirm-silent-panel', status_code=202, dependencies=[Depends(owner_authenticated)])
def confirm_silent_panel(eid: uuid.UUID, body: SilentPanelReview):
    if not body.confirm_no_text:
        raise HTTPException(403, 'Cần xác nhận ảnh không chữ.')
    return _resume_panel(eid, body, revalidate_ellipsis=False)


@app.post('/api/v2/episodes/{eid}/revalidate-ellipsis', status_code=202, dependencies=[Depends(owner_authenticated)])
def revalidate_ellipsis(eid: uuid.UUID, body: PanelRevalidation):
    return _resume_panel(eid, body, revalidate_ellipsis=True)


def _resume_panel(eid, body, *, revalidate_ellipsis):
    import asyncio
    from cloudstory.evaluation.auto_policy import PANELS
    if not (settings.live_enabled and body.confirm_paid_resume
            and body.data_consent and body.accept_soft_overrun):
        raise HTTPException(403, 'Cần xác nhận quyền gửi dữ liệu và chi phí.')
    prefix = body.source_workflow.removesuffix(str(eid))
    allowed = {'auto-episode-'} | {f'auto-{reason}-{k}-' for reason in ('silent', 'ellipsis')
                                  for k in PANELS[:PANELS.index(body.target)]}
    if prefix not in allowed or body.source_workflow != prefix + str(eid):
        raise HTTPException(409, 'Sai lượt chạy gốc.')
    try:
        run_id = asyncio.run(asyncio.wait_for(_completed_preflight(str(eid), 'BLOCKED_CONTENT', prefix=prefix), 10))
    except Exception:
        raise HTTPException(409, 'Chưa xác minh được lượt chạy đã dừng.') from None
    try:
        return repo.resume_reviewed_panel(str(eid), body.revision, body.target, body.sha256,
                                          body.qc_sha256, body.source_workflow, run_id, settings.media_root,
                                          revalidate_ellipsis=revalidate_ellipsis)
    except (ValueError, KeyError, TypeError, OSError, IndexError):
        raise HTTPException(409, 'Không thể xác minh ảnh, báo cáo hoặc biên nhận.') from None


@app.post('/api/v2/episodes/{eid}/recover-story-qc', status_code=202, dependencies=[Depends(owner_authenticated)])
def recover_story_qc(eid: uuid.UUID, body: StoryQcRecovery):
    import asyncio
    from cloudstory.evaluation.auto_policy import STORY_QC_RECOVERY
    if (not settings.live_enabled or not all((body.confirm_paid_resume, body.data_consent, body.accept_soft_overrun))
            or (str(eid), body.revision, body.sha256) != STORY_QC_RECOVERY):
        raise HTTPException(403, 'Only the authorized story QC recovery is permitted')
    try:
        run_id = asyncio.run(asyncio.wait_for(_completed_preflight(str(eid), 'BLOCKED_CONTENT'), 10))
    except Exception:
        raise HTTPException(409, 'Cannot verify completed source workflow') from None
    try:
        return repo.recover_story_qc(str(eid), body.revision, body.sha256, run_id, settings.media_root)
    except Conflict:
        raise
    except (KeyError, ValueError, OSError, TypeError):
        raise HTTPException(409, 'Unable to verify original story and QC receipts') from None


@app.post('/api/v2/episodes/{eid}/recover-anchor', status_code=202, dependencies=[Depends(owner_authenticated)])
def recover_anchor_v2(eid: uuid.UUID, body: AnchorRecoveryV2):
    import asyncio
    if not (settings.live_enabled and body.confirm_paid_resume_one_hour and body.data_consent
            and body.accept_soft_overrun):
        raise HTTPException(403, 'Live recovery requires explicit owner consent')
    try:
        run_id = asyncio.run(_completed_preflight(str(eid), 'BLOCKED_CONTENT'))
    except Exception:
        raise HTTPException(409, 'Không xác nhận được lượt chạy cũ đã dừng. Chưa gửi yêu cầu mới.') from None
    try:
        return repo.recover_anchor(str(eid), body.revision, body.sha256, body.qc_sha256, run_id, settings.media_root)
    except Conflict:
        raise
    except (ValueError, KeyError, OSError):
        raise HTTPException(409, 'Không xác minh được dữ liệu hoặc biên nhận cũ.') from None


@app.post('/api/v2/episodes/{eid}/azure-anchor-review', status_code=202, dependencies=[Depends(owner_authenticated)])
def azure_anchor_review(eid: uuid.UUID, body: AzureAnchorReview):
    import asyncio
    from cloudstory.evaluation.auto_policy import RECOVERY_TARGET
    if ((str(eid), body.revision) != RECOVERY_TARGET or not settings.live_enabled
            or body.confirm_labeled_review != (body.invalid_report_sha256 is not None)
            or not all((body.confirm_paid_resume_one_hour, body.data_consent,
                        body.accept_soft_overrun, body.accept_unresolved_reservation))):
        raise HTTPException(403, 'Quyền kiểm tra độc lập chỉ áp dụng cho bản đã xác nhận.')
    try:
        if body.confirm_labeled_review:
            run_id = asyncio.run(_completed_preflight(str(eid), 'BLOCKED_CONTENT', prefix='auto-anchor-azure-'))
        else:
            run_id = asyncio.run(_completed_preflight(str(eid), 'UNKNOWN', prefix='auto-anchor-recovery-'))
    except Exception:
        raise HTTPException(409, 'Không xác minh được lượt QC trước đã kết thúc. Chưa gửi yêu cầu mới.') from None
    try:
        return repo.recover_anchor(str(eid), body.revision, body.sha256, body.qc_sha256, run_id,
                                   settings.media_root, accepted_source_sha=body.source_sha256,
                                   invalid_report_sha=body.invalid_report_sha256)
    except Conflict:
        raise
    except (ValueError, KeyError, OSError):
        raise HTTPException(409, 'Không xác minh được ảnh, kịch bản hoặc biên nhận gốc.') from None


@app.post('/api/v2/episodes/{eid}/approve-anchor', status_code=202, dependencies=[Depends(owner_authenticated)])
def approve_anchor_v2(eid: uuid.UUID, body: ManualAnchorReview):
    import asyncio
    final = body.target == 'final'
    if not (settings.live_enabled and body.checked_image_and_dialogue and body.confirm_final_export == final
            and body.confirm_paid_resume_one_hour != final and body.data_consent != final
            and body.accept_soft_overrun != final):
        raise HTTPException(403, 'Cần xác nhận đã kiểm tra ảnh, thoại và chi phí các cảnh tiếp theo.')
    prefix = body.source_workflow.removesuffix(str(eid))
    if (body.source_workflow != prefix + str(eid) or prefix not in
            ('auto-episode-', 'auto-anchor-recovery-', 'auto-anchor-azure-', 'auto-anchor-target-',
             'auto-owner-anchor-', 'auto-owner-panel_02-', 'auto-owner-panel_03-',
             'auto-owner-panel_04-', 'auto-owner-panel_05-')):
        raise HTTPException(409, 'Sai lượt chạy gốc.')
    try:
        run_id = asyncio.run(asyncio.wait_for(_completed_preflight(str(eid), 'BLOCKED_CONTENT', prefix=prefix), 10))
    except Exception:
        raise HTTPException(409, 'Chưa xác minh được lượt cũ đã dừng. Không gửi yêu cầu mới.') from None
    try:
        return repo.approve_manual_anchor(str(eid), body.revision, body.sha256, body.qc_sha256,
                                          body.source_workflow, run_id, settings.media_root, kind=body.target)
    except Conflict:
        raise
    except (ValueError, KeyError, OSError, TypeError):
        raise HTTPException(409, 'Ảnh, báo cáo hoặc biên nhận không đủ điều kiện duyệt thủ công.') from None


@app.post('/api/v2/episodes/{eid}/approve-final', status_code=202, dependencies=[Depends(owner_authenticated)])
def review_auto_episode_v2(eid: uuid.UUID, body: FinalReviewV2):
    try:
        repo.auto_approve(str(eid), 'final', settings.media_root, owner_final=(body.revision, body.sha256))
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise HTTPException(409, 'Unable to verify final artifacts and QC') from exc
    return {'approval': 'recorded', 'publication': 'NOT_PUBLISHED'}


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
    if kind == 'reader_pdf':
        raise HTTPException(404, 'Use the owner reader endpoint')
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


@app.get('/api/v2/episodes/{eid}/reader.pdf', dependencies=[Depends(owner_authenticated)])
def download_reader(eid: uuid.UUID):
    from cloudstory.rendering.reader_pdf import read_reader_pdf
    from cloudstory.rendering.storage import Storage
    row = repo.get(str(eid))
    artifacts = {a['kind']: a for a in row['artifacts'] if a['revision'] == row['revision']}
    if ('reader_pdf' not in artifacts or row['status'] not in
            ('AWAITING_FINAL_APPROVAL', 'BUNDLE_IN_FLIGHT', 'COMPLETE')):
        raise HTTPException(404, 'Bản đọc chưa sẵn sàng')
    try:
        raw = read_reader_pdf(Storage(settings.media_root), str(eid), artifacts)
    except (KeyError, OSError, ValueError, TypeError):
        raise HTTPException(409, 'Không xác minh được bản đọc') from None
    return Response(raw, media_type='application/pdf',
                    headers={'Content-Disposition': f'attachment; filename="may-{eid}.pdf"'})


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


class RetireAutoRun(BaseModel):
    model_config = {'extra':'forbid'}
    offer_sha256: str = Field(pattern='^[a-f0-9]{64}$')
    confirm_cancel: bool = Field(strict=True)
    retain_reservations: bool = Field(strict=True)
    confirm_missing_workflow: bool = Field(default=False, strict=True)


async def _missing_retirement_evidence(eid: str):
    """Only for owner retirement, never for resuming, refunding or resending a request."""
    from temporalio.api.enums.v1 import NamespaceState
    from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest
    from temporalio.client import Client
    from temporalio.service import RPCError, RPCStatusCode

    wid = 'auto-episode-' + str(uuid.UUID(eid))
    client = await Client.connect(settings.temporal_address)
    ns = await client.workflow_service.describe_namespace(DescribeNamespaceRequest(namespace=client.namespace))
    info = ns.namespace_info
    ttl = ns.config.workflow_execution_retention_ttl
    if (info.name != client.namespace or not info.id or info.state != NamespaceState.NAMESPACE_STATE_REGISTERED
            or ttl.seconds <= 0):
        raise Conflict('Cannot verify Temporal namespace and retention')
    handle = client.get_workflow_handle(wid)

    async def require_absent():
        try:
            await handle.describe()
        except RPCError as exc:
            # A missing namespace or another NOT_FOUND is not evidence about this execution.
            if exc.status == RPCStatusCode.NOT_FOUND and exc.message == f'workflow not found for ID: {wid}':
                return
            raise
        raise Conflict('Workflow still exists; use normal retirement checks')

    await require_absent()
    if (await client.count_workflows(query=f"WorkflowId = '{wid}'")).count != 0:
        raise Conflict('Temporal visibility still contains this workflow')
    await require_absent()
    return {'workflow': wid, 'status': 'NOT_FOUND', 'namespace': info.name, 'namespace_id': info.id,
            'retention_seconds': ttl.seconds + int(ttl.nanos > 0)}


@app.post('/api/v2/episodes/{eid}/retire', dependencies=[Depends(owner_authenticated)])
def retire_auto_run(eid: uuid.UUID, body: RetireAutoRun):
    import asyncio
    if not (body.confirm_cancel and body.retain_reservations):
        raise HTTPException(403, 'Cần xác nhận hủy và giữ nguyên các khoản tạm giữ.')
    offer = repo.retirement_offer(str(eid))
    if offer['sha256'] != body.offer_sha256:
        raise HTTPException(409, 'Thông tin đã thay đổi. Hãy tải lại trang.')
    if body.confirm_missing_workflow:
        if offer['status'] != 'UNKNOWN' or offer['workflow'] != f'auto-episode-{eid}':
            raise HTTPException(409, 'Không phải lượt tự động chưa rõ kết quả.')
        try:
            evidence = asyncio.run(asyncio.wait_for(_missing_retirement_evidence(str(eid)), 10))
        except Exception:
            raise HTTPException(409, 'Chưa xác minh được lịch sử đã mất. Chưa hủy.') from None
        return repo.retire_auto_run(str(eid), body.offer_sha256, None, missing_history=evidence)
    try:
        run_id = asyncio.run(asyncio.wait_for(_completed_preflight(
            str(eid), offer['status'], prefix=offer['workflow'].removesuffix(str(eid))), 10))
    except Exception:
        raise HTTPException(409, 'Không xác minh được lượt chạy đã kết thúc. Chưa hủy.') from None
    return repo.retire_auto_run(str(eid), body.offer_sha256, run_id)


async def _completed_preflight(eid, expected='BLOCKED_CONFIG', *, prefix='auto-episode-'):
    from temporalio.client import Client, WorkflowExecutionStatus
    client = await Client.connect(settings.temporal_address)
    workflow_id = prefix + eid
    handle = client.get_workflow_handle(workflow_id)
    description = await handle.describe()
    if (description.workflow_type != 'AutoEpisodeWorkflow' or not description.run_id or
            description.status != WorkflowExecutionStatus.COMPLETED):
        raise Conflict('Auto workflow not completed')
    pinned = client.get_workflow_handle(workflow_id, run_id=description.run_id)
    if (await pinned.result(follow_runs=False) != expected or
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
    from cloudstory.evaluation.story_quality import total_score
    return templates.TemplateResponse(request=request, name='episode.html',
                                      context={'episode': get(eid), 'total_score': total_score})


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


@app.get('/auto-run-v2', response_class=HTMLResponse, dependencies=[Depends(owner_authenticated)])
def auto_console_v2(request: Request):
    return templates.TemplateResponse(request=request, name='auto_run_v2.html',
                                      context={'episode': None, 'live_enabled': settings.live_enabled,
                                               'activity': repo.live_activity() if settings.live_enabled else None})


@app.get('/auto-run-v2/{eid}', response_class=HTMLResponse, dependencies=[Depends(owner_authenticated)])
def auto_monitor_v2(request: Request, eid: uuid.UUID):
    from cloudstory.evaluation.auto_policy import PANELS, TERMINAL, V2, gate_evidence
    from cloudstory.evaluation.story_quality import decision, rubric, total_score
    from cloudstory.story.story_v2 import copy_text
    run = repo.auto_run(str(eid))
    if not run or run['policy_version'] != V2:
        raise HTTPException(404, 'Auto Run V2 not found')
    row = repo.get(str(eid))
    artifacts = {a['kind']: a for a in row['artifacts'] if a['revision'] == row['revision']}
    final = artifacts.get('final')
    approved = any(a['kind'] == 'final' and a['revision'] == row['revision'] and final
                   and a['sha256'] == final['sha256'] for a in row['approvals'])
    manual = {a['kind'] for a in row['approvals'] if a['kind'] in PANELS and a['revision'] == row['revision']
              and a['source'] == 'manual' and a['actor'] == 'owner'
              and a['sha256'] == artifacts.get(a['kind'], {}).get('sha256')}
    review = None
    target = next((k for k in reversed((*PANELS,'final')) if k in artifacts), None)
    if (target and target not in manual and settings.live_enabled and row['provider'] == 'live'
            and row['status'] == run['current_stage'] == 'BLOCKED_CONTENT' and not run['cancel_requested']
            and not any((op['cost_unknown'] or op['outcome'] != 'COMPLETED' or op['reservation_usd'])
                        and not (op['name'] == 'anchor_recovery_qc' and row.get('accepted_anchor_hold'))
                        for op in row['operations'])):
        try:
            gate = gate_evidence(run['policy'], target, artifacts, accepted_hold=row.get('accepted_anchor_hold'),
                                 owner_anchor=target == 'anchor', manual_review=target != 'anchor',
                                 owner_final=target == 'final')
            key = 'anchor_recovery_qc' if target == 'anchor' and 'anchor_recovery_qc' in artifacts else target+'_qc'
            report = artifacts[key]['content']['report']
            panels = artifacts['story']['content']['panels']
            copies = {p['sequence']:copy_text(p) for p in panels}
            seen = {item['sequence']:item['text'] for item in report['transcriptions']}
            lines = [dict(n=n, expected=copies[n], observed=seen[n], dialogue=panels[n-1]['dialogue'],
                          suspect=bool(seen[n] and seen[n] != copies[n] and any(
                              seen[n].strip() in text for i,text in copies.items() if i != n)))
                     for n in sorted(seen)]
            review = dict(gate, lines=lines, label='bộ ảnh cuối' if target == 'final' else f'cảnh {lines[0]["n"]}')
        except (KeyError, ValueError, TypeError, IndexError):
            pass  # A missing, invalid or unsafe report cannot be overridden.
    from cloudstory.evaluation.auto_policy import independent_live, silent_review
    silent = None
    if (settings.live_enabled and row['provider'] == 'live' and row['status'] == 'BLOCKED_CONTENT'
            and independent_live(run['policy']) and run.get('unexpired') and not run['cancel_requested']):
        draft = next((k for k in PANELS if k not in artifacts), None)
        if draft:
            try:
                info = silent_review(artifacts, draft)
                silent = dict(info, target=draft, source_workflow=row['workflow_id'],
                              observed=artifacts[draft + '_draft_qc']['content']['report']['transcriptions'][0]['text'])
            except (ValueError, KeyError, TypeError, IndexError):
                pass
    retirement = None
    if row['provider'] == 'live' and row['status'] in TERMINAL - {'CANCELLED','COMPLETE'}:
        try:
            retirement = repo.retirement_offer(str(eid))
        except Conflict:
            pass
    return templates.TemplateResponse(request=request, name='auto_run_v2.html', context={
        'retirement': retirement, 'silent': silent,
        'episode': row, 'artifacts': artifacts, 'policy': run['policy'], 'approved': approved,
        'manual_panels': manual, 'anchor_review': review,
        'decision': decision, 'total_score': total_score, 'rubric': rubric,
        'terminal': row['status'] in TERMINAL, 'expires_at': run['expires_at']})


@app.get('/manual', response_class=HTMLResponse)
def manual(request: Request):
    return templates.TemplateResponse(request=request, name='manual.html', context={})
