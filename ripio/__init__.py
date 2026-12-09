#!/usr/bin/python3

import sys
import json
import time
import difflib
from datetime import datetime
from pathlib import Path
from functools import lru_cache
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode
import re
import logging
import socket
from concurrent.futures import ThreadPoolExecutor

import requests
import requests.utils
import git
import toml

from . import utils

logging.getLogger().setLevel(logging.DEBUG)
logging.getLogger('git').setLevel(logging.WARN)
logging.getLogger("urllib3").setLevel(logging.WARN)

PROGNAME = 'ripio'
BITBUCKET = 'bitbucket.org'
GITHUB = 'github.com'

sites = {
    BITBUCKET: 'bitbucket',
    # host of the SSH clone links Bitbucket gives
    'ssh.' + BITBUCKET: 'bitbucket',
    GITHUB: 'github',
}

SITE_ABBREVS = {
    'bitbucket': 'bitbucket',
    'bb':        'bitbucket',
    'github':    'github',
    'gh':        'github'}

CONFIG_USAGE = '''\
Provide a config file with --config argument or its default location: '~/.config/ripio'.

    [clone]
    destdir = "~/repos"

    [bitbucket]
    credentials = "JohnDoe:secret"
    workspaces = ["team1", "team2"]

    [github]
    credentials = "JohnDoe:secret"
    workspaces = ["org1", "org2"]

Use these features to create "safe" credentials:
- https://bitbucket.org/account/settings/app-passwords/
- https://github.com/settings/tokens
'''


class error(Exception):
    def __init__(self, *args):
        self.value = None

    def __str__(self):
        msg = "- " + getattr(self, 'reason', self.__class__.__name__)
        msg += ": {}".format(self.get_value())

        return msg

    def get_value(self):
        if self.value:
            return self.value
        if len(self.args):
            return self.args[0]

        return ''

    def detail(self, msg):
        return "\n- " + msg


class RepositoryNotFound(error):
    def __init__(self, repo_ref):
        assert isinstance(repo_ref, RepoRef)
        self.value = str(repo_ref)


class RemoteError(error): pass

class ConfigError(error): pass

class MissingConfig(error):
    def __str__(self):
        return "ERROR: No config file available.\n\n" + CONFIG_USAGE

class BadRepositoryName(error): pass

class BadWorkspaceName(error):
    def __str__(self):
        return super().__str__() + \
            self.detail("See '{} ls -h' for help".format(PROGNAME))

class UnsupportedSite(error): pass

class DirectoryAlreadyExists(error):
    reason = 'destination directory already EXISTS'

class DirectoryIsNotRepository(error):
    reason = 'destination directory exists but is NOT a git repository'

class DirectoryNotFound(error):
    reason = 'directory NOT found'

class WrongCompletion(error):
    def __init__(self, name, suggestions=None):
        self.value = name
        self.suggestions = suggestions or []

    def __str__(self):
        msg = "No exact match found. Looking for approximate matches:"
        for s in self.suggestions:
            msg += self.detail(s)

        return msg

class AccessDenied(error):
    def __init__(self, arg):
        self.value = str(arg)

class AlreadyExists(error): pass

class MissingRemoteOrigin(error):
    reason = "missing remote 'origin' for repository"

class RepositoryAlreadyCloned(error):
    reason = "repository already cloned"

class UnrelatedRepository(error):
    reason = "unrelated destination directory"

    def __init__(self, destdir, repo_ref):
        assert isinstance(repo_ref, RepoRef)
        self.value = str(destdir), str(repo_ref)

class RateLimitExceeded(error):
    reason = "Site rate limit exceeded. Too many requests!"

    def __init__(self, site, wait=None):
        self.value = site
        self.wait = wait

    def __str__(self):
        msg = super().__str__()
        if self.wait is not None:
            msg += self.detail("available again in {}".format(format_duration(self.wait)))

        return msg

class NetworkError(error):
    pass

class GitRemoteMissing(error):
    "the server says the repo is not there (or is not readable by us)"

class NoGitTransport(error):
    "we could not ask the git protocol at all: no key, no network, timeout..."


def format_duration(seconds):
    "Its two most significant units, like '1h 23m'"
    seconds = max(0, int(seconds))
    years, seconds = divmod(seconds, 365 * 24 * 3600)
    days, seconds = divmod(seconds, 24 * 3600)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)

    if years:
        return "{}y {}d".format(years, days)
    if days:
        return "{}d {}h".format(days, hours)
    if hours:
        return "{}h {}m".format(hours, minutes)
    if minutes:
        return "{}m {}s".format(minutes, seconds)

    return "{}s".format(seconds)


def parse_date(iso_date):
    "Local naive datetime from an ISO 8601 date with timezone, as sites report them"
    date = datetime.fromisoformat(iso_date.replace('Z', '+00:00'))
    return date.astimezone().replace(tzinfo=None)


def with_query(url, **params):
    "url with params added to its query, replacing those of the same name"
    parts = urlparse(url)
    query = dict(parse_qsl(parts.query))
    query.update(params)
    return urlunparse(parts._replace(query=urlencode(query)))


# the most items per page both sites allow in a listing
MAX_PAGE_SIZE = 100


def page_size(limit):
    "items per page to fetch 'limit' items in as few requests as possible"
    return None if limit is None else min(limit, MAX_PAGE_SIZE)


# warn once the remaining API quota falls below this share of the whole
QUOTA_WARNING_LEVEL = 0.2

API_HOSTS = {
    'api.github.com': GITHUB,
    'api.bitbucket.org': BITBUCKET,
}


