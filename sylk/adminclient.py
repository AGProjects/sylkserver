"""A client of the webrtcgateway admin API, for the tools/sylk-* scripts run on
a workstation: they ask one live SylkServer through its admin web interface,
with the admin credentials, instead of reading Cassandra or the nodes directly.

The domain last used (the login worked) is kept in ~/.config/sylkserver/last_domain
and used when none is given.

Each domain has its folder, ~/.config/sylkserver/<domain>/ (with --server and
no domain, the server's host name), holding:
  config.json      the domain's configuration document, as found in DNS: the
                   TXT record _sylkserver.<domain> names it, as the clients
                   find it. Fetched again after a day, and used past that when
                   DNS or the server cannot be reached.
  credentials.ini  the admin credentials, kept readable by its owner only:
                       [admin]
                       username = admin
                       password = ...
                       secret = ...        http_management_auth_secret, instead of username/password
                       verify_tls = yes
                       url = ...           optional, instead of the one from config.json
                   Asked for when missing (on a terminal) and saved once the login worked.

The admin URL, the first found winning: --server, SYLK_ADMIN_URL, url in
credentials.ini, adminServer of config.json, else its wsServer with /ws
replaced by /admin (wss://host:port/webrtcgateway/ws -> https://host:port/webrtcgateway/admin).
It is where the admin UI is: https://host/webrtcgateway/admin on the built-in
web server, or http(s)://host:port of http(s)_management_interface.
The credentials: --user / --secret, SYLK_ADMIN_USER / SYLK_ADMIN_PASSWORD /
SYLK_ADMIN_SECRET, then credentials.ini.

dnspython is used for the TXT lookup when installed, else dig.
"""

import configparser
import getpass
import http.cookiejar
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

__all__ = 'AdminError', 'AdminClient', 'add_arguments', 'from_options', 'discover', 'is_domain'


CONFIG_DIR = os.path.expanduser('~/.config/sylkserver')
CONFIG_TTL = 86400      # seconds a domain's config.json is used before it is fetched again
LAST_DOMAIN_FILE = os.path.join(CONFIG_DIR, 'last_domain')
TIMEOUT = 30

DOMAIN_RE = re.compile(r'^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$', re.IGNORECASE)


def is_domain(text):
    return bool(text) and bool(DOMAIN_RE.match(text))


class AdminError(Exception):
    pass


class AdminClient(object):
    def __init__(self, url, username=None, password=None, secret=None, verify_tls=True, timeout=TIMEOUT, on_login=None):
        self.url = url.rstrip('/') + '/'
        self.on_login = list(on_login or [])     # called once the first login worked (save the credentials, the domain)
        self.username = username
        self.password = password
        self.secret = secret
        self.timeout = timeout
        context = ssl.create_default_context()
        if not verify_tls:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context),
                                                  urllib.request.HTTPCookieProcessor(self.cookies))
        self.logged_in = False

    def _request(self, method, path, body=None):
        headers = {'Accept': 'application/json'}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers['Content-Type'] = 'application/json'
        if self.secret:
            headers['Authorization'] = self.secret
        request = urllib.request.Request(self.url + path, data=data, headers=headers, method=method)
        return self.opener.open(request, timeout=self.timeout)

    def login(self):
        if self.secret or not self.username:
            return
        if self.password is None:
            self.password = getpass.getpass(f'Admin password for {self.username} at {self.url}: ')
        self.cookies.clear()
        try:
            self._request('POST', 'login', {'username': self.username, 'password': self.password}).close()
        except urllib.error.HTTPError as e:
            raise AdminError('login refused: ' + ('invalid credentials' if e.code == 401 else f'{e.code} {e.reason}'))
        except (urllib.error.URLError, OSError) as e:
            raise AdminError(f'cannot reach {self.url}: {getattr(e, "reason", e)}')
        self.logged_in = True
        self._logged_in()

    def _logged_in(self):
        callbacks, self.on_login = self.on_login, []
        for callback in callbacks:
            callback(self)

    def get(self, path, **params):
        """The JSON answer to GET path?params; logs in first, and again once when the session is gone (a server restart)."""
        params = {key: value for key, value in params.items() if value not in (None, '')}
        if params:
            path += '?' + urllib.parse.urlencode(params)
        if not self.logged_in:
            self.login()
        for attempt in (1, 2):
            try:
                with self._request('GET', path) as response:
                    answer = json.load(response)
                self._logged_in()     # without a login (a secret): the first answer
                return answer
            except urllib.error.HTTPError as e:
                if e.code == 403 and attempt == 1 and self.username and not self.secret:
                    self.login()
                    continue
                try:
                    answer = json.load(e)
                except Exception:
                    answer = None
                if isinstance(answer, dict) and answer.get('error'):
                    raise AdminError(answer['error'])
                raise AdminError('not authorized: check the admin credentials' if e.code == 403 else f'{e.code} {e.reason}')
            except (urllib.error.URLError, OSError) as e:
                raise AdminError(f'cannot reach {self.url}: {getattr(e, "reason", e)}')
            except ValueError:
                raise AdminError(f'{self.url}{path} did not answer JSON: is the URL that of the admin interface?')


