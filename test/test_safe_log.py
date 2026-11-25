"""The debug log ('-vv') never shows the password of the credentials.

Requests carry the credentials inside the URL ('https://user:pass@host/...'),
so every URL written to the log must go through ripio.safe_url. HTTP is
faked: none of these tests touch the network.
"""

import logging
from unittest import TestCase

import ripio


PASSWORD = 's3cr3t-t0k3n'


def credentials():
    # built on demand: a module-level instance breaks pytest plugins that
    # compare module values, since Credentials.__eq__ expects another one
    return ripio.Credentials('john:' + PASSWORD)


class FakeReply:
    status_code = 200
    headers = {}
    links = {}
    text = ''

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class SafeLog(TestCase):
    def fake_http(self, data):
        self.asked = []

        def http_get(url, *args, **kargs):
            self.asked.append(url)
            return FakeReply(data)

        real = ripio.http_get
        ripio.http_get = http_get
        self.addCleanup(setattr, ripio, 'http_get', real)

    def assert_safe(self, action):
        with self.assertLogs(level='DEBUG') as logs:
            logging.debug('-- start')
            action()

        # the credentials did travel in the requests: the log is what hides them
        self.assertTrue(any(PASSWORD in url for url in self.asked))
        self.assertTrue(any('john:****@' in line for line in logs.output))
        for line in logs.output:
            self.assertNotIn(PASSWORD, line)

    def test_github_listing(self):
        self.fake_http([])
        ws = ripio.GithubWorkspace('github:acme', credentials())
        self.assert_safe(lambda: list(ws.ls_repos()))

    def test_bitbucket_listing(self):
        self.fake_http(dict(values=[]))
        ws = ripio.BitbucketWorkspace('bitbucket:acme', credentials())
        self.assert_safe(lambda: list(ws.ls_repos()))

    def test_github_repository_data(self):
        self.fake_http(dict(name='widget', full_name='acme/widget', private=False, size=1))
        repo = ripio.GithubRepo('github:acme/widget', credentials())
        self.assert_safe(repo._load_full_data)

    def test_bitbucket_repository_data(self):
        self.fake_http(dict(slug='widget', full_name='acme/widget', is_private=False,
                            size=1000))
        repo = ripio.BitbucketRepo('bitbucket:acme/widget', credentials())
        self.assert_safe(repo._load_full_data)

    def test_github_attributes_file(self):
        self.fake_http({})
        repo = ripio.GithubRepo('github:acme/widget', credentials())
        self.assert_safe(repo.gitattributes)

    def test_github_last_commits(self):
        self.fake_http([])
        repo = ripio.GithubRepo('github:acme/widget', credentials())
        self.assert_safe(lambda: list(repo.last_commits()))


class SafeUrl(TestCase):
    def test_hides_the_password(self):
        url = 'https://john:{}@api.github.com/repos/acme/widget'.format(PASSWORD)
        self.assertEqual(ripio.safe_url(url), 'https://john:****@api.github.com/repos/acme/widget')

    def test_a_url_without_credentials_is_kept(self):
        url = 'https://api.github.com/repos/acme/widget'
        self.assertEqual(ripio.safe_url(url), url)

    def test_an_scp_like_url_is_kept(self):
        url = 'git@github.com:acme/widget.git'
        self.assertEqual(ripio.safe_url(url), url)
