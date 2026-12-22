"""Pinned Qwen transport and versioned text recipe; validation after durable receipt."""
import json
import math
import unicodedata
from cloudstory.providers.openrouter import API_ROOT, ProviderResult, _cost, _request_id, _usage

MODEL = 'qwen/qwen3-embedding-8b'
PROVIDER = 'nebius'
DIMENSIONS = 4096
RECIPE = 'qwen-novelty/v1'


def profile_text(content, view, role):
    fields = {'topic': ('title', 'wish', 'setting', 'prop'),
              'plot': ('conflict', 'turn', 'payoff')}[view]
    text = '\n'.join(k + ': ' + ' '.join(unicodedata.normalize('NFC', content[k]).split()) for k in fields)
    if role == 'query':
        text = 'Instruct: Retrieve narrative premises or plots that paraphrase or repeat this story.\nQuery: ' + text
    elif role != 'document':
        raise ValueError('Invalid embedding role')
    return text


def vectors_from_response(raw, count):
    data = json.loads(raw)
    if (type(count) is not int or not 1 <= count <= 20 or not isinstance(data, dict)
            or data.get('model') != MODEL or not isinstance(data.get('data'), list)
            or len(data['data']) != count):
        raise ValueError('Embedding model/count mismatch')
    indexed = {}
    for item in data['data']:
        if not isinstance(item, dict):
            raise ValueError('Invalid embedding item')
        index, vector = item.get('index'), item.get('embedding')
        if (type(index) is not int or index not in range(count) or index in indexed
                or not isinstance(vector, list) or len(vector) != DIMENSIONS
                or any(type(x) not in (int, float) or not math.isfinite(x) for x in vector)):
            raise ValueError('Invalid embedding vector/index')
        norm = math.hypot(*vector)
        if not math.isfinite(norm) or norm == 0:
            raise ValueError('Invalid embedding norm')
        indexed[index] = [x / norm for x in vector]
    return [indexed[i] for i in range(count)]


class EmbeddingsClient:
    def __init__(self, transport):
        self.transport = transport

    def embed(self, texts):
        if (not isinstance(texts, list) or not 1 <= len(texts) <= 20
                or any(not isinstance(t, str) or not t.strip() or len(t) > 16000 for t in texts)):
            raise ValueError('Bounded nonempty embedding inputs required')
        response = self.transport._post_json(API_ROOT + '/embeddings', {
            'model': MODEL, 'input': texts, 'encoding_format': 'float',
            'provider': {'only': [PROVIDER], 'quantizations': ['bf16'], 'allow_fallbacks': False,
                         'data_collection': 'deny', 'require_parameters': True}})
        # Do not discard a charged, malformed result before the caller preserves it.
        return ProviderResult(json.dumps(response, ensure_ascii=False), None, _cost(response),
                              _request_id(response), 'stop', usage=_usage(response))