def lookup_txt(name):
    """The strings of the TXT records of name."""
    try:
        import dns.resolver
    except ImportError:
        dig = shutil.which('dig')
        if dig is None:
            raise AdminError(f'cannot look up {name}: neither dnspython nor dig is installed')
        try:
            output = subprocess.run([dig, '+short', 'TXT', name], capture_output=True, text=True, timeout=TIMEOUT).stdout
        except (OSError, subprocess.SubprocessError) as e:
            raise AdminError(f'cannot look up {name}: {e}')
        # dig prints each record on a line, its strings quoted
        return [''.join(re.findall(r'"((?:[^"\\]|\\.)*)"', line)) or line.strip() for line in output.splitlines() if line.strip()]
    try:
        answer = dns.resolver.resolve(name, 'TXT') if hasattr(dns.resolver, 'resolve') else dns.resolver.query(name, 'TXT')
    except Exception as e:
        raise AdminError(f'cannot look up {name}: {e}')
    return [b''.join(record.strings).decode('utf-8', 'replace') for record in answer]


def admin_url_of(document):
    """The admin URL a configuration document points at: adminServer, else from wsServer."""
    if document.get('adminServer'):
        return document['adminServer']
    ws = document.get('wsServer')
    if not ws:
        raise AdminError('the configuration document has no wsServer')
    parts = urllib.parse.urlsplit(ws)
    scheme = {'wss': 'https', 'ws': 'http'}.get(parts.scheme, parts.scheme)
    path = parts.path.rstrip('/')
    path = path[:-len('/ws')] + '/admin' if path.endswith('/ws') else '/webrtcgateway/admin'
    return urllib.parse.urlunsplit((scheme, parts.netloc, path, '', ''))


def folder_of(name):
    """~/.config/sylkserver/<name>, created readable by its owner only."""
    name = name.lower().strip('.')
    if not name or '/' in name or name.startswith('.'):
        raise AdminError(f'not a domain: {name}')
    path = os.path.join(CONFIG_DIR, name)
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def discover(domain, folder, verify_tls=True):
    """The configuration document of domain, from its _sylkserver TXT record, kept in folder/config.json."""
    path = os.path.join(folder, 'config.json')
    cached = None
    try:
        with open(path) as f:
            cached = json.load(f)
    except (OSError, ValueError):
        pass
    if cached and time.time() - cached.get('fetched', 0) < CONFIG_TTL:
        return cached['document']
    try:
        records = lookup_txt(f'_sylkserver.{domain}')
        urls = [match.group(0) for record in records for match in [re.search(r'https?://\S+', record)] if match]
        if not urls:
            raise AdminError(f'no configuration document named by the TXT record _sylkserver.{domain}')
        context = ssl.create_default_context()
        if not verify_tls:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        try:
            with urllib.request.urlopen(urls[0], timeout=TIMEOUT, context=context) as response:
                document = json.load(response)
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise AdminError(f'cannot fetch the configuration document {urls[0]}: {getattr(e, "reason", e)}')
        if not isinstance(document, dict):
            raise AdminError(f'the configuration document {urls[0]} is not a JSON object')
    except AdminError as e:
        if cached:
            print(f'{e}; using the configuration of {domain} fetched {time.strftime("%Y-%m-%d %H:%M", time.localtime(cached.get("fetched", 0)))}', file=sys.stderr)
            return cached['document']
        raise
    try:
        with open(path, 'w') as f:
            json.dump({'fetched': time.time(), 'document_url': urls[0], 'document': document}, f, indent=2)
    except OSError as e:
        print(f'Cannot save {path}: {e}', file=sys.stderr)
    return document


