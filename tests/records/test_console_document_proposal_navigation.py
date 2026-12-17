"""Existing /documents handler: proposal IDs identify review-only rows."""
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from campaign_tool.records import console_documents
from tests.records.test_console_documents import H1, RUN, build, put

P1, P2 = 'a' * 64, 'b' * 64
H3 = '3' * 64


class ProposalNavigation(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name)
        build(self.project)
        self.proposals = self.project / 'run-outputs' / RUN / 'outcomes' / 'gap-proposals.json'

    def page(self, agency=None):
        handler = Mock(path='/documents' + ('?agency=' + agency if agency else ''),
                       options={'project': self.project, 'run_id': RUN})
        self.assertTrue(console_documents.serve(handler))
        handler._fail.assert_not_called()
        handler._send.assert_called_once()
        status, html = handler._send.call_args.args
        self.assertEqual(status, 200)
        return html

    def set_proposals(self, *sections):
        put(self.proposals, {'schema': 'records-gap-proposals-v1', 'run_id': RUN, 'agencies': [
            {'agency_id': agency, 'requests': [{'proposals': rows}]} for agency, rows in sections
        ]})

    def test_unique_id_links_to_its_review_row_with_existing_source(self):
        self.set_proposals(('alpha-pd', [{'proposal_id': P1, 'question': 'First review question?',
                                         'review_required': True, 'evidence_kind': 'document',
                                         'item_id': 'i-a', 'page': 2}]))
        page = self.page('alpha-pd')
        self.assertEqual(page.count('id="proposal-' + P1 + '"'), 1)
        row = page.split('id="proposal-' + P1 + '"', 1)[1].split('</li>', 1)[0]  # the plain line G reads
        self.assertIn('First review question?', row)
        self.assertIn('Not proven: review required.', row)
        self.assertIn(f'href="/page?doc={H1[:12]}&amp;p=2"', row)
        self.assertNotIn(P1, row)  # the id itself stays in the technical box
        self.assertIn('review required, not publishable', page.split('class="tech"', 1)[1])
        self.assertIn('id="proposal-' + P1 + '"', self.page())

    def test_duplicate_ids_are_text_only_even_after_agency_filtering(self):
        self.set_proposals(('alpha-pd', [{'proposal_id': P1, 'question': 'Alpha?'}]),
                           ('beta-so', [{'proposal_id': P1, 'question': 'Beta?'}]))
        for agency in (None, 'alpha-pd'):
            with self.subTest(agency=agency):
                page = self.page(agency)
                self.assertIn(P1, page)
                self.assertNotIn('id="proposal-' + P1 + '"', page)
                self.assertNotIn('href="#proposal-' + P1 + '"', page)

    def test_missing_id_and_other_agency_do_not_get_a_target(self):
        self.set_proposals(('alpha-pd', [{'question': 'Unidentified question?'}]),
                           ('beta-so', [{'proposal_id': P2, 'question': 'Beta only?'}]))
        page = self.page('alpha-pd')
        self.assertIn('ID unavailable', page)
        self.assertIn('Unidentified question?', page)
        self.assertNotIn('id="proposal-', page)
        self.assertNotIn(P2, page)
        self.assertNotIn('Beta only?', page)
        self.assertIn('id="proposal-' + P2 + '"', self.page('beta-so'))

    def test_leads_that_read_alike_are_one_line_and_each_keeps_its_page_and_anchor(self):
        # AGE-3184 census 12-16 (throwaway copy, GET only): one office listed 48 leads that read as 2 lines, the same
        # quote and page in 24 alike documents each. Contract: alike leads (same strength, quote, page and question)
        # are one line, "<strength>, N like this.", where the first sits, with a numbered link to each lead's own page;
        # each lead's anchor sits on its number. A lead that differs in any word, or has no page link, stays apart.
        # Fails if a lead loses its page link or anchor, or two leads that read differently join.
        received = self.project / 'run-outputs' / RUN / 'outcomes' / 'received-items.json'
        doc = json.loads(received.read_text())
        doc['items'].append(dict(doc['items'][1], item_id='i-a2', original_sha256=H3))
        put(received, doc)
        P3, P4, P5 = 'c' * 64, 'd' * 64, 'e' * 64

        def lead(ident, item, **extra):
            return {'proposal_id': ident, 'question': 'Does page 2 allow sharing?', 'quote': 'shared with others',
                    'review_required': True, 'evidence_kind': 'document', 'item_id': item, 'page': 2,
                    'confidence': 'low', **extra}

        alike = [lead(P1, 'i-a'), lead(P3, 'i-a2')]
        apart = [lead(P4, 'i-a', question='Another question?'), lead(P5, 'i-missing')]
        for rows in (alike + apart, apart[::-1] + alike[::-1]):
            with self.subTest(first=rows[0]['proposal_id'][0]):
                self.set_proposals(('alpha-pd', rows))
                page = self.page('alpha-pd')
                found = page.split('<h3>Possible findings</h3>', 1)[1].split('</ul>', 1)[0]
                lines = re.findall(r'<li[^>]*>(.*?)</li>', found)
                self.assertEqual(len(lines), 3, lines)
                (one,) = [line for line in lines if 'like this' in line]
                self.assertTrue(one.startswith('<strong>Weak lead, 2 like this.</strong> “shared with others” (page 2) '
                                               'Does page 2 allow sharing? Not proven: review required.'), one)
                self.assertIn(f'<a id="proposal-{P1}" href="/page?doc={H1[:12]}&amp;p=2" aria-label="Open lead 1 of 2">1'
                              '</a>', one)
                self.assertIn(f'<a id="proposal-{P3}" href="/page?doc={H3[:12]}&amp;p=2" aria-label="Open lead 2 of 2">2'
                              '</a>', one)
                for ident in (P1, P3, P4, P5):
                    self.assertEqual(page.count('id="proposal-%s"' % ident), 1, ident)
                self.assertEqual(found.count('Another question?'), 1)
                self.assertEqual(found.count('shared with others'), 3)  # the alike line, P4 and the unlinked P5
                self.assertEqual(found.count('<a href="/page?doc='), 1)  # P4 keeps its own page link