class Quota:
    """What is left of each site's API request quota, as its replies tell it.

    Only Github tells: it sends 'X-RateLimit-*' on every reply. Bitbucket says
    nothing while the quota lasts and reveals a limit only by refusing a
    request, so there is nothing to report about it in advance.
    """

    def __init__(self):
        self.sites = {}

    def update(self, reply):
        "Take note of the quota a reply reports, if it reports any"
        headers = getattr(reply, 'headers', None) or {}
        remaining = headers.get('X-RateLimit-Remaining')
        limit = headers.get('X-RateLimit-Limit')
        site = API_HOSTS.get(urlparse(getattr(reply, 'url', '')).hostname)

        if site is None or remaining is None or limit is None:
            return

        try:
            self.sites[site] = (int(remaining), int(limit),
                                headers.get('X-RateLimit-Reset'))
        except ValueError:
            logging.debug("unreadable quota headers from '%s'", site)

    def warnings(self):
        "A line per site whose remaining quota is below the warning level"
        for site, (remaining, limit, reset) in sorted(self.sites.items()):
            if not limit or remaining / limit >= QUOTA_WARNING_LEVEL:
                continue

            msg = "- {} quota is low: {:,} of {:,} requests left ({:.0%})".format(
                site, remaining, limit, remaining / limit)

            if reset is not None:
                msg += ', renewed in ' + format_duration(float(reset) - time.time())

            yield msg


quota = Quota()


def http_get(*args, **kargs):
    try:
        reply = requests.get(*args, **kargs)
    except requests.exceptions.ConnectionError as e:
        raise NetworkError(e)

    quota.update(reply)
    return reply


GIT_TRANSPORT_TIMEOUT = 20

# The sites throttle ssh connections, and a throttled check degrades to the API
# (see git_ls_remote), so asking many repos at once trades the quota we meant to
# save for latency. Keep it low: this bounds *concurrent* git transport, not the
# amount of work.
GIT_TRANSPORT_CONCURRENCY = 8

# BatchMode makes ssh fail instead of asking for a password or for confirmation
# of an unknown host key, so a half-configured ssh can never block ripio.
GIT_TRANSPORT_ENV = dict(
    GIT_TERMINAL_PROMPT='0',
    GIT_SSH_COMMAND='ssh -oBatchMode=yes')

# an attribute rule enabling git-lfs, ignoring commented out lines
LFS_ATTRIBUTE = re.compile(r'^[^#\n]*\bfilter=lfs\b', re.MULTILINE)

# what the sites answer when the repo is missing *or* unreadable for us: both
# Bitbucket and Github refuse to tell those two apart over the git protocol
MISSING_REMOTE = re.compile(
    r'repository not found|repository does not exist|access denied',
    re.IGNORECASE)


def git_ls_remote(url):
    """Refs advertised by the server, as a {refname: sha} dict.

    This speaks the git protocol instead of the HTTP API: it is the first phase
    of a clone, cut before a single object is downloaded, so it does NOT
    consume API quota. An empty dict is a reachable repository with no refs,
    that is, an empty one.

    Free of API quota is not free of limits: the sites throttle ssh connections
    too, and Github then resets the connection during key exchange. That raises
    NoGitTransport, never GitRemoteMissing, so a throttled check degrades to
    the API instead of lying. Do not run this concurrently over many repos.
    """
    logging.debug("ls-remote '%s'", safe_url(url))

    try:
        out = git.cmd.Git().ls_remote(
            url, env=GIT_TRANSPORT_ENV,
            kill_after_timeout=GIT_TRANSPORT_TIMEOUT)
    except git.exc.CommandError as e:   # also when git itself is missing
        stderr = e.stderr or ''
        if MISSING_REMOTE.search(stderr):
            raise GitRemoteMissing(url)

        raise NoGitTransport(stderr.strip() or str(e))

    retval = {}
    for line in out.splitlines():
        sha, _, name = line.partition('\t')
        if name:
            retval[name] = sha

    return retval


class WorkspaceName:
    def __init__(self, full_workspace, site=None):
        if full_workspace.count(':') > 1 or '/' in full_workspace:
            raise BadWorkspaceName(full_workspace)

        try:
            self.site, self.workspace = full_workspace.split(':')
        except ValueError:
            if site is None:
                raise BadWorkspaceName(full_workspace)

            self.site = site
            self.workspace = full_workspace

        try:
            self.site = SITE_ABBREVS[self.site]
        except KeyError:
            raise UnsupportedSite(self.site)

    def __repr__(self):
        return "<WorkspaceName '{}:{}'>".format(self.site, self.workspace)

    def __str__(self):
        return "{}:{}".format(self.site, self.workspace)


