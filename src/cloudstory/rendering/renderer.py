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


def caption_text(dialogue):
    from cloudstory.story.story_v2 import NAMES
    return '\n'.join((NAMES[line['speaker']] + ': ' if line['speaker'] in NAMES else '')
                      + line['text'] for line in dialogue)


def mock_reader_panel(frame, font_path):
    """A typeset rehearsal card, not an AI drawing or a new character reference."""
    import math

    from cloudstory.story.story_v2 import NAMES
    page = Image.new('RGB', (WIDTH, HEIGHT), '#fff8e9')
    draw = ImageDraw.Draw(page)
    ink, leaf, clay = '#293f36', '#526e55', '#a6472c'
    small = ImageFont.truetype(str(font_path), 28)
    body = ImageFont.truetype(str(font_path), 41)
    speech = ImageFont.truetype(str(font_path), 36)
    n = frame['sequence']
    draw.text((70, 56), 'MÂY STUDIO    /    BẢN MÔ PHỎNG', fill=leaf, font=small)
    draw.text((954, 56), f'0{n}   /   05', fill=leaf, anchor='ra', font=small)
    draw.line((70, 115, 954, 115), fill=leaf, width=2)
    # A paper sun, window, ladle and radio identify the five beats of the offline fixture.
    sky = ('#b9c6ca', '#d5dacf', '#ffe7bb', '#ffe0a3', '#ffe4a8')[n-1]
    draw.rounded_rectangle((70, 165, 954, 805), radius=42, fill=sky)
    draw.ellipse((135, 523, 880, 792), fill='#a3af87')
    draw.rounded_rectangle((70, 623, 954, 805), radius=42, fill='#d5a781')
    for x in (180, 820):
        draw.line((x, 165, x, 622), fill=leaf, width=26)
    draw.line((70, 622, 954, 622), fill=leaf, width=26)
    if n in (2, 3, 5):
        x, y = ((385, 407) if n == 5 else (508, 405))
        paper = '#ffd165' if n == 2 else '#f6cb80'
        rays = []
        for i in range(24):
            angle = i * math.pi / 12
            radius = 191 if i % 2 == 0 else 128
            rays.append((x + radius * math.cos(angle), y + radius * math.sin(angle)))
        draw.polygon(rays, fill=paper, outline=clay, width=4)
        for dx in (-1, 1):
            draw.ellipse((x+dx*48-7, y-18, x+dx*48+7, y+3), fill=ink)
            draw.ellipse((x+dx*75-18, y+9, x+dx*75+18, y+32), fill='#e78868')
        draw.arc((x-32, y-10, x+32, y+46), 15, 165, fill=ink, width=5)
    if n == 1:
        draw.ellipse((368, 273, 649, 553), fill='#fff8e9', outline=ink, width=10)
        draw.line([(463, 457), (508, 413), (508, 303)], fill=clay, width=12)
    if n in (4, 5):
        start, end = ((128, 550), (579, 398)) if n == 4 else ((589, 716), (681, 351))
        draw.line((start, end), fill='#945937', width=38)
        x, y = end
        draw.ellipse((x-104, y-70, x+104, y+70), fill='#945937')
        draw.ellipse((x-82, y-52, x+82, y+45), fill='#c48050')
        if n == 4:
            draw.rounded_rectangle((70, 496, 234, 621), radius=47, fill='#f1b088', outline=ink, width=4)
        else:
            draw.rounded_rectangle((250, 585, 497, 748), radius=22, fill=leaf, outline=ink, width=6)
            draw.ellipse((275, 605, 394, 724), fill=ink)
            draw.ellipse((420, 610, 468, 658), fill=paper)
    if frame.get('repair_only'):
        draw.text((945, 840), 'Bản sửa', font=small, fill=clay, anchor='ra')

    def paragraph(text, y, font, color):
        line = ''
        for word in text.split():
            value = (line + ' ' + word).strip()
            if line and font.getlength(value) > 868:
                draw.text((73, y), line, font=font, fill=color)
                line, y = word, y + 58
            else:
                line = value
        draw.text((73, y), line, font=font, fill=color)
        return y + 58

    moment = frame['moment']
    draw.text((73, 840), f"Mây {moment['age']} tuổi   ·   {moment['location']}", font=small, fill=leaf)
    bottom = paragraph(moment['action'], 907, body, ink) + 38
    for line in frame['lettering']:
        name = NAMES.get(line['speaker'])
        bottom = paragraph((name + ': ' if name else '') + line['text'], bottom, speech, clay) + 18
    if bottom > HEIGHT:
        raise ValueError('Offline storyboard would clip the text')
    stream = io.BytesIO()
    page.save(stream, format='PNG')
    return stream.getvalue()


def render(raw, dialogue, font_path, *, dialogue_in_image=False, creative=False):
    if creative and not dialogue:
        image = png_image(raw)
        return raw, {'dialogue': [], 'text': '', 'font_sha256': None, 'renderer_version': 'silent/v2',
                     'width': image.width, 'height': image.height}
    if dialogue_in_image:
        source = png_image(raw)  # Validate without resizing or duplicating the model-rendered text.
        return raw, {'dialogue': dialogue, 'text': '\n'.join(line['text'] for line in dialogue),
                     'font_sha256': None, 'renderer_version': 'image-dialogue/v1',
                     'width': source.width, 'height': source.height}
    text = caption_text(dialogue)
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
