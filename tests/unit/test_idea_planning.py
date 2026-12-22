import json
import unicodedata
import unittest

from cloudstory.evaluation.novelty import FIELDS, parse_ideas, validate_review
from cloudstory.persistence.repository import Conflict
from cloudstory.persistence.vectors import normalized_content, vector_literal


class IdeaContractTests(unittest.TestCase):
    def setUp(self):
        self.idea = {k: 'Mây chơi cùng mây trời' for k in FIELDS}

    def test_bounded_ideas(self):
        self.assertEqual(parse_ideas(json.dumps({'ideas': [self.idea]})), [self.idea])
        for body in ({'ideas': []}, {'ideas': [self.idea] * 6}, {'ideas': [self.idea], 'extra': 1},
                     {'ideas': [{**self.idea, 'wish': ' '}]}, {'ideas': [{**self.idea, 'turn': 'x' * 401}]}):
            with self.assertRaises(ValueError):
                parse_ideas(json.dumps(body))

    def test_nfc_whitespace_casefold_without_removing_vietnamese_accents(self):
        other = {k: unicodedata.normalize('NFD', ' MÂY  CHƠI\n CÙNG MÂY TRỜI ') for k in FIELDS}
        self.assertEqual(normalized_content(self.idea), normalized_content(other))
        self.assertNotEqual(normalized_content(self.idea), normalized_content({k: 'May choi cung may troi' for k in FIELDS}))
        with self.assertRaises(Conflict):
            normalized_content({'title': 'incomplete'})

    def test_advisory_review_fails_closed(self):
        item = {'id': 'a', 'novel': True, 'canon_ok': True, 'uncertain': False,
                'duplicate_of': [], 'reason': 'DIFFERENT'}
        def review(decisions):
            return validate_review(json.dumps({'decisions': decisions}), {'a'}, {'old'})
        self.assertTrue(review([item])['a'])
        for change in ({'novel': False}, {'canon_ok': False}, {'uncertain': True},
                       {'duplicate_of': ['old']}, {'reason': 'SAME_PLOT'}):
            self.assertFalse(review([{**item, **change}])['a'])
        for decisions in ([], [item, item], [{**item, 'id': []}], [{**item, 'novel': 1}],
                          [{**item, 'duplicate_of': ['invented']}], [{**item, 'reason': 'OK'}]):
            with self.assertRaises(ValueError):
                review(decisions)

    def test_vector_search_literal_is_not_sql_input(self):
        for vector in ([], [0] * 4096, [True] * 4096, ['1); DROP TABLE x'] * 4096):
            with self.assertRaises(Conflict):
                vector_literal(vector)
        self.assertTrue(vector_literal([1] + [0] * 4095).startswith('[1.0,0.0'))