class RepoRef:
    def __init__(self, site_full_name, site=None):
        if site_full_name.startswith(('https://', 'git@', 'ssh://')) or \
                site_full_name.split(':')[0] in sites:
            site_full_name = RepoRef.parse_origin(site_full_name)

        if ':' not in site_full_name and site_full_name.count('/') == 2:
            site_full_name = site_full_name.replace('/', ':', 1)

        if site_full_name.count('/') != 1:
            raise BadRepositoryName(site_full_name)

        try:
            self.owner, self.slug = site_full_name.split('/')
        except ValueError:
            raise BadRepositoryName(site_full_name)

        self.owner = WorkspaceName(self.owner, site=site)
        self.site = self.owner.site
        self.full_name = '{}/{}'.format(self.owner.workspace, self.slug)
        self.global_name = '{}:{}'.format(self.site, self.full_name)

    @classmethod
    def parse_origin(cls, url):
        if url.startswith('ssh://'):
            pattern = r'\Assh://git@([^/]+)/(.+?)(?:\.git)?/?\Z'

        elif url.startswith('git@') or url.split(':')[0] in sites:
            # scp-like, the user may be omitted: 'bitbucket.org:owner/name.git'
            pattern = r'\A(?:git@)?([^:]+):(.+?)(?:\.git)?/?\Z'

        elif url.startswith('https://'):
            # may include credentials, as 'ripio clone --http' does, or be any page of
            # the repository at its site, like 'https://bitbucket.org/owner/name/src/master/'
            pattern = r'\Ahttps?://(?:[^@/]+@)?([^/]+)/([^/?#]+/[^/?#]+?)(?:\.git)?(?:[/?#].*)?\Z'

        else:
            raise BadRepositoryName(url)

        match = re.match(pattern, url)
        if match is None:
            raise BadRepositoryName(url)

        return '{}:{}'.format(sites[match.group(1)], match.group(2))

    @classmethod
    def from_origin(cls, url):
        return RepoRef(cls.parse_origin(url))

    @classmethod
    def from_parts(cls, workspace, name, site=None):
        return RepoRef(workspace + '/' + name, site=site)

    def __eq__(self, other):
        assert isinstance(other, RepoRef)
        return self.global_name == other.global_name

    @classmethod
    def cast(cls, name, site):
        if isinstance(name, RepoRef):
            return name

        return RepoRef(name, site)

    def __repr__(self):
        return "<RepoRef '{}'>".format(self)

    def __str__(self):
        return self.global_name


class Completion:
    def __init__(self, name, config):
        self.found = []
        self.denied = []
        self.names_cache = {}
        self.workspaces = self.list_workspaces(config)

        if not self.workspaces:
            raise ConfigError("Requires keys '*.workspaces' to guess repo urls")

        self.complete(name, config)

        if not self.found and not self.denied:
            raise WrongCompletion(name, self.suggest(name))

    def complete(self, name, config):
        try:
            RepoRef(name)
            return [name]
        except BadRepositoryName:
            pass

        workspaces = self.workspaces[:]

        # for site:name names
        if name.count(':') == 1:
            site, name = name.split(':')
            workspaces = [ws for ws in workspaces if ws.site == SITE_ABBREVS[site]]

        found = {}
        for ws in workspaces:
            logging.info("- trying workspace '{}'".format(ws))
            try:
                repo = ws.make_repo(name)
                if repo.checked_exists():
                    found[(repo.ref.site, repo.uid)] = repo.canonical_name
            except AccessDenied:
                self.denied.append(repo.ref.global_name)

        self.found = list(found.values())

    def list_names(self, ws):
        "List repo names of a workspace, caching the result for reuse"
        if ws not in self.names_cache:
            try:
                self.names_cache[ws] = [repo.ref.global_name for repo in ws.ls_repos()]
            except error:
                self.names_cache[ws] = []

        return self.names_cache[ws]

    def suggest(self, name, n=3, cutoff=0.6):
        "Suggest repo names similar to 'name' among all known workspaces"
        search = name.split(':')[-1] if name.count(':') == 1 else name

        slug_names = {}
        for ws in self.workspaces:
            for global_name in self.list_names(ws):
                slug = global_name.rsplit('/', 1)[-1]
                slug_names.setdefault(slug, []).append(global_name)

        matches = difflib.get_close_matches(search, slug_names.keys(), n=n, cutoff=cutoff)
        return [global_name for slug in matches for global_name in slug_names[slug]]

    @classmethod
    def list_workspaces(cls, config):
        retval = []
        ws_class = {'bitbucket': BitbucketWorkspace,
                    'github':    GithubWorkspace}
        sites = ws_class.keys()

        for site in sites:
            credentials = config.get_credentials(site)
            try:
                name = credentials.username
                retval.append(ws_class[site](name, credentials))
            except AttributeError:
                logging.debug("No credentials found for '{}'".format(site))

            try:
                for name in config.get_workspaces(site):
                    retval.append(ws_class[site](name, credentials))
            except AttributeError as e:
                logging.debug(e)

        return retval


class ConfigFile:
    def __init__(self, fname=None):
        if not fname:
            self.data = utils.dictToObject({})
            return

        try:
            self.fname = fname
            self.toml = toml.load(fname)
            self.data = utils.dictToObject(self.toml)
        except toml.decoder.TomlDecodeError as e:
            logging.error("Wrong config file:\n  {}\n".format(e))
            print(CONFIG_USAGE)
            sys.exit(1)

    def __getattr__(self, key):
        return getattr(self.data, key)

    def get_credentials(self, site):
        try:
            site = getattr(self, site)
            return Credentials(site.credentials)
        except AttributeError:
            return None

    def get_workspaces(self, site):
        try:
            return getattr(self.data, site).workspaces
        except AttributeError:
            return []

    @property
    def destdir(self):
        try:
            return Path(self.data.clone.destdir).expanduser()
        except AttributeError:
            return Path.cwd()

    # def is_valid(self):
    #     if not set(self.toml.keys()).issubset(set('bitbucket')):
    #         return False

    #     return True

    def __repr__(self):
        return "<Config '{}'>".format(self.fname)

    def __str__(self):
        retval = "- credentials\n"
        for site in ['bitbucket', 'github']:
            retval += "  - {:10} {}\n".format(site+':', self.get_credentials(site))

        retval += "- workspaces\n"
        for site in ['bitbucket', 'github']:
            retval += "  - {:10} {}\n".format(site+':', self.get_workspaces(site))

        return retval


