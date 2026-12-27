"""Local runtime settings; live generation and no-login review are opt-in."""
from dataclasses import dataclass
import hashlib
import os


@dataclass(frozen=True)
class Settings:
    database_url: str
    review_token: str
    temporal_address: str
    task_queue: str
    live_enabled: bool = False
    media_root: str = '/app/media'
    canon_root: str = '/app/canon'
    font_path: str = '/app/fonts/NotoSans.ttf'
    reference_path: str = '/app/references/may-character-sheet.png'
    local_no_auth: bool = False
    openrouter_key_fingerprint: str = ''
    daily_enabled: bool = False
    daily_day_stop_usd: str = '0.50'
    daily_month_stop_usd: str = '0.50'
    daily_min_free_bytes: int = 1073741824

    @classmethod
    def load(cls):
        database = os.environ.get('CLOUDSTORY_DATABASE_URL', '')
        token = os.environ.get('CLOUDSTORY_REVIEW_TOKEN', '')
        no_auth = os.environ.get('CLOUDSTORY_LOCAL_NO_AUTH') == 'owner-approved-local-only'
        if not database or (not no_auth and len(token) < 32):
            raise RuntimeError('Database configuration and review credential (32+ characters) required')
        key = os.environ.get('OPENROUTER_API_KEY', '')
        return cls(database, token, os.environ.get('TEMPORAL_ADDRESS', 'foundation-temporal:7233'),
                   os.environ.get('CLOUDSTORY_TASK_QUEUE', 'cloudstory-foundation'),
                   os.environ.get('CLOUDSTORY_ENABLE_LIVE') == 'owner-approved-one-episode',
                   os.environ.get('CLOUDSTORY_MEDIA_ROOT', '/app/media'),
                   os.environ.get('CLOUDSTORY_CANON_ROOT', '/app/canon'),
                   os.environ.get('CLOUDSTORY_FONT_PATH', '/app/fonts/NotoSans.ttf'),
                   os.environ.get('CLOUDSTORY_REFERENCE_PATH', '/app/references/may-character-sheet.png'),
                   no_auth,
                   hashlib.sha256(key.encode()).hexdigest() if key else '',
                   os.environ.get('CLOUDSTORY_ENABLE_DAILY') == 'owner-approved-daily-campaign',
                   os.environ.get('CLOUDSTORY_DAILY_DAY_STOP_USD', '0.50'),
                   os.environ.get('CLOUDSTORY_DAILY_MONTH_STOP_USD', '0.50'),
                   int(os.environ.get('CLOUDSTORY_DAILY_MIN_FREE_BYTES', '1073741824')))
