"""Plan the shot from the frozen beat; never ask an illustrator to rewrite it."""


def shot(scene, previous):
    if scene.get('in_scene_text'):
        camera = 'Over the shoulder, readable prop and hand in foreground'
    elif not scene['dialogue']:
        camera = 'Close reaction shot, let gaze and gesture tell the story'
    elif previous and previous['timeline'] != scene['timeline']:
        camera = 'Wide establishing shot, make the change of age and place unmistakable'
    elif len(scene['characters']) > 1:
        camera = 'Eye-level group shot, clear eyelines between speakers'
    else:
        camera = 'Medium shot at Mây’s eye level, action in the foreground'
    return camera


STYLE = """One standalone vertical 2:3 Vietnamese storybook comic illustration.
One frozen moment. Never a grid, collage, inset, sequence, reference sheet or watermark.
Use the supplied master for identity and rendering, NOT its labels, poses or layout.
Rough dark brown ink contours, broken hair strokes, colored-pencil blush and hatching,
layered uneven pigment on grainy cream paper. Dusty ochre, moss, peach and cool night blues;
light specific to the scene. Everyday Vietnamese surroundings, clear foreground and depth.
No photorealism, 3D, anime, flat vector or glossy gradients. Keep faces, hands and key
props readable. Avoid extra people, duplicated objects or extra events."""

IDENTITY = {
    8: """Mây, Vietnamese girl aged 8. Use the CHILD views: small limbs, round face,
oval eyes with clear whites and small pupils, tousled short dark bob, gold star clip
as visible in reference (never mirror). Cream knit and moss overalls unless specified.""",
    25: """Mây aged 25, the SAME Vietnamese girl grown up. Use the ADULT vignette
at bottom right for identity, not its setting. Preserve oval eyes, face resemblance,
loose dark flyaways, slightly longer or low-tied hair. Adult proportions, simple neutral
clothes. No child overalls, no childhood clip worn by default. Not necessarily tired.""",
}


def cast_for_shot(pack, panel, frame):
    from .series_pack import visual_lock
    cast = []
    for actor in frame['characters']:
        name, view = actor['id'], actor['visibility']
        # A visibility override REPLACES, rather than negates, the rest of the design.
        if view == 'VISIBLE':
            lock = visual_lock(pack, 'family', f"{name}_{panel['age']}")
            cast.append({**actor, 'identity': lock})
        else:
            cast.append({'id': name, 'visibility': view,
                         'only': 'One hand, nothing else.' if view == 'HAND_ONLY'
                         else 'Voice only. Entirely out of frame.'})
    return cast