class Credentials:
    def __init__(self, credentials):
        self.username, self.password = credentials.split(':')

    @classmethod
    def make(cls, credentials):
        if credentials is None:
            return None

        return Credentials(credentials)

    def __eq__(self, other):
        return (self.username, self.password) == (other.username, other.password)

    def __repr__(self):
        return "<Credentials {}>".format(self)

    def __str__(self):
        return "'{}:{}'".format(self.username, '*' * len(self.password))


class Auth:
    def __init__(self, credentials):
        self.credentials = credentials

    def auth(self, url):
        assert url.startswith('https')

        if self.credentials is None:
            return url

        parts = urlparse(url)
        user_pass = '{}:{}@'.format(self.credentials.username, self.credentials.password)
        netloc = parts.netloc
        # the last '@' ends the credentials: a username may be an email
        netloc = netloc.rpartition('@')[2]

        return urlunparse(parts._replace(netloc=user_pass + netloc))


def safe_url(url):
    parts = urlparse(url)
    # scp-like urls ('git@host:path') have no netloc, and no password either
    if '@' not in parts.netloc:
        return url

    # the last '@' ends the credentials: a username may be an email
    user_pass, _, plain_netloc = parts.netloc.rpartition('@')
    username = user_pass.split(':')[0]
    safe_netloc = '{}:{}@{}'.format(username, '****', plain_netloc)
    return urlunparse(parts._replace(netloc=safe_netloc))


class Repo(Auth):
    UID_FIELD = None
    SSH_HOST = None

    @property
    def uid(self):
        "Site-given unique id of the underlying repository, stable across renames/transfers"
        return getattr(self, self.UID_FIELD)

    @property
    def canonical_name(self):
        full_name = self._data.get('full_name', self.ref.full_name)
        return '{}:{}'.format(self.ref.site, full_name)

    def check(self):
        "check access to server"
        self.webpage
        return True

    @property
    def ssh_origin(self):
        """The ssh origin url, built without asking the site.

        It is a plain function of owner and slug, so it is free, but unlike the
        url the API reports it is not rename-aware: for a renamed repository it
        holds the stale name, which both sites still serve.
        """
        assert self.SSH_HOST is not None
        return 'git@{}:{}.git'.format(self.SSH_HOST, self.ref.full_name)

    def remote_refs(self):
        "{refname: sha} as the site advertises them, free of API quota"
        try:
            return git_ls_remote(self.ssh_origin)
        except GitRemoteMissing:
            raise RepositoryNotFound(self.ref)

    def is_empty(self):
        """Without commits, like a repository just created or emptied.

        Asked through the git protocol, which is free of API quota and also
        the only trustworthy source: the 'size' field of both APIs is
        recomputed asynchronously and reads 0 for a repository pushed moments
        ago.

        Falls back to the API commit list whenever the git protocol does not
        answer, including when it reports the repo as missing: that is also the
        answer for a repository our ssh key may not read, while our API
        credentials may well reach it (same reasoning as exists()). So the API
        always has the last word, and a genuinely missing repository raises
        RepositoryNotFound from there instead of here.

        Like exists(), the fast path is reserved for the credentialed case: our
        key alone may reach a private repository the configured credentials can
        not, and an unconfigured ripio must not answer for it.
        """
        if self.credentials is not None:
            try:
                return not self.remote_refs()
            except (NoGitTransport, RepositoryNotFound):
                pass

        return next(iter(self.last_commits(1)), None) is None

    def exists(self):
        """True when the repository answers.

        Asks the git protocol first, which costs no API quota, and falls back
        to the API when that answer is not conclusive. A server reporting the
        repo as missing is NOT conclusive: that is also what both sites answer
        for a repository we may not read, and our ssh key may well have less
        access than our API credentials. So only a successful answer short-cuts
        the API, and the fast path can never turn an existing repo into a
        false negative.

        The fast path is reserved for the credentialed case, because ssh access
        is usually *wider*: our key alone may well reach a private repository
        that the configured credentials can not, and answering 'yes' then would
        let an unconfigured ripio work on repos it must report as unreachable.

        Beware: a renamed repository keeps answering under its old name, both
        here and in the API. checked_exists() is the one that validates names.
        """
        if self.credentials is not None:
            try:
                self.remote_refs()
                return True
            except (RepositoryNotFound, NoGitTransport):
                pass

        try:
            self.check()
            return True
        except RepositoryNotFound:
            return False

    def checked_exists(self):
        "Renamed repos keep old URLs, so must verify same slug"
        try:
            if not self.exists():
                return False

            self._load_full_data()
            return self.slug == self.name
        except RepositoryNotFound:
            pass

        return False

    def _load_full_data(self):
        logging.debug(safe_url(self.url))

        # FIXME: catch connection exceptions
        result = http_get(self.url)
        self.reply_check(result)
        retval = result.json()
        retval['access'] = self._get_access(retval)
        retval['size'] = self._get_size(retval)
        return retval

    @lru_cache()
    def __getattr__(self, attr):
        try:
            return self._data[attr]
        except KeyError:
            self._data.update(self._load_full_data())
            try:
                return self._data[attr]
            except KeyError:
                raise AttributeError(attr)

    @classmethod
    def from_dir(cls, dirname, credentials=None):
        try:
            origin = git.Repo(dirname).remote().url
        except git.exc.InvalidGitRepositoryError:
            raise DirectoryIsNotRepository(dirname)
        except ValueError:
            raise MissingRemoteOrigin(dirname)

        logging.debug(safe_url(origin))
        repo_ref = RepoRef.from_origin(origin)
        return cls.make(repo_ref, credentials)

    @classmethod
    def find_local_clones(cls, root_dir, slug, credentials=None):
        "Search root_dir's direct subdirectories for git repos matching slug"
        root_dir = Path(root_dir)
        if not root_dir.is_dir():
            return

        for entry in root_dir.iterdir():
            if not entry.is_dir():
                continue

            try:
                local_repo = cls.from_dir(entry, credentials)
            except Exception as e:
                logging.debug("- skipping '{}': {}".format(entry, e))
                continue

            if local_repo.ref.slug == slug:
                yield entry, local_repo.ref

    @classmethod
    def make(cls, repo_ref, credentials):
        repo_classes = {
            'github': GithubRepo,
            'bitbucket': BitbucketRepo,
        }

        try:
            repo_class = repo_classes[repo_ref.site]
        except KeyError:
            raise UnsupportedSite(repo_ref.site)

        return repo_class(repo_ref, credentials.get(repo_ref.site))

    def __repr__(self):
        return "<{} '{}'>".format(self.__class__.__name__, self.ref.global_name)

    def __str__(self):
        return str(self.ref)

    def info(self):
        # loads the full data, so name is the current one, after renames/transfers
        self.check()
        data = dict(
            name=self.canonical_name,
            webpage=self.webpage,
            origin_https=self.clone_links['https'],
            origin_ssh=self.clone_links['ssh'],
            access=self.access,
            size='{:,} KB'.format(self.size)
        )

        # 'size' lies for a just-pushed repo, so state emptiness apart
        try:
            data['empty'] = 'yes' if self.is_empty() else 'no'
        except error:
            pass

        retval = ""
        for key, val in data.items():
            retval += f"- {key.replace('_', ' ')+':':14} {val}\n"

        return retval

    def clone(self, destdir, proto='ssh'):
        def dash(*data):
            print('-', end='', flush=True)

        if proto == 'ssh':
            # free: the ssh origin is deterministic, no need to ask the API
            url = self.ssh_origin
        else:
            url = self.auth(self.clone_links[proto])

        logging.debug(safe_url(url))

        try:
            git.Repo.clone_from(url, destdir, progress=dash)
        except git.exc.GitCommandError as e:
            logging.error("cloning failed.")
            if proto == 'https':
                raise e

            print("- retrying with 'https'...")
            self.clone(destdir, proto='https')

    def uses_lfs(self):
        """Whether the repository tracks files with git-lfs.

        Neither site reports LFS usage through its API, and the git protocol
        does not advertise it either, so '.gitattributes' is the only free
        signal: a repository tracks LFS when some rule of it sets
        'filter=lfs'. This says nothing about how much LFS storage is
        consumed, which both sites report only on their web interface.

        It costs one request per repository.
        """
        attributes = self.gitattributes()
        if attributes is None:
            return False

        return bool(LFS_ATTRIBUTE.search(attributes))

    def gitattributes(self):
        "Contents of '.gitattributes' at the default branch, None when absent"
        raise NotImplementedError

    def _get_text_file(self, url, **kargs):
        "The file as text, or None when the site says there is no such file"
        logging.debug(safe_url(url))
        result = http_get(url, **kargs)
        if result.status_code == 404:
            return None

        self.reply_check(result)
        return result.text

    def list_collaborators(self):
        raise NotImplementedError

    def last_ci_run(self):
        raise NotImplementedError