def save_credentials(path, values):
    """Write values into [admin] of the credentials.ini at path, readable by its owner only."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(path)
    if not parser.has_section('admin'):
        parser.add_section('admin')
    for key, value in values.items():
        if value:
            parser.set('admin', key, value)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, 'w') as f:
        parser.write(f)
    os.chmod(path, 0o600)
    print(f'Credentials saved in {path}', file=sys.stderr)


def add_arguments(parser):
    group = parser.add_argument_group('remote server', 'ask a SylkServer through its admin web interface: give a domain, or --server (see sylk/adminclient.py)')
    group.add_argument('--server', metavar='URL', help='the admin URL, e.g. https://sylk.example.com/webrtcgateway/admin (or SYLK_ADMIN_URL); default: found from the domain')
    group.add_argument('--user', metavar='NAME', help='the admin username (the password is asked for, or SYLK_ADMIN_PASSWORD)')
    group.add_argument('--secret', metavar='SECRET', help='http_management_auth_secret, instead of a username')
    group.add_argument('--insecure', action='store_true', help='do not verify the TLS certificate of the server')


def last_domain():
    try:
        with open(LAST_DOMAIN_FILE) as f:
            return f.read().strip() or None
    except OSError:
        return None


def remember_domain(domain):
    if domain == last_domain():
        return
    try:
        os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
        with open(LAST_DOMAIN_FILE, 'w') as f:
            f.write(domain + '\n')
    except OSError as e:
        print(f'Cannot save {LAST_DOMAIN_FILE}: {e}', file=sys.stderr)


def from_options(options, domain=None, use_last=True):
    """An AdminClient when a server is given (a domain, --server or SYLK_ADMIN_URL), or a
    domain was used before (unless use_last is false), else None."""
    url = options.server or os.environ.get('SYLK_ADMIN_URL')
    if not url and not domain and use_last:
        domain = last_domain()
        if domain:
            print(f'Using {domain}, the domain last used (give another, or --local on a node)', file=sys.stderr)
    if not url and not domain:
        return None
    domain = domain.lower() if domain else None
    if url and '://' not in url:
        url = 'https://' + url
    folder = folder_of(domain or urllib.parse.urlsplit(url).hostname or '')
    credentials = os.path.join(folder, 'credentials.ini')
    parser = configparser.ConfigParser(inline_comment_prefixes=(';', '#'), interpolation=None)
    parser.read(credentials)
    config = dict(parser.items('admin')) if parser.has_section('admin') else {}
    verify = not options.insecure and config.get('verify_tls', 'yes').strip().lower() not in ('no', 'false', 'off', '0')
    url = url or config.get('url') or admin_url_of(discover(domain, folder, verify))
    if '://' not in url:
        url = 'https://' + url
    secret = options.secret or os.environ.get('SYLK_ADMIN_SECRET') or config.get('secret')
    username = options.user or os.environ.get('SYLK_ADMIN_USER') or (None if secret else config.get('username'))
    password = os.environ.get('SYLK_ADMIN_PASSWORD') or (config.get('password') if username and username == config.get('username') else None)
    asked = {}
    if not secret and not username:
        if not sys.stdin.isatty():
            raise AdminError(f'no admin credentials for {url}: give --user or --secret, or set them in {credentials}')
        username = input(f'Admin username for {url}: ').strip()
        if not username:
            raise AdminError('no admin username given')
    if username and not secret and not password:
        password = getpass.getpass(f'Admin password for {username} at {url}: ')
        asked = {'username': username, 'password': password}
    if (options.user or options.secret) and not asked:
        asked = {'username': username, 'password': password} if username else {'secret': secret}
    stored = {key: config.get(key) for key in ('username', 'password', 'secret')}
    on_login = []
    if asked and any(asked.get(key) != stored.get(key) for key in asked):
        on_login.append(lambda client: save_credentials(credentials, asked))
    if domain:
        on_login.append(lambda client: remember_domain(domain))
    return AdminClient(url, username=username, password=password, secret=secret, verify_tls=verify, on_login=on_login)
