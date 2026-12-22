"""Synthetic layout and live route coverage; no external records or assets."""
import threading
from html.parser import HTMLParser

from campaign_tool.records import console_layout as layout
from campaign_tool.records.outcomes.reading import BANNER
from tests.records.export_console import serve_export
from tests.records.test_admin_panel import Base, Http, RUN, AS_OF, tree_state

# Pages already in the approved task shell (AGE-3184): grouped System menu, icon tabs. Each redesign adds its path.
TASK_SHELL = ("/findings", "/board", "/findings/review", "/facts", "/ocr-review", "/runs", "/packets", "/drafts",
              "/next-steps", "/settings", "/calendar", "/documents", "/dashboard")


class Markup(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.links, self.current, self.ids, self.tags = [], [], [], []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self.tags.append(tag)
        if 'id' in a:
            self.ids.append(a['id'])
        if tag == 'a':
            self.links.append(a['href'])
            if 'aria-current' in a:
                self.current.append(a['href'])


class LayoutTests(Base):
    def test_nav_order_and_active(self):
        more = layout.more_links()
        self.assertEqual(more[:len(layout.MORE)], layout.MORE)
        expected = [url for _, url in layout.LINKS + more]
        for active, current in ((None, []), ('Calendar', ['/calendar']), ('unknown', []),
                                ('<script>', [])):
            with self.subTest(active=active):
                html = layout.nav(active)
                parsed = Markup(html)
                self.assertEqual(parsed.links, expected)
                self.assertEqual(parsed.current, current)
                self.assertNotIn('<script', html)
                self.assertIn('<summary>More</summary>', html)
        positions = [layout.nav().index('>' + label + '</a>') for label, _ in layout.LINKS]
        self.assertEqual(positions, sorted(positions))

    def test_shell_escapes_title_and_is_asset_free(self):
        html = layout.shell('<b>x</b>', '<p class="overdue">OVERDUE</p>')
        self.assertIn('<title>&lt;b&gt;x&lt;/b&gt;</title>', html)
        # The privacy line in plain words (AGE-3184), never the reports' upper-case banner.
        self.assertIn('<p class="notice">Private. Do not share or publish anything on this page.</p>', html)
        self.assertNotIn(BANNER, html)
        self.assertIn('noindex,nofollow', html)
        self.assertIn('.overdue{color:var(--coral);font-weight:700}', html)
        self.assertIn('--coral:#b83d2c', html)  # the public site's coral, not a new colour
        self.assertIn('<style media="(max-width:699px)">', html)
        self.assertEqual(Markup(html).ids, ['content'])
        for forbidden in ('<script', 'http://', 'https://'):
            self.assertNotIn(forbidden, html)

    def test_every_page_and_nav_destination_is_read_only(self):
        # Missing/stale optional inputs must still render the shared shell.
        self.outputs.mkdir(parents=True)
        for populated in (False, True):
            if populated:
                self.full()
            server = serve_export(self.project, RUN, actor='operator-1', as_of=AS_OF,
                                  system=False, run_report_path=self.project / 'report.json')
            thread = threading.Thread(target=server.serve_forever,
                                      kwargs={'poll_interval': 0.01}, daemon=True)
            thread.start()
            try:
                client = Http(server.server_address[1])
                # The existing packets reader initializes its synchronization lock.
                self.assertEqual(client.send('GET', '/packets')[0], 200)
                # SQLite readers may create WAL/SHM sidecars; compare logical rows
                # separately from non-database evidence bytes.
                def snapshot():
                    import sqlite3
                    from contextlib import closing
                    files = {p: digest for p, digest in tree_state(self.project).items()
                             if not p.endswith(('ledger.sqlite-shm', 'ledger.sqlite-wal'))}
                    rows = None
                    if self.ledger.exists():
                        with closing(sqlite3.connect(self.ledger)) as con:
                            rows = list(con.iterdump())
                    return files, rows
                before = snapshot()
                nav_urls = [u for _, u in layout.LINKS + layout.more_links()]
                registered = set(nav_urls[len(layout.LINKS + layout.MORE):])
                paths = dict.fromkeys(url.split('#')[0] for url in nav_urls)
                paths['/agency?agency=alpha-pd'] = None
                for path in paths:
                    with self.subTest(path=path, populated=populated):
                        status, _, html = client.send('GET', path)
                        self.assertEqual(status, 200)
                        parsed = Markup(html)
                        self.assertEqual(parsed.links[0], '#content')  # the skip link comes first
                        # Any page that renders the task shell (its style is on the page) gets the task-shell checks, so
                        # a redesign needs no TASK_SHELL edit; a listed page must keep the shell.
                        task = layout.TASK_STYLE in html
                        if path.startswith("/agency?") or path in TASK_SHELL:
                            self.assertTrue(task)  # a redesigned page never falls back to the old shell
                        if task:  # the task-shell pages (AGE-3184)
                            tabs = html.split('<nav aria-label="Sections" class="tabs">', 1)[1].split('</nav>', 1)[0]
                            primary, menu = tabs.split('<details class="more">')
                            self.assertEqual(Markup(primary).links, ["/", "/board", "/approve", "/findings"])
                            self.assertIn("Agencies</a>", primary)
                            self.assertIn("System</summary>", menu)
                            self.assertEqual(Markup(menu).links.count("/timeline"), 1)
                            self.assertCountEqual(Markup(tabs).links, nav_urls)
                        else:
                            self.assertEqual(parsed.links[1:1 + len(nav_urls)], nav_urls)
                        self.assertEqual(parsed.tags.count('main'), 1)
                        self.assertEqual(parsed.ids.count('content'), 1)
                        self.assertIn(layout.STYLE, html)
                        self.assertEqual(html.count('<p class="notice">' + layout.NOTICE + '</p>'), 1)
                        self.assertNotIn(BANNER, html)
                        active = {'/': '/', '/approve': '/approve', '/board': '/board', '/calendar': '/calendar',
                                  '/documents': '/documents', '/timeline': '/timeline', '/settings': '/settings', '/agency?agency=alpha-pd': '/board',
                                  '/automation': '/automation', '/ocr-review': '/ocr-review', '/findings/review': '/findings',
                                  '/packets': '/packets'}
                        current = active.get(path, path if path in registered else None)
                        self.assertEqual(parsed.current, [current] if current else [])
                        if path == '/':
                            self.assertTrue({'decide', 'more'} <= set(parsed.ids))
                        if path == '/calendar':
                            self.assertIn('/calendar.ics', parsed.links)
                self.assertEqual(snapshot(), before)
            finally:
                server.shutdown()
                thread.join(5)
                server.server_close()