class LocalRepo:
    "State of a local working copy, as known since its last fetch (no network access but check_origin)"

    def __init__(self, path):
        self.path = Path(path)
        try:
            repo = git.Repo(self.path)
        except (git.exc.InvalidGitRepositoryError, git.exc.NoSuchPathError):
            raise DirectoryIsNotRepository(self.path)

        if repo.bare:
            raise DirectoryIsNotRepository(self.path)

        with repo:
            self._load(repo)

    def _load(self, repo):
        # known only after check_origin()
        self.access = None
        self.moved_to = None
        self.empty = None

        try:
            self.origin = repo.remote().url
        except ValueError:
            self.origin = None

        # origins at other sites (or local paths) are listed, but have no ref
        self.ref = None
        if self.origin is not None:
            try:
                self.ref = RepoRef.from_origin(self.origin)
            except (error, LookupError):
                logging.debug("- unsupported origin '{}'".format(safe_url(self.origin)))

        status = self._status(repo)
        self.modified = any(xy != '??' for xy, path in status)
        self.untracked = any(xy == '??' for xy, path in status)

        # commits in local branches or a detached HEAD, missing in every remote branch
        revs = ['--branches']
        if repo.head.is_valid():
            revs.append('HEAD')

        self.unpushed = int(repo.git.rev_list('--count', *revs, '--not', '--remotes'))

        # commits in the upstreams of local branches, missing in them
        tracks = repo.git.for_each_ref('--format=%(upstream:track,nobracket)', 'refs/heads')
        self.unpulled = sum(int(n) for n in re.findall(r'behind (\d+)', tracks))

        fetch_head = Path(repo.git_dir) / 'FETCH_HEAD'
        self.last_fetch = None
        if fetch_head.exists():
            self.last_fetch = datetime.fromtimestamp(fetch_head.stat().st_mtime)

        # newest of the last local commit and the files with local changes
        timestamps = [int(t) for t in repo.git.log('-1', '--format=%ct', *revs).split()]
        for xy, path in status:
            try:
                timestamps.append((self.path / path).lstat().st_mtime)
            except OSError:  # deleted
                pass

        self.last_modified = None
        if timestamps:
            self.last_modified = datetime.fromtimestamp(max(timestamps))

    @staticmethod
    def _status(repo):
        "(XY, path) entries of 'git status --porcelain'"
        retval = []
        fields = iter(repo.git.status('--porcelain', '-z').split('\0'))
        for entry in fields:
            if not entry:
                continue

            xy, path = entry[:2], entry[3:]
            if 'R' in xy or 'C' in xy:
                next(fields)  # source path of the rename/copy

            retval.append((xy, path))

        return retval

    @classmethod
    def find(cls, root_dir):
        "Working copies at root_dir's direct subdirectories, sorted by name"
        root_dir = Path(root_dir)
        if not root_dir.is_dir():
            raise DirectoryNotFound(root_dir)

        def load(path):
            try:
                return cls(path)
            except DirectoryIsNotRepository:
                return None
            except git.exc.GitCommandError as e:
                logging.error("- skipping '{}': {}".format(path, e))
                return None

        dirs = sorted(entry for entry in root_dir.iterdir() if entry.is_dir())
        with ThreadPoolExecutor() as pool:
            return [repo for repo in pool.map(load, dirs) if repo is not None]

    @classmethod
    def find_clones(cls, root_dir, refs, credentials=None):
        """Working copies at root_dir's direct subdirectories whose origin is any of refs.
        With credentials, origins with the same slug at other owners are looked up
        at their sites too, to find clones of transferred repositories."""
        root_dir = Path(root_dir)
        if not root_dir.is_dir():
            return []

        # sites ignore case in owner and repository names
        names = {ref.global_name.lower() for ref in refs}
        site_slugs = {(ref.site, ref.slug.lower()) for ref in refs}
        retval = []
        for entry in sorted(root_dir.iterdir()):
            # reading origin is cheap, the full state is loaded only for matches
            try:
                with git.Repo(entry) as repo:
                    origin = repo.remote().url
                ref = RepoRef.from_origin(origin)
            except (git.exc.InvalidGitRepositoryError, git.exc.NoSuchPathError,
                    ValueError, error, LookupError):
                continue

            if ref.global_name.lower() in names:
                pass
            elif credentials is not None and (ref.site, ref.slug.lower()) in site_slugs:
                logging.info("- looking up '{}' origin '{}'".format(entry.name, ref))
            else:
                continue

            try:
                local_repo = cls(entry)
            except DirectoryIsNotRepository:
                continue

            if ref.global_name.lower() not in names:
                try:
                    local_repo.check_origin(credentials)
                except error as e:
                    logging.info("- {}".format(e))
                    continue

                moved_to = local_repo.moved_to
                if moved_to is None or moved_to.global_name.lower() not in names:
                    continue

            retval.append(local_repo)

        return retval

    def check_origin(self, credentials):
        """Look up origin at its site (requires a supported origin, i.e. 'ref'),
        setting 'access', 'empty' (without commits) and 'moved_to': its current
        ref when it was renamed or transferred"""
        repo = Repo.make(self.ref, credentials)
        repo.check()
        self.access = repo.access
        self.empty = repo.is_empty()

        # sites ignore case in owner and repository names
        current = RepoRef(repo.canonical_name)
        if current.global_name.lower() != self.ref.global_name.lower():
            self.moved_to = current

    def __repr__(self):
        return "<LocalRepo '{}'>".format(self.path)


