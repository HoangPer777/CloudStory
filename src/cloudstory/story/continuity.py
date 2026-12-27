"""Only same-age, relevant preceding scenes may supply visual continuity."""


def related(panels, scene):
    prior = panels[:scene['sequence'] - 1]
    same_age = [p for p in prior if p['age'] == scene['age']]
    location = next((p['sequence'] for p in reversed(same_age)
                     if p['location'] == scene['location']), None)
    cast = {c: next((p['sequence'] for p in same_age if c in p['characters']), None)
            for c in scene['characters']}
    return {'location': location, 'cast': cast,
            'anchors': sorted({n for n in [location, *cast.values()] if n})}


def reference_order(links):
    """Prefer the location, then parent identity, then the same-age Mây anchor."""
    cast = links['cast']
    candidates = [links['location'], cast.get('MOTHER'), cast.get('FATHER'), cast.get('MAY')]
    return list(dict.fromkeys(n for n in candidates if n))[:2]
