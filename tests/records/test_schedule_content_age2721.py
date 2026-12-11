"""The click binds every displayed content field, without sender configuration."""
from unittest import TestCase

from campaign_tool.records import schedule_content


class ContentDigestTests(TestCase):
    def setUp(self):
        self.fields = ['draft-1', 4, ('to@example.invalid',), ('cc@example.invalid',),
                       'Synthetic subject', 'Edited body\n']

    def test_each_field_changes_digest(self):
        original = schedule_content.digest(*self.fields)
        alternatives = ['draft-2', 5, ('other@example.invalid',), (), 'Other subject', 'Edited body']
        for index, alternative in enumerate(alternatives):
            fields = self.fields.copy()
            fields[index] = alternative
            with self.subTest(index=index):
                self.assertNotEqual(original, schedule_content.digest(*fields))
        self.assertEqual(original, schedule_content.digest(*self.fields))

    def test_to_and_cc_are_distinct_ordered_fields(self):
        first = schedule_content.digest('x', 0, ('a@example.invalid',), ('b@example.invalid',), 's', 'b')
        second = schedule_content.digest('x', 0, ('b@example.invalid',), ('a@example.invalid',), 's', 'b')
        self.assertNotEqual(first, second)

    def test_missing_or_ambiguous_values_refuse(self):
        for index, value in ((0, ''), (1, True), (1, -1), (2, ()), (2, 'a@example.invalid'),
                             (3, None), (4, ''), (5, ''), (2, ('bad address',))):
            fields = self.fields.copy()
            fields[index] = value
            with self.subTest(index=index, value=value), self.assertRaises(ValueError):
                schedule_content.digest(*fields)
