"""Derived, reproducible board; no mutation of the owner-approved story."""
from .art_director import shot
from .continuity import related


def storyboard(story, *, direction=None):
    panels = story['panels']
    if direction is not None:
        from .scene_plan import direct_frame
        return [direct_frame(direction, scene) for scene in panels]
    board = []
    for i, scene in enumerate(panels):
        camera = shot(scene, panels[i-1] if i else None)
        if board and board[-1]['camera'] == camera:
            camera = 'Reverse three-quarter view; keep the same eyeline and screen direction'
        links = related(panels, scene)
        board.append({'sequence': i+1, 'camera': camera, 'continuity': links,
                      'visual_history': [
                          {k: panels[n-1][k] for k in ('sequence', 'location', 'setting', 'characters', 'action')}
                          for n in links['anchors']]})
    return board