def api_check(reply, expected, raises):
    expected = expected or [200]
    raises = raises or {}
    code = reply.status_code
    logging.debug(reply)
    quota.update(reply)

    if code in expected:
        return

    if code in raises:
        raise raises[code]

    msg = "ERROR {}: {}".format(reply.status_code, reply.reason)
    if not reply.content:
        raise RemoteError(msg)

    return msg


class Bitbucket:
    @classmethod
    def api_check(cls, reply, expected=None, raises=None):
        raises = raises or {}
        raises[429] = RateLimitExceeded(BITBUCKET, cls._wait(reply))

        msg = api_check(reply, expected, raises)
        if msg is None:
            return

        content_type = reply.headers.get('Content-Type')
        logging.debug("Reply Content-Type: '{}'".format(content_type))

        if 'application/json' not in content_type:
            if 'text/html' not in content_type:
                msg += '\n' + reply.text
            raise RemoteError(msg)

        error = reply.json()['error']
        msg += '\n' + error['message']
        if 'detail' in error:
            msg += '\n' + json.dumps(error['detail'], indent=2)

        raise RemoteError(msg)

    @staticmethod
    def _wait(reply):
        "Seconds until the site's rate limit window resets, if known"
        retry_after = reply.headers.get('Retry-After')
        if retry_after is not None:
            return float(retry_after)

        # Bitbucket reports the reset directly as seconds remaining
        reset = reply.headers.get('X-Ratelimit-Reset')
        if reset is not None:
            return float(reset)

        return None


class Github:
    @classmethod
    def api_check(cls, reply, expected=None, raises=None):
        raises = raises or {}
        raises[403] = RateLimitExceeded(GITHUB, cls._wait(reply))

        msg = api_check(reply, expected, raises)
        if msg is None:
            return

        reply_json = reply.json()

        if 'message' in reply_json:
            msg += '\n' + reply_json['message']
        if 'errors' in reply_json:
            msg += '\n' + reply_json['errors'][0]['message']

        raise RemoteError(msg)

    @staticmethod
    def _wait(reply):
        "Seconds until the site's rate limit window resets, if known"
        retry_after = reply.headers.get('Retry-After')
        if retry_after is not None:
            return float(retry_after)

        # Github reports the reset as an absolute unix timestamp
        reset = reply.headers.get('X-RateLimit-Reset')
        if reset is not None:
            return max(0, float(reset) - time.time())

        return None


