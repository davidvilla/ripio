"""Unit tests for the order and limit of 'ripio ls'.

None of them touch the network: HTTP is faked with paged listings, and every
request is recorded so a test can assert what was asked of each site and how
many pages it took.
"""

import io
import argparse
from contextlib import redirect_stdout
from datetime import datetime
from urllib.parse import urlparse, parse_qsl
from unittest import TestCase

import ripio
from ripio import cli


def github_repo(name, created):
    return dict(name=name, full_name='acme/' + name, size=10, private=False,
                created_at=created)


def bitbucket_repo(name, created):
    return dict(slug=name, full_name='acme/' + name, size=10000, is_private=True,
                created_on=created)


class FakeReply:
    def __init__(self, data, next_link=None):
        self.status_code = 200
        self.headers = {}
        self._data = data
        self.links = {'next': {'url': next_link}} if next_link else {}

    def json(self):
        return self._data


class FakeSite(TestCase):
    "a TestCase whose http_get serves a listing in pages, recording the asked URLs"

    def fake_site(self, reply):
        self.asked = []

        def http_get(url, *args, **kargs):
            self.asked.append(url)
            return reply(url, len(self.asked))

        real = ripio.http_get
        ripio.http_get = http_get
        self.addCleanup(setattr, ripio, 'http_get', real)

    def query(self, n=-1):
        return dict(parse_qsl(urlparse(self.asked[n]).query))


class GithubListing(FakeSite):
    PAGES = [
        [github_repo('widget', '2026-11-20T10:00:00Z'),
         github_repo('gadget', '2026-10-01T10:00:00Z')],
        [github_repo('gizmo', '2025-01-01T10:00:00Z')],
    ]

    def setUp(self):
        def reply(url, count):
            if '/orgs/' in url and 'page' not in url and count == 1:
                return FakeReply([])  # the organization check in __init__

            page = int(dict(parse_qsl(urlparse(url).query)).get('page', 1))
            next_link = ripio.with_query(url, page='2') if page == 1 else None
            return FakeReply(self.PAGES[page - 1], next_link)

        self.fake_site(reply)
        self.sut = ripio.GithubWorkspace('github:acme', None)

    def test_the_site_order_by_default(self):
        list(self.sut.ls_repos())

        self.assertNotIn('sort', self.query())
        self.assertNotIn('per_page', self.query())

    def test_by_date_asks_for_the_newest_first(self):
        list(self.sut.ls_repos(by_date=True))

        self.assertEqual(self.query(1)['sort'], 'created')
        self.assertEqual(self.query(1)['direction'], 'desc')

    def test_the_creation_date_is_read(self):
        widget = next(self.sut.ls_repos())

        expected = ripio.parse_date('2026-11-20T10:00:00Z')
        self.assertEqual(widget.created, expected)
        self.assertIsInstance(widget.created, datetime)

    def test_a_limit_sizes_the_pages(self):
        list(self.sut.ls_repos(limit=2))
        self.assertEqual(self.query(1)['per_page'], '2')

    def test_a_big_limit_asks_the_biggest_page(self):
        list(self.sut.ls_repos(limit=500))
        self.assertEqual(self.query(1)['per_page'], '100')

    def test_all_pages_are_followed(self):
        names = [r.slug for r in self.sut.ls_repos()]
        self.assertEqual(names, ['widget', 'gadget', 'gizmo'])

    def test_a_user_keeps_its_own_query(self):
        url = ripio.GithubWorkspace.OWNER_URL + '?type=owner'
        url = ripio.with_query(url, sort='created', direction='desc')

        query = dict(parse_qsl(urlparse(url).query))
        self.assertEqual(query, dict(type='owner', sort='created', direction='desc'))


class BitbucketListing(FakeSite):
    def setUp(self):
        def reply(url, count):
            values = [bitbucket_repo('widget', '2026-11-20T10:00:00.123456+00:00')]
            return FakeReply(dict(values=values))

        self.fake_site(reply)
        self.sut = ripio.BitbucketWorkspace('bitbucket:acme', None)

    def test_by_name_by_default(self):
        list(self.sut.ls_repos())

        self.assertEqual(self.query()['sort'], 'slug')
        self.assertNotIn('pagelen', self.query())

    def test_by_date_asks_for_the_newest_first(self):
        list(self.sut.ls_repos(by_date=True))
        self.assertEqual(self.query()['sort'], '-created_on')

    def test_a_limit_sizes_the_pages(self):
        list(self.sut.ls_repos(limit=5))
        self.assertEqual(self.query()['pagelen'], '5')

    def test_the_creation_date_is_read(self):
        widget = next(self.sut.ls_repos())

        expected = ripio.parse_date('2026-11-20T10:00:00.123456+00:00')
        self.assertEqual(widget.created, expected)


class FakeRepo:
    "the little a repository listing shows of a repo"

    def __init__(self, full_name, created):
        self.full_name = full_name
        self.access = 'public'
        self.size = 1
        self.created = created


class Command(TestCase):
    "'ripio ls -t -n N'"

    def ls(self, repos, by_date=False, limit=None):
        test = self
        test.pulled = 0
        test.ls_args = None

        class FakeWorkspace:
            def __init__(self, *args, **kargs):
                pass

            def ls_repos(self, **kargs):
                test.ls_args = kargs
                for repo in repos:
                    test.pulled += 1
                    yield repo

        real = ripio.GithubWorkspace
        ripio.GithubWorkspace = FakeWorkspace
        self.addCleanup(setattr, ripio, 'GithubWorkspace', real)

        class FakeConfig:
            owner = 'github:acme'
            credentials = {}
            lfs = False

        FakeConfig.by_date = by_date
        FakeConfig.limit = limit

        out = io.StringIO()
        with redirect_stdout(out):
            cli.cmd_ls_repos(FakeConfig())

        return out.getvalue()

    def repos(self):
        return [FakeRepo('acme/widget', datetime(2026, 11, 20, 10)),
                FakeRepo('acme/gadget', datetime(2026, 10, 1, 10)),
                FakeRepo('acme/gizmo', datetime(2025, 1, 1, 10))]

    def test_no_date_without_the_option(self):
        out = self.ls(self.repos())

        self.assertNotIn('2026-', out)
        self.assertEqual(self.ls_args, dict(by_date=False, limit=None))

    def test_by_date_shows_the_creation_date(self):
        out = self.ls(self.repos(), by_date=True)

        widget = [l for l in out.splitlines() if 'acme/widget' in l][0]
        self.assertIn('2026-11-20', widget)
        self.assertEqual(self.ls_args['by_date'], True)

    def test_a_limit_lists_only_the_first(self):
        out = self.ls(self.repos(), limit=2)

        self.assertIn('acme/widget', out)
        self.assertIn('acme/gadget', out)
        self.assertNotIn('acme/gizmo', out)
        self.assertEqual(self.ls_args['limit'], 2)

    def test_a_limit_stops_pulling_the_listing(self):
        # pulling the next repository may cost a request for the next page
        self.ls(self.repos(), limit=1)
        self.assertEqual(self.pulled, 1)


class LimitArgument(TestCase):
    def test_a_positive_number(self):
        self.assertEqual(cli.positive_int('3'), 3)

    def test_zero_is_refused(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            cli.positive_int('0')

    def test_a_negative_number_is_refused(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            cli.positive_int('-2')
