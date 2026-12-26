"""S1: campaign tabs must not expose internal progress or break decision destinations."""
import re

from unittest import mock

from campaign_tool.records import approval_queue, console_pages
from tests.records.test_admin_panel import ServerCase
from tests.records.test_console_layout import Markup


class NavigationTabs(ServerCase):
    def setUp(self):
        with mock.patch.object(approval_queue, '_now', return_value='2026-11-04T00:00:00Z'):
            super().setUp()

    def get(self, path):
        return self.http.send('GET', path, headers={'Content-Length': None, 'Content-Type': None})

    def test_home_tab_targets_and_decisions(self):
        status, _, html = self.get('/')
        self.assertEqual(status, 200)
        self.assertIn('class="tabs"', html)
        tabs = html.split('<nav aria-label="Sections" class="tabs">', 1)[1].split('</nav>', 1)[0]
        primary, more = tabs.split('<details class="more">', 1)
        # Home has the same bar as every other page: Home, Agencies, Approve, Findings, then System.
        self.assertEqual(re.findall(r'<a href="([^"]+)"[^>]*>(?:<svg.*?</svg>)?([^<]+)</a>', primary),
                         [('/?view=all', 'Home'), ('/board', 'Agencies'), ('/approve', 'Approve'),
                          ('/findings', 'Findings')])
        self.assertIn('System</summary>', more)
        self.assertIn('<a href="/timeline">What happened</a>', more)
        self.assertIn('/settings', Markup(more).links)
        self.assertEqual(Markup(tabs).current, ['/?view=all'])
        self.assertNotIn('/send', Markup(tabs).links)
        for text in ('of 22', 'Go-live', 'Pipeline progress', 'golive-status', '>Health</a>', '>Data age</a>'):
            self.assertNotIn(text, html)
        decide = html.split('<section id="decide">', 1)[1].split('<section id="home-overview">', 1)[0]
        actions = re.findall(r'<a class="decision-action" href="([^"]+)"', decide)
        self.assertEqual(actions, ['/approve?id=' + self.draft_row['id']])
        status, _, approval = self.get(actions[0])
        self.assertEqual(status, 200)
        self.assertIn('/review?id=' + self.draft_row['id'], approval)
        for route in ('/board', '/timeline'):
            status, _, page = self.get(route)
            self.assertEqual(status, 200)
            self.assertEqual(Markup(page).current, [route])

    def test_internal_routes_not_in_navigation_but_still_serve(self):
        internal = {'/golive', '/stages', '/health'}
        self.assertTrue(internal.isdisjoint(url for _, url in console_pages.nav_links()))
        for route in {'/', '/board', '/timeline', '/settings'} | internal:
            with self.subTest(route=route):
                status, _, html = self.get(route)
                self.assertEqual(status, 200)
                self.assertIn('content="noindex,nofollow"', html)
                nav = html.split('<nav ', 1)[1].split('</nav>', 1)[0]
                self.assertTrue(internal.isdisjoint(Markup(nav).links))
                if route == '/':
                    self.assertTrue(internal.isdisjoint(Markup(html).links))