class BitbucketRepo(Repo):
    BASE_URL = 'https://api.bitbucket.org/2.0/repositories/{owner}/{repo}'
    UID_FIELD = 'uuid'
    SSH_HOST = BITBUCKET

    def __init__(self, name, credentials=None):
        self.ref = RepoRef.cast(name, site='bitbucket')

        super().__init__(credentials)
        self._data = dict(
            full_name=self.ref.full_name,
            slug=self.ref.slug)

        self.url = self.auth(self.BASE_URL.format(
            owner=self.ref.owner.workspace, repo=self.ref.slug))

    def reply_check(self, reply, expected=None, raises=None):
        raises = raises or {}
        raises.update({
            403: AccessDenied(self.ref),
            404: RepositoryNotFound(self.ref)
        })
        Bitbucket.api_check(reply, expected, raises=raises)

    @classmethod
    def from_data(cls, data, credentials=None):
        instance = cls(data['full_name'], credentials)
        instance._data.update(dict(
            slug=data['slug'],
            full_name=data['full_name'],
            size=cls._get_size(data),
            access=cls._get_access(data),
            created=parse_date(data['created_on'])
        ))
        return instance

    @classmethod
    def _get_access(cls, data):
        return 'private' if data['is_private'] else 'public'

    @classmethod
    def _get_size(cls, data):
        return float(data['size']) / 1000

    @property
    @lru_cache()
    def clone_links(self):
        '''Example:
           "clone": [
            {
                "href": "https://bitbucket.org/repo-test/repo11.git",
                "name": "https"
            },
            {
                "href": "git@bitbucket.org:repo-test/repo11.git",
                "name": "ssh"
            }
        ]'''
        retval = {}
        for link in self.links['clone']:
            retval[link['name']] = link['href']
        return retval

    @property
    @lru_cache()
    def webpage(self):
        return self.links['html']['href']

    def gitattributes(self):
        return self._get_text_file(self.url + '/src/HEAD/.gitattributes')

    def last_commits(self, max_=3):
        commits_url = self.url + '/commits'
        result = http_get(commits_url, params={'pagelen': max_})
        self.reply_check(result)
        commits = result.json()['values']

        for c in commits[:max_]:
            yield dict(
                hash    = c['hash'],
                author  = c['author']['raw'],
                date    = c['date'],
                message = c['message'])

    def create(self, private=True):
        result = requests.post(self.url, data={'is_private':private})
        self.reply_check(result, raises={
            400: AlreadyExists(self.ref)
        })
        return self.slug

    def delete(self):
        self.reply_check(requests.delete(self.url), [204])

    def rename(self, new_name):
        if '/' in new_name:
            raise error('New name must have no workspace, transfer is not supported')

        self.check()

        # FIXME: this is required also on create
        result = requests.put(self.url, data={'name': new_name})
        self.reply_check(result)
        real_name = result.headers['Location'].split('/')[-1]
        return real_name

    @property
    @lru_cache()
    def permissions(self):
        URL = 'https://api.bitbucket.org/2.0/user/permissions/repositories?q=repository.name="{}"'
        url = self.auth(URL.format(self.ref.slug))
        print(url)
        result = http_get(url)
        print(self.ref)
        self.reply_check(result)
        result = result.json()

        if len(result['values']) == 0:
            return 'none'

        print(len(result['values']), result['values'])

        result = [r for r in result['values'] if r['repository']['full_name'] == self.ref.full_name][0]
        return result['permission']

    def list_collaborators(self):
        retval = ''

        url = self.url + '/collaborators'
        result = http_get(url)
        self.reply_check(result)
        data = result.json()

        for c in data.get('values', []):
            retval += f"-- {c['user']['username']} ({c['role']}) \n"

        return retval


class GithubRepo(Repo):
    BASE_URL = 'https://api.github.com/repos/{owner}/{repo}'
    ORG_URL  = 'https://api.github.com/orgs/{org}/repos'
    OWNER_URL = 'https://api.github.com/user/repos'
    UID_FIELD = 'id'
    SSH_HOST = GITHUB

    # FIXME: refactor superclass
    def __init__(self, name, credentials=None):
        self.ref = RepoRef.cast(name, site='github')

        super().__init__(credentials)
        self._data = dict(
            full_name=self.ref.full_name,
            slug=self.ref.slug)

        self.url = self.auth(self.BASE_URL.format(
            owner=self.ref.owner.workspace, repo=self.ref.slug))

    def reply_check(self, reply, expected=None, raises=None):
        raises = raises or {}
        raises.update({
            401: AccessDenied(self.ref),
            404: RepositoryNotFound(self.ref)
        })
        Github.api_check(reply, expected, raises=raises)

    @classmethod
    def from_data(cls, data, credentials=None):
        instance = cls(data['full_name'], credentials)
        instance._data.update(dict(
            slug=data['name'],
            full_name=data['full_name'],
            size=cls._get_size(data),
            access=cls._get_access(data),
            created=parse_date(data['created_at'])
        ))
        return instance

    @classmethod
    def _get_access(self, data):
        return 'private' if data['private'] else 'public'

    @classmethod
    def _get_size(cls, data):
        return float(data['size'])

    @property
    @lru_cache()
    def clone_links(self):
        return dict(
            ssh=self.ssh_url,
            https=self.clone_url
        )

    @property
    @lru_cache()
    def webpage(self):
        return self.html_url

    def gitattributes(self):
        # the 'raw' media type gives the file itself instead of base64 in JSON
        return self._get_text_file(
            self.url + '/contents/.gitattributes',
            headers={'Accept': 'application/vnd.github.raw'})

    def last_commits(self, max_=3):
        # https://developer.github.com/v3/repos/commits/#list-commits
        url = self.url + '/commits'
        logging.debug(safe_url(url))

        result = http_get(url, params={'per_page': max_})
        # 409: empty repository
        self.reply_check(result, [200, 409])
        if result.status_code == 409:
            return []

        commits = result.json()

        for c in commits[:max_]:
            yield dict(
                hash    = c['sha'],
                author  = "{} <{}>".format(
                    c['commit']['author']['name'], c['commit']['author']['email']),
                date    = c['commit']['author']['date'],
                message = c['commit']['message'])

    def last_ci_run(self):
        "Last GitHub Actions workflow run, None when there is none"
        # https://docs.github.com/en/rest/actions/workflow-runs#list-workflow-runs-for-a-repository
        result = http_get(self.url + '/actions/runs', params={'per_page': 1})
        self.reply_check(result)
        runs = result.json()['workflow_runs']
        if not runs:
            return None

        run = runs[0]
        return dict(
            workflow   = run['name'],
            title      = run['display_title'],
            status     = run['status'],
            conclusion = run['conclusion'],
            started    = parse_date(run['run_started_at']),
            updated    = parse_date(run['updated_at']))

    def get_user_url(self):
        if self.credentials and \
            self.ref.owner.workspace.lower() == self.credentials.username.lower():
            return self.OWNER_URL

        return self.ORG_URL.format(org=self.ref.owner.workspace)

    def create(self, private=True):
        url = self.auth(self.get_user_url())
        logging.debug(safe_url(url))

        result = requests.post(
            url,
            data=json.dumps({'name': self.slug, 'private': private}))

        self.reply_check(result, [201], raises={
            422: AlreadyExists(self.ref)
        })
        real_name = result.json()['name']
        return real_name

    def delete(self):
        self.reply_check(requests.delete(self.url), [204])

    def rename(self, new_name):
        # FIXME: github API supports transfers
        if '/' in new_name:
            raise error('New name must have no workspace, transfer is not supported')

        self.check()

        result = requests.patch(
            self.url,
            data=json.dumps({'name': new_name}))

        self.reply_check(result)
        real_name = result.json()['name'].split('/')[-1]
        return real_name

    def list_collaborators(self):
        retval = ''

        url = self.url + '/collaborators'
        result = http_get(url)
        self.reply_check(result)
        data = result.json()

        for c in data:
            retval += f"-- {c['login']} ({c['role_name']}) \n"

        return retval


