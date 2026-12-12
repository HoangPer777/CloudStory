"""Deterministic caption band; never alter approved dialogue to fit."""
import io
import unicodedata
import warnings
from PIL import Image, ImageDraw, ImageFont
from cloudstory.rendering.storage import sha256

WIDTH, HEIGHT, BAND = 1024, 1536, 288


def png_image(raw):
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(raw)) as source:
            if source.format != 'PNG' or source.width * 3 != source.height * 2:
                raise ValueError('Expected standalone vertical 2:3 PNG')
            if source.width > 4096 or source.height > 6144:
                raise ValueError('Image dimensions exceed limit')
            source.load()
            return source.convert('RGB')


def layout(text, font_path):
    font = ImageFont.truetype(str(font_path), 32)
    missing = bytes(font.getmask('\uffff'))
    if len(text) > 500 or any(unicodedata.category(c).startswith('C') and c != '\n' for c in text):
        raise ValueError('Dialogue too long or contains unsupported controls')
    for char in set(text) - {' ', '\n'}:
        if bytes(font.getmask(char)) == missing:
            raise ValueError('Font does not support a dialogue glyph')
    lines, line = [], ''
    for char in text:
        if char == '\n':
            lines.append(line)
            line = ''
        elif font.getlength(line + char) > WIDTH - 96:
            lines.append(line)
            line = char
        else:
            line += char
    lines.append(line)
    if len(lines) * 44 > BAND - 56:
        raise ValueError('Dialogue overflow; edit and approve story before images')
    return font, lines


def render(raw, dialogue, font_path, *, dialogue_in_image=False):
    if dialogue_in_image:
        source = png_image(raw)  # Validate without resizing or duplicating the model-rendered text.
        return raw, {'dialogue': dialogue, 'text': '\n'.join(line['text'] for line in dialogue),
                     'font_sha256': None, 'renderer_version': 'image-dialogue/v1',
                     'width': source.width, 'height': source.height}
    text = '\n'.join(line['text'] for line in dialogue)
    font, lines = layout(text, font_path)
    source = png_image(raw)
    source.thumbnail((WIDTH, HEIGHT - BAND), Image.Resampling.LANCZOS)
    canvas = Image.new('RGB', (WIDTH, HEIGHT), '#EEDFC8')
    canvas.paste(source, ((WIDTH - source.width)//2, (HEIGHT - BAND - source.height)//2))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0, HEIGHT-BAND, WIDTH, HEIGHT), fill='#FFF8EB')
    for i, line in enumerate(lines):
        draw.text((48, HEIGHT-BAND+28+i*44), line, font=font, fill='#26364C', anchor='lt')
    stream = io.BytesIO()
    canvas.save(stream, format='PNG')
    from pathlib import Path
    return stream.getvalue(), {'dialogue': dialogue, 'text': text, 'font_sha256': sha256(Path(font_path).read_bytes()),
                               'renderer_version': 'caption-band/v1', 'width': WIDTH, 'height': HEIGHT}
