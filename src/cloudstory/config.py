"""Local runtime settings; live generation and no-login review are opt-in."""
from dataclasses import dataclass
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

    @classmethod
    def load(cls):
        database = os.environ.get('CLOUDSTORY_DATABASE_URL', '')
        token = os.environ.get('CLOUDSTORY_REVIEW_TOKEN', '')
        no_auth = os.environ.get('CLOUDSTORY_LOCAL_NO_AUTH') == 'owner-approved-local-only'
        if not database or (not no_auth and len(token) < 32):
            raise RuntimeError('Database configuration and review credential (32+ characters) required')
        return cls(database, token, os.environ.get('TEMPORAL_ADDRESS', 'foundation-temporal:7233'),
                   os.environ.get('CLOUDSTORY_TASK_QUEUE', 'cloudstory-foundation'),
                   os.environ.get('CLOUDSTORY_ENABLE_LIVE') == 'owner-approved-one-episode',
                   os.environ.get('CLOUDSTORY_MEDIA_ROOT', '/app/media'),
                   os.environ.get('CLOUDSTORY_CANON_ROOT', '/app/canon'),
                   os.environ.get('CLOUDSTORY_FONT_PATH', '/app/fonts/NotoSans.ttf'),
                   os.environ.get('CLOUDSTORY_REFERENCE_PATH', '/app/references/may-character-sheet.png'),
                   no_auth,
                   os.environ.get('CLOUDSTORY_OPENROUTER_API_KEY_SHA256', '').lower())