class Workspace(Auth):
    def __str__(self):
        return str(self.name)

    def __repr__(self):
        return "<Workspace '{}'>".format(str(self))


class BitbucketWorkspace(Workspace):
    site = 'bitbucket'
    BASE_URL = 'https://api.bitbucket.org/2.0/repositories/{}'

    def __init__(self, name, credentials):
        super().__init__(credentials)
        if not isinstance(name, WorkspaceName):
            name = WorkspaceName(name, 'bitbucket')

        self.name = name
        self.url = self.BASE_URL.format(name.workspace)

    def ls_repos(self, by_date=False, limit=None):
        """Repositories sorted by name, or by creation date (newest first).
        With a limit, pages are sized to ask no more than needed, but the
        caller stops the iteration"""
        params = dict(sort='-created_on' if by_date else 'slug')
        if limit is not None:
            params['pagelen'] = page_size(limit)

        next_link = with_query(self.url, **params)
        while next_link is not None:
            next_link = self.auth(next_link)
            result = http_get(next_link)
            logging.debug(safe_url(next_link))
            Bitbucket.api_check(result)

            page = result.json()
            next_link = page.get('next')
            for repo in page['values']:
                yield BitbucketRepo.from_data(repo, self.credentials)

    def check(self):
        Bitbucket.api_check(http_get(self.auth(self.url)))

    def make_repo(self, reponame):
        return BitbucketRepo(
            RepoRef.from_parts(self.name.workspace, reponame, 'bitbucket'),
            self.credentials)


class GithubWorkspace(Workspace):
    site = 'github'
    ORG_URL   = 'https://api.github.com/orgs/{org}/repos'
    USER_URL  = 'https://api.github.com/users/{user}/repos'
    OWNER_URL = 'https://api.github.com/user/repos'

    def __init__(self, name, credentials):
        super().__init__(credentials)
        if not isinstance(name, WorkspaceName):
            name = WorkspaceName(name, 'github')

        self.name = name
        self.url = self.ORG_URL.format(org=name.workspace)
        result = http_get(self.auth(self.url))
        if result.status_code == 404:
            logging.info("'{}' is not an organization. Trying as user.".format(
                name.workspace))
            self.url = self.get_user_url()

    def get_user_url(self):
        if self.credentials \
            and self.name.workspace.lower() == self.credentials.username.lower():
            return self.OWNER_URL + '?type=owner'

        return self.USER_URL.format(user=self.name.workspace)

    def ls_repos(self, by_date=False, limit=None):
        """Repositories in the site's order (by creation date for organizations,
        by name for users), or by creation date (newest first). With a limit,
        pages are sized to ask no more than needed, but the caller stops the
        iteration"""
        def get_next_link(result):
            try:
                return result.links['next']['url']
            except KeyError:
                return None

        params = {}
        if by_date:
            params.update(sort='created', direction='desc')
        if limit is not None:
            params['per_page'] = page_size(limit)

        next_link = with_query(self.url, **params)
        while next_link is not None:
            next_link = self.auth(next_link)
            result = http_get(next_link)
            logging.debug(safe_url(next_link))
            Github.api_check(result)

            page = result.json()
            next_link = get_next_link(result)

            for repo in page:
                yield GithubRepo.from_data(repo, self.credentials)

    def check(self):
        Github.api_check(http_get(self.auth(self.url)))

    def make_repo(self, reponame):
        return GithubRepo(
            RepoRef.from_parts(self.name.workspace, reponame, 'github'),
            self.credentials)
