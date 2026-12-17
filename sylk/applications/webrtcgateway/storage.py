
import base64
import datetime
import hashlib
import json
import os
import pickle as pickle
import time
from functools import partial
from collections import defaultdict, deque
from shutil import rmtree
from types import SimpleNamespace

from application.python.types import Singleton
from application.system import makedirs
from dateutil.tz import tzlocal
from sipsimple.threading import run_in_thread
from sipsimple.util import ISOTimestamp
from twisted.internet import defer, reactor

from sylk.configuration import ServerConfig

from .configuration import CassandraConfig, FileStorageConfig, GeneralConfig
from .datatypes import FileTransferData
from .errors import StorageError
from .location import location_session_id
from .logger import log, file_transfers_log, messaging_log
from .metrics import Metrics
from .models import xcap

__all__ = 'TokenStorage',


# Lifetime of an account's API token (message history, account storage, file
# uploads), the same for both storage backends. Renewed on every store.
API_TOKEN_TTL = 31 * 24 * 3600


def location_track_session_id(content_type, content, metadata=None):
    """Session/origin id shared by every tick of one live-location track.

    Every application/sylk-location-sharing tick (origin, updates, and the
    location_stop marker) carries a cleartext ``sessionId`` == the origin
    message id. Returns that id so removeMessage can cascade-remove a track's
    update ticks when its origin is removed. Returns None when the message is
    not a location-sharing tick, or is a one-shot share (no ``sessionId``, so
    no trail to cascade). Only the cleartext envelope is read — the coords
    stay encrypted and untouched — from the metadata column for a version 2
    payload and from the message body for version 1 (see .location).
    """
    return location_session_id(content_type, content, metadata)


def _hash_uri(uri):
    return base64.urlsafe_b64encode(hashlib.md5(uri.encode('utf-8')).digest()).rstrip(b'=\n').decode('utf-8')


def transfer_folder_names(account, contact, transfer_id):
    """The folders a transfer can have, relative to file_transfer_dir: it is stored once, under either party, by plain or legacy hashed name."""
    transfer_id = str(transfer_id or '')
    if not transfer_id or '/' in transfer_id or transfer_id.startswith('.') or not account or not contact:
        return []
    folders = []
    for encode in (lambda uri: uri, _hash_uri, lambda uri: _hash_uri('sip:' + uri)):
        one, two = encode(account), encode(contact)
        for top, sub in ((one, two), (two, one)):
            folder = os.path.join(top[:1], top, sub, transfer_id)
            if folder not in folders:
                folders.append(folder)
    return folders


def transfer_folders(account, contact, transfer_id):
    """The folders of a transfer on this node's disk."""
    root = GeneralConfig.file_transfer_dir.normalized
    return [os.path.join(root, folder) for folder in transfer_folder_names(account, contact, transfer_id) if os.path.isdir(os.path.join(root, folder))]


def release_transfer_files(account, contact, transfer_id, peer_keeps):
    """Remove the files of a transfer whose row of `account` is removed, unless the other party still has it.

    With SIP Thor, also from the other nodes that hold it (see file_locations.py),
    which is done synchronously: on the Cassandra backend this runs in the
    cassandra thread. Returns the number of transfer folders removed."""
    if peer_keeps:
        return 0
    root = GeneralConfig.file_transfer_dir.normalized
    removed = set()
    for folder in transfer_folders(account, contact, transfer_id):
        rmtree(folder, ignore_errors=True)
        file_transfers_log.info(f'Removed transfer files {folder}')
        removed.add(os.path.relpath(folder, root))
    from .file_locations import FileLocations
    removed |= FileLocations().release(transfer_id, transfer_folder_names(account, contact, transfer_id))
    return len(removed)


# TODO: Maybe add some more metadata like the modification date so we know when a token was refreshed,
# and thus it's ok to scrap it after a reasonable amount of time.

CASSANDRA_MODULES_AVAILABLE = False
try:
    from cassandra.cqlengine import columns, connection
except ImportError:
    pass
else:
    try:
        from cassandra.cqlengine.models import Model
    except ImportError:
        pass
    else:
        CASSANDRA_MODULES_AVAILABLE = True
        from cassandra import InvalidRequest
        from cassandra.cluster import NoHostAvailable
        from cassandra.cqlengine import CQLEngineException
        from cassandra.cqlengine.query import LWTException
        from cassandra.concurrent import execute_concurrent_with_args
        from cassandra.policies import DCAwareRoundRobinPolicy
        from cassandra import DriverException, OperationTimedOut, RequestExecutionException

        from .models.storage.cassandra import (ChatAccount, ChatMessage,
                                               ChatMessageIdMapping, PublicKey,
                                               PushTokens)
        if CassandraConfig.push_tokens_table:
            PushTokens.__table_name__ = CassandraConfig.push_tokens_table


def cassandra_not_connected(e):
    """Whether e is the error of everything tried before the first connection to Cassandra."""
    return isinstance(e, CQLEngineException) and not CassandraConnection().connected


def cassandra_error(e):
    """One line describing a Cassandra driver error, with the error of every host tried."""
    if cassandra_not_connected(e):
        return 'not connected yet'
    if isinstance(e, NoHostAvailable):
        errors = getattr(e, 'errors', None) or {}
        text = 'no Cassandra host available'
        if errors:
            text += ' (%s)' % ', '.join('%s: %s' % (host, error) for host, error in errors.items())
        return text
    return '%s: %s' % (type(e).__name__, e)


def run_in_cassandra_thread(func=None, deferred=None):
    """run_in_thread('cassandra') logging an unreachable or failing Cassandra as
    one error line instead of a traceback. With deferred (the Deferred of a
    lookup), a failure errbacks it with StorageError, so the caller is never
    left waiting."""
    if func is None:
        return partial(run_in_cassandra_thread, deferred=deferred)
    name = func.__qualname__.replace('.<locals>', '')

    def fail(text):
        if deferred is not None:
            reactor.callFromThread(lambda: deferred.called or deferred.errback(StorageError(text)))

    def wrapper(*args, **kw):
        try:
            return func(*args, **kw)
        except StorageError as e:
            fail(str(e) or 'storage error')  # already logged
        except (NoHostAvailable, OperationTimedOut, RequestExecutionException, DriverException) as e:
            text = 'Cassandra %s failed: %s' % (name, cassandra_error(e))
            log.error(text)
            fail(text)
        except Exception as e:
            if cassandra_not_connected(e):
                text = 'Cassandra %s failed: not connected yet' % name
                log.error(text)
                fail(text)
                return
            if deferred is None:
                raise
            log.exception('Cassandra %s failed' % name)
            fail('Cassandra %s failed: %s: %s' % (name, type(e).__name__, e))
    # no functools.wraps: run_in_thread rebuilds the signature of what it wraps, and
    # with __wrapped__ it would take func's parameters but the wrapper's (missing)
    # defaults, making every argument with a default required
    wrapper.__name__, wrapper.__qualname__, wrapper.__doc__, wrapper.__module__ = func.__name__, func.__qualname__, func.__doc__, func.__module__
    return run_in_thread('cassandra')(wrapper)


def storage_errback(logger, what):
    """Errback for a storage lookup whose failure needs no answer: logs one line
    for a StorageError (the cause is logged where it happened)."""
    def errback(failure):
        failure.trap(StorageError)
        logger.warning('%s: message storage unavailable' % what)
    return errback


class FileTokenStorage(object):
    def __init__(self):
        self._tokens = defaultdict()

    @run_in_thread('file-io')
    def _save(self):
        with open(os.path.join(FileStorageConfig.storage_dir, 'webrtc_device_tokens'), 'wb+') as f:
            pickle.dump(self._tokens, f)

    @run_in_thread('file-io')
    def load(self):
        try:
            tokens = pickle.load(open(os.path.join(FileStorageConfig.storage_dir, 'webrtc_device_tokens'), 'rb'))
        except Exception:
            pass
        else:
            self._tokens.update(tokens)

    def __getitem__(self, key):
        try:
            return self._tokens[key]
        except KeyError:
            return {}

    def add(self, account, contact_params, user_agent):
        token = contact_params['pn_tok']
        background_token = None
        if contact_params['pn_type'] == 'ios':
            try:
                (token, background_token) = contact_params['pn_tok'].split('-', 1)
            except ValueError:
                pass
        data = {
            'device_id': contact_params['pn_device'],
            'platform': contact_params['pn_type'],
            'silent': contact_params['pn_silent'],
            'app_id': contact_params['pn_app'],
            'user_agent': user_agent,
            'background_token': background_token,
            'token': token
        }
        key = f"{data['app_id']}-{data['device_id']}"
        if account in self._tokens:
            if isinstance(self._tokens[account], set):
                self._tokens[account] = {}
            # Remove old storage layout based on device id
            if contact_params['pn_device'] in self._tokens[account]:
                del self._tokens[account][contact_params['pn_device']]

            # Remove old storage layout based on token
            if token in self._tokens[account]:
                del self._tokens[account][token]

            # Remove old unsplit token if exists, can be removed if all tokens are stored split
            if background_token is not None:
                try:
                    del self._tokens[account][contact_params['pn_tok']]
                except (IndexError, KeyError):
                    pass
            self._tokens[account][key] = data
        else:
            self._tokens[account] = {key: data}
        self._save()

    def remove(self, account, app_id, device_id):
        key = f'{app_id}-{device_id}'
        try:
            del self._tokens[account][key]
        except KeyError:
            pass
        self._save()

    def removeAll(self, account):
        try:
            del self._tokens[account]
        except KeyError:
            pass
        self._save()


class CassandraConnection(object, metaclass=Singleton):
    """The connection to Cassandra. Tried until it is made: the driver reconnects only one it once had."""

    DELAYS = (1, 5, 15, 30)  # seconds, the last one repeated

    def __init__(self):
        self.connected = False
        self._failures = 0
        self._waiting = []
        self._connect()

    def when_connected(self, call):
        """Do call now, or once connected. For the cassandra thread, where it is done."""
        if self.connected:
            call()
        else:
            self._waiting.append(call)

    @run_in_cassandra_thread
    def _connect(self):
        from cassandra.io import twistedreactor
        try:
            connection.setup(CassandraConfig.cluster_contact_points, CassandraConfig.keyspace, load_balancing_policy=DCAwareRoundRobinPolicy(), protocol_version=4, connection_class=twistedreactor.TwistedConnection)
        except Exception as e:
            # also a name that does not resolve yet, when the whole server starts
            delay = self.DELAYS[min(self._failures, len(self.DELAYS) - 1)]
            self._failures += 1
            log.error('Not able to connect to any of the Cassandra contact points, trying again in %d seconds: %s: %s' % (delay, type(e).__name__, e))
            reactor.callFromThread(reactor.callLater, delay, self._connect)
            return
        self.connected = True
        if self._failures:
            log.info('Connected to Cassandra after %d failed attempts' % self._failures)
        waiting, self._waiting = self._waiting, []
        for call in waiting:
            try:
                call()
            except Exception as e:
                log.error('Cassandra: what waited for the connection failed: %s' % cassandra_error(e))


class CassandraTokenStorage(object):
    @run_in_cassandra_thread
    def load(self):
        CassandraConnection()

    def __getitem__(self, key):
        deferred = defer.Deferred()

        @run_in_cassandra_thread(deferred=deferred)
        def query_tokens(key):
            username, domain = key.split('@', 1)
            tokens = {}
            for device in PushTokens.objects(PushTokens.username == username, PushTokens.domain == domain):
                tokens[f'{device.app_id}-{device.device_id}'] = {'device_id': device.device_id, 'token': device.device_token,
                                                                 'platform': device.platform, 'silent': device.silent,
                                                                 'app_id': device.app_id, 'background_token': device.background_token}
            reactor.callFromThread(deferred.callback, tokens)
            return tokens
        query_tokens(key)
        return deferred

    @run_in_cassandra_thread
    def add(self, account, contact_params, user_agent):
        username, domain = account.split('@', 1)

        token = contact_params['pn_tok']
        background_token = None
        if contact_params['pn_type'] == 'ios':
            try:
                (token, background_token) = contact_params['pn_tok'].split('-', 1)
            except ValueError:
                pass

        # Remove old unsplit token if exists, can be removed if all tokens are stored split
        if background_token is not None:
            try:
                old_token = PushTokens.objects(PushTokens.username == username, PushTokens.domain == domain)[0]
            except (IndexError, LWTException):
                pass
            else:
                if old_token.device_token == contact_params['pn_tok']:
                    old_token.delete()
        try:
            PushTokens.create(username=username, domain=domain, device_id=contact_params['pn_device'],
                              device_token=token, background_token=background_token, platform=contact_params['pn_type'],
                              silent=contact_params['pn_silent'], app_id=contact_params['pn_app'], user_agent=user_agent)
        except (CQLEngineException, InvalidRequest) as e:
            log.error(f'Storing token failed: {e}')
            raise StorageError

    @run_in_cassandra_thread
    def remove(self, account, app_id, device_id):
        username, domain = account.split('@', 1)
        try:
            PushTokens.objects(PushTokens.username == username, PushTokens.domain == domain,
                               PushTokens.device_id == device_id, PushTokens.app_id == app_id).if_exists().delete()
        except LWTException:
            pass


class FileAddressBookStorage(object):
    def __init__(self):
        self._storage_path = os.path.join(FileStorageConfig.storage_dir, 'addressbooks')
        makedirs(self._storage_path)

    def _addressbook_path(self, account_id):
        return os.path.join(self._storage_path, account_id + '.json')

    @run_in_thread('file-io')
    def _save(self, account_id, addressbook):
        path = self._addressbook_path(account_id)
        makedirs(os.path.dirname(path))
        with open(path, 'w') as f:
            json.dump(addressbook, f)

    def _load_addressbook(self, account_id):
        try:
            with open(self._addressbook_path(account_id), 'r') as f:
                data = json.load(f)
                return data
        except (OSError, IOError) as e:
            raise e

    def __getitem__(self, account_id):
        deferred = defer.Deferred()

        @run_in_thread('file-io')
        def query(account_id):
            data = {}

            try:
                data = self._load_addressbook(account_id)
            except (OSError, IOError):
                pass

            reactor.callFromThread(deferred.callback, data)
            return

        query(account_id)
        return deferred

    @run_in_thread('file-io')
    def update(self, account_id, item, item_type, action="update"):
        try:
            data = self._load_addressbook(account_id)
        except (OSError, IOError):
            data = {'contacts': [], 'groups': [], 'policies': []}

        list_map = {
            "contact": data['contacts'],
            "group": data['groups'],
            "policy": data['policies']
        }

        lst = list_map.get(item_type)
        if lst is None:
            raise ValueError(f"Unknown type: {item_type}")

        if action == "delete":
            for i, existing in enumerate(lst):
                if existing['id'] == item.id:
                    lst.pop(i)
                    break
        else:  # add or update
            for i, existing in enumerate(lst):
                if existing['id'] == item.id:
                    lst[i] = item.__data__
                    break
            else:
                if action == "add":
                    lst.append(item.__data__)

        self._save(account_id, data)


class FileMessageStorage(object):
    def __init__(self):
        self._public_keys = defaultdict()
        self._accounts = defaultdict()
        self._storage_path = os.path.join(FileStorageConfig.storage_dir, 'conversations')

    def _json_dateconverter(self, o):
        if isinstance(o, datetime.datetime):
            return o.__str__()

    @run_in_thread('file-io')
    def _save(self):
        with open(os.path.join(self._storage_path, 'accounts.json'), 'w+') as f:
            json.dump(self._accounts, f, default=self._json_dateconverter)
        with open(os.path.join(self._storage_path, 'public_keys.json'), 'w+') as f:
            json.dump(self._public_keys, f, default=self._json_dateconverter)

    def _save_messages(self, account, messages):
        with open(os.path.join(self._storage_path, account[0], f'{account}_messages.json'), 'w+') as f:
            json.dump(messages, f, default=self._json_dateconverter, indent=4)

    def _save_id_by_timestamp(self, account, ids):
        with open(os.path.join(self._storage_path, account[0], f'{account}_id_timestamp.json'), 'w+') as f:
            json.dump(ids, f, default=self._json_dateconverter)

    @run_in_thread('file-io')
    def load(self):
        makedirs(self._storage_path)
        try:
            accounts = json.load(open(os.path.join(self._storage_path, 'accounts.json'), 'r'))
        except (OSError, IOError):
            pass
        else:
            self._accounts.update(accounts)
        try:
            public_keys = json.load(open(os.path.join(self._storage_path, 'public_keys.json'), 'r'))
        except (OSError, IOError):
            pass
        else:
            self._public_keys.update(public_keys)

    def _load_id_by_timestamp(self, account):
        try:
            with open(os.path.join(self._storage_path, account[0], f'{account}_id_timestamp.json'), 'r') as f:
                data = json.load(f)
                return data
        except (OSError, IOError) as e:
            raise e

    def _load_messages(self, account):
        try:
            with open(os.path.join(self._storage_path, account[0], f'{account}_messages.json'), 'r') as f:
                messages = json.load(f)
                return messages
        except (OSError, IOError) as e:
            raise e

    def __getitem__(self, key):
        deferred = defer.Deferred()

        @run_in_thread('file-io')
        def query(account, message_id, since):
            messages = []
            timestamp = None

            try:
                id_by_timestamp = self._load_id_by_timestamp(account)
            except (OSError, IOError):
                reactor.callFromThread(deferred.callback, messages)
                return

            if message_id is not None:
                try:
                    timestamp = id_by_timestamp[message_id]
                except KeyError:
                    try:
                        messages = self._load_messages(account)
                    except (OSError, IOError):
                        reactor.callFromThread(deferred.callback, messages)
                        return

                    if since:
                        timestamp = ISOTimestamp(since)
                    else:
                        reactor.callFromThread(deferred.callback, messages)
                        return
                else:
                    timestamp = ISOTimestamp(timestamp)

            if since and not message_id:
                timestamp = ISOTimestamp(since)

            try:
                messages = self._load_messages(account)
            except (OSError, IOError):
                reactor.callFromThread(deferred.callback, messages)
                return
            else:
                if timestamp is not None:
                    # stored created_at values are naive local time (datetime.now()),
                    # while 'since' from the client may carry a timezone offset --
                    # normalize both sides to aware datetimes before comparing
                    if timestamp.tzinfo is None:
                        timestamp = timestamp.replace(tzinfo=tzlocal())

                    def _created_at(message):
                        value = ISOTimestamp(message['created_at'])
                        return value if value.tzinfo is not None else value.replace(tzinfo=tzlocal())

                    messages = [message for message in messages if _created_at(message) > timestamp]
                    reactor.callFromThread(deferred.callback, messages)
                else:
                    reactor.callFromThread(deferred.callback, messages)
        try:
            since = key[2]
        except IndexError:
            since = None
        query(key[0], key[1], since)
        return deferred

    def get_account(self, account):
        try:
            return SimpleNamespace(account=account, **self._accounts[account])
        except KeyError:
            return None

    def wait_for_account(self, account, what):
        return self.get_account(account)

    def get_account_token(self, account):
        try:
            if datetime.datetime.now() < datetime.datetime.fromisoformat(str(self._accounts[account]['token_expire'])):
                return self._accounts[account]['api_token']
            return None
        except KeyError:
            return None

    def remove_account_token(self, account):
        if account in self._accounts:
            self._accounts[account]['api_token'] = ''
            self._save()

    def add_account(self, account):
        timestamp = datetime.datetime.now()

        if account not in self._accounts:
            self._accounts[account] = {'last_login': timestamp}
            self._save()
        else:
            self._accounts[account]['last_login'] = timestamp
            self._save()

    def get_public_key(self, account):
        try:
            return self._public_keys[account]['content']
        except KeyError:
            return None

    def remove_account(self, account):
        if account in self._accounts:
            del self._accounts[account]
            self._save()

    def remove_public_key(self, account):
        if account in self._public_keys:
            del self.public_keys[account]
            self._save()

    def add_account_token(self, account, token):
        timestamp = datetime.datetime.now()
        if account not in self._accounts:
            # as the Cassandra backend: logged, not raised (no caller waits on the store)
            log.error(f'Updating API token for {account} failed')
            return
        self._accounts[account]['api_token'] = token
        self._accounts[account]['token_expire'] = timestamp + datetime.timedelta(seconds=API_TOKEN_TTL)
        self._save()

    @run_in_thread('file-io')
    def mark_conversation_read(self, account, contact):
        try:
            messages = self._load_messages(account)
        except (OSError, IOError):
            return
        else:
            for idx, message in enumerate(messages):
                if message['contact'] == contact:
                    message['disposition'] = []
                    messages[idx] = message
            self._save_messages(account, messages)

    @run_in_thread('file-io')
    def update(self, account, state, message_id):
        try:
            messages = self._load_messages(account)
        except (OSError, IOError):
            return

        try:
            id_by_timestamp = self._load_id_by_timestamp(account)
        except (OSError, IOError):
            return
        else:
            try:
                timestamp = id_by_timestamp[message_id]
            except KeyError:
                return
            else:
                for idx, message in enumerate(messages):
                    if message['created_at'] == timestamp and message['message_id'] == message_id:
                        if message['state'] == 'displayed':
                            break  # final
                        if message['state'] != 'received':
                            message['state'] = state
                        if state == 'delivered':
                            try:
                                message['disposition'].remove('positive-delivery')
                            except ValueError:
                                pass
                        elif state == 'displayed':
                            message['disposition'] = []
                        messages[idx] = message
                        self._save_messages(account, messages)
                        break

    @run_in_thread('file-io')
    def add(self, account, contact, direction, content, content_type, timestamp, disposition_notification, message_id, state=None, metadata=None):
        Metrics().count_message(content_type)
        try:
            msg_timestamp = datetime.datetime.fromisoformat(timestamp)
        except ValueError:
            msg_timestamp = datetime.datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%S.%f%z")
        timestamp = datetime.datetime.now()

        messages = []
        id_by_timestamp = {}

        try:
            messages = self._load_messages(account)
        except (OSError, IOError):
            makedirs(os.path.join(self._storage_path, account[0]))

        timestamp_not_found = True
        try:
            id_by_timestamp = self._load_id_by_timestamp(account)
        except (OSError, IOError):
            pass
        else:
            try:
                created_at = id_by_timestamp[message_id]
            except KeyError:
                pass
            else:
                timestamp_not_found = False
                if content_type == 'message/imdn+json':
                    return

                items = [n for n in messages if n['created_at'] == created_at and n['message_id'] == message_id]
                if len(items) == 1:
                    return

        if content_type == 'text/pgp-public-key':
            key = account if direction == "outgoing" else contact
            self._public_keys[key] = {'content': content, 'created_at': timestamp}
            self._save()
            return

        if content_type == 'text/pgp-private-key':
            if timestamp_not_found:
                id_by_timestamp[message_id] = timestamp
                self._save_id_by_timestamp(account, id_by_timestamp)
            return

        if not isinstance(disposition_notification, list) and disposition_notification == '':
            disposition_notification = []

        message = {'account': account,
                   'direction': direction,
                   'contact': contact,
                   'content_type': content_type,
                   'content': content,
                   'created_at': timestamp,
                   'message_id': message_id,
                   'disposition': disposition_notification,
                   'state': state,
                   'msg_timestamp': msg_timestamp,
                   # Opaque application side-band data (JSON string by
                   # convention). Mirrors the Cassandra `metadata` column so both
                   # backends replay the same shape to the clients.
                   'metadata': metadata}
        messages.append(message)

        self._save_messages(account, messages)

        if timestamp_not_found:
            id_by_timestamp[message_id] = timestamp

        self._save_id_by_timestamp(account, id_by_timestamp)

    @run_in_thread('file-io')
    def removeChat(self, account, contact):
        try:
            messages = self._load_messages(account)
        except (OSError, IOError):
            pass
        else:
            messages[:] = [message for message in messages if message['contact'] != contact]

            self._save_messages(account, messages)

    def removeMessage(self, account, message_id):
        deferred = defer.Deferred()

        @run_in_thread('file-io')
        def remove():
            try:
                id_by_timestamp = self._load_id_by_timestamp(account)
            except (OSError, IOError):
                reactor.callFromThread(deferred.callback, False)
                return
            else:
                try:
                    timestamp = id_by_timestamp[message_id]
                except KeyError:
                    reactor.callFromThread(deferred.callback, False)
                    return
                else:
                    try:
                        messages = self._load_messages(account)
                    except (OSError, IOError):
                        return
                    else:
                        item = [n for n in messages if n['created_at'] == timestamp and n['message_id'] == message_id]
                        if len(item) == 1:
                            if item[0]['content_type'] == 'application/sylk-file-transfer':
                                peer = item[0].get('contact')
                                release_transfer_files(item[0]['account'], peer, item[0]['message_id'],
                                                       peer != item[0]['account'] and self._peer_has_message(peer, item[0]['message_id']))
                            
                            session_id = location_track_session_id(item[0].get('content_type'), item[0].get('content'), item[0].get('metadata'))
                            messages.remove(item[0])
                            if session_id is not None:
                                siblings = [m for m in messages if location_track_session_id(m.get('content_type'), m.get('content'), m.get('metadata')) == session_id]
                                for m in siblings:
                                    messages.remove(m)
                                messaging_log.info('removed %d location entries for session %s of %s' % (1 + len(siblings), session_id, account))
                            self._save_messages(account, messages)
                            reactor.callFromThread(deferred.callback, True)
                            return
                        reactor.callFromThread(deferred.callback, False)
        remove()
        return deferred

    def _peer_has_message(self, contact, message_id):
        if not contact:
            return False
        try:
            messages = self._load_messages(contact)
        except (OSError, IOError, ValueError):
            return False
        return any(message.get('message_id') == message_id for message in messages)

    def removeMessages(self, account, message_ids, progress=None, every=100, should_stop=None):
        """Remove these messages of the account, without cascade or tombstone. Fires with (removed ids, transfer folders removed)."""
        deferred = defer.Deferred()
        wanted = set(message_ids)

        @run_in_thread('file-io')
        def remove():
            try:
                messages = self._load_messages(account)
            except (OSError, IOError):
                reactor.callFromThread(deferred.callback, ([], 0))
                return
            removed = []
            kept = []
            files = 0
            for message in messages:
                if message.get('message_id') in wanted:
                    if message.get('content_type') == 'application/sylk-file-transfer':
                        peer = message.get('contact')
                        files += release_transfer_files(message['account'], peer, message['message_id'],
                                               peer != message['account'] and self._peer_has_message(peer, message['message_id']))
                    removed.append(message['message_id'])
                else:
                    kept.append(message)
            if removed:
                self._save_messages(account, kept)
                try:
                    id_by_timestamp = self._load_id_by_timestamp(account)
                except (OSError, IOError):
                    pass
                else:
                    for message_id in removed:
                        id_by_timestamp.pop(message_id, None)
                    self._save_id_by_timestamp(account, id_by_timestamp)
            if progress is not None:
                progress(len(wanted), len(removed))
            reactor.callFromThread(deferred.callback, (removed, files))
        remove()
        return deferred

    def find_message(self, account, message_id, content_type=None, contact=None, direction=None):
        """
        Look up a message by id for an account. Returns a Deferred
        that fires with True when a matching row exists, False
        otherwise. When `content_type` is given, the match is also
        gated on that content_type — useful to confirm e.g. an
        application/sylk-account-delete-request message exists for
        a given client_request_id without scanning the rest of the
        history. So are `contact` and `direction`, when given.
        """
        deferred = defer.Deferred()

        @run_in_thread('file-io')
        def lookup():
            try:
                id_by_timestamp = self._load_id_by_timestamp(account)
            except (OSError, IOError):
                reactor.callFromThread(deferred.callback, False)
                return
            timestamp = id_by_timestamp.get(message_id)
            if not timestamp:
                reactor.callFromThread(deferred.callback, False)
                return
            try:
                messages = self._load_messages(account)
            except (OSError, IOError):
                reactor.callFromThread(deferred.callback, False)
                return
            for n in messages:
                if n.get('message_id') != message_id:
                    continue
                if content_type is not None and n.get('content_type') != content_type:
                    continue
                if contact is not None and (n.get('contact') or '').lower() != contact.lower():
                    continue
                if direction is not None and n.get('direction') != direction:
                    continue
                reactor.callFromThread(deferred.callback, True)
                return
            reactor.callFromThread(deferred.callback, False)
        lookup()
        return deferred


class CassandraRetryQueue(object):
    """What could not be done because Cassandra did not answer, tried again until it does.

    Kept in memory: lost when SylkServer stops. Used only in the cassandra thread, which does one
    thing at a time. A retry stops at the first failure, so an outage costs one attempt, however
    much is waiting."""

    DELAYS = (1, 5, 30, 60)  # seconds, the last one repeated
    MAX_AGE = 3600
    MAX_SIZE = 2000

    def __init__(self):
        self._items = deque()  # (what, call, given_up, since)
        self._retries = 0
        self._last_failure = None
        self._scheduled = False

    @staticmethod
    def _can_retry(error):
        return cassandra_not_connected(error) or isinstance(error, (NoHostAvailable, OperationTimedOut, RequestExecutionException, DriverException)) and not isinstance(error, InvalidRequest)

    def run(self, what, call, given_up=None):
        """Do call now, or later when Cassandra does not answer. given_up is called when it is never done."""
        try:
            call()
        except Exception as e:
            if not self._can_retry(e):
                raise
            self._last_failure = time.monotonic()
            self._wait(what, call, given_up, cassandra_error(e))
        else:
            self._flush(answers=True)

    def run_after(self, what, call):
        """As run, but never before what is already waiting."""
        self._flush()
        if self._items:
            self._wait(what, call, None, 'others wait')
        else:
            self.run(what, call)

    def flush(self, always=False):
        """Do what is waiting. Not when Cassandra failed just now, unless always."""
        if always or self._last_failure is None or time.monotonic() - self._last_failure >= 1:
            self._flush()

    def _wait(self, what, call, given_up, reason):
        if len(self._items) >= self.MAX_SIZE:
            log.error('%s: lost, %d others wait for Cassandra: %s' % (what, len(self._items), reason))
            if given_up is not None:
                given_up()
            return
        self._items.append((what, call, given_up, time.monotonic()))
        log.warning('%s: waits for Cassandra (%d waiting): %s' % (what, len(self._items), reason))
        self._schedule()

    def _flush(self, answers=False):
        """answers: Cassandra does, so the one that fails is put behind the others."""
        while self._items:
            what, call, given_up, since = item = self._items.popleft()
            age = time.monotonic() - since
            try:
                call()
            except Exception as e:
                if self._can_retry(e) and age < self.MAX_AGE:
                    if answers:
                        self._items.append(item)
                    else:
                        self._items.appendleft(item)
                    self._last_failure = time.monotonic()
                    self._schedule()
                    return
                log.error('%s: lost after %d seconds: %s' % (what, age, cassandra_error(e)))
                if given_up is not None:
                    given_up()
                if self._can_retry(e):
                    self._last_failure = time.monotonic()
                    if self._items:
                        self._schedule()
                    return
            else:
                log.info('%s: done after %d seconds (%d waiting)' % (what, age, len(self._items)))
        self._retries = 0

    def _schedule(self):
        if not self._scheduled:
            self._scheduled = True
            delay = self.DELAYS[min(self._retries, len(self.DELAYS) - 1)]
            reactor.callFromThread(reactor.callLater, delay, self._retry)

    @run_in_cassandra_thread
    def _retry(self):
        self._scheduled = False
        self._retries += 1
        self._flush()


class CassandraMessageStorage(object):
    _retry_queue = CassandraRetryQueue()

    @run_in_cassandra_thread
    def load(self):
        CassandraConnection().when_connected(partial(self._retry_queue.flush, always=True))

    _written_statements = None

    @classmethod
    def _written_prepared(cls):
        if cls._written_statements is None:
            session = connection.get_session()
            cls._written_statements = (session,
                                       session.prepare(f'SELECT created_at, WRITETIME(created_at) AS written FROM {ChatMessageIdMapping.column_family_name()} WHERE message_id = ?'),
                                       session.prepare(f'SELECT created_at, message_id, WRITETIME(content_type) AS written FROM {ChatMessage.column_family_name()} WHERE account = ? AND created_at >= ?'))
        return cls._written_statements

    @classmethod
    def _written_after(cls, account, message_id, since):
        """The rows of the account written after this message, or else since then, in the order they
        were written: a list of (created_at, message ID).

        Cassandra keeps when each row was written (microseconds, UTC). created_at does not give that
        order: it is the local time of the node that wrote the row, or of the other's, or of the
        first attempt to write it. So it only limits what is read, with a margin."""
        session, read_noted, read_written = cls._written_prepared()
        noted = None
        if message_id:
            try:
                noted = next(iter(session.execute(read_noted, (message_id,))), None)
            except InvalidRequest:
                pass
        after = None
        if noted is not None:
            start = cls._column(noted, 'created_at') - cls.ROW_TIME_MARGIN
        elif since:
            since = ISOTimestamp(since)
            if since.tzinfo is None:
                since = since.replace(tzinfo=datetime.timezone.utc)
            start = since - cls.ROW_TIME_MARGIN
            after = (int(since.timestamp() * 1000000), '')
        else:
            start = datetime.datetime.now() - datetime.timedelta(days=3)
        rows = [(cls._column(row, 'written') or 0, cls._column(row, 'message_id'), cls._column(row, 'created_at')) for row in session.execute(read_written, (account, start))]
        if noted is not None:
            # a message the account deleted since has no row: its ID was noted just after it was
            # written, maybe by the other node again. Some may be sent twice, none is missed
            after = next(((written, row_id) for written, row_id, _ in rows if row_id == message_id), ((cls._column(noted, 'written') or 0) - 5000000, ''))
        return [(created_at, row_id) for written, row_id, created_at in sorted(rows) if after is None or (written, row_id) > after]

    def __getitem__(self, key):
        deferred = defer.Deferred()

        @run_in_cassandra_thread(deferred=deferred)
        def query_messages(key, message_id, since):
            self._retry_queue.flush()
            messages = []
            order = {row: position for position, row in enumerate(self._written_after(key, message_id, since))}
            if not order:
                reactor.callFromThread(deferred.callback, messages)
                return
            start = min(created_at for created_at, _ in order)
            found = [message for message in ChatMessage.objects(ChatMessage.account == key, ChatMessage.created_at >= start).limit(None)
                     if (message.created_at, message.message_id) in order]
            found.sort(key=lambda message: order[(message.created_at, message.message_id)])

            for message in found:
                timestamp_naive = message.msg_timestamp
                try:
                    timestamp_utc = timestamp_naive.replace(tzinfo=datetime.timezone.utc)
                except AttributeError:
                    continue
                message.msg_timestamp = timestamp_utc
                messages.append(message)
            reactor.callFromThread(deferred.callback, messages)
        try:
            since = key[2]
        except IndexError:
            since = None
        query_messages(key[0], key[1], since)
        return deferred

    def get_account(self, account):
        deferred = defer.Deferred()

        @run_in_cassandra_thread(deferred=deferred)
        def query_tokens(account):
            try:
                chat_account = ChatAccount.objects(ChatAccount.account == account)[0]
            except (IndexError, InvalidRequest):
                reactor.callFromThread(deferred.callback, None)
            else:
                reactor.callFromThread(deferred.callback, chat_account)

        query_tokens(account)
        return deferred

    def wait_for_account(self, account, what):
        """get_account for a message that must not be lost: when Cassandra does not answer, the
        Deferred fires once it does. It fails with StorageError when that takes too long."""
        deferred = defer.Deferred()

        def query_account():
            try:
                chat_account = ChatAccount.objects(ChatAccount.account == account)[0]
            except (IndexError, InvalidRequest):
                chat_account = None
            reactor.callFromThread(deferred.callback, chat_account)

        def given_up():
            reactor.callFromThread(deferred.errback, StorageError('no answer about %s' % account))

        @run_in_cassandra_thread(deferred=deferred)
        def query():
            self._retry_queue.run(what, query_account, given_up)

        query()
        return deferred

    def get_account_token(self, account):
        deferred = defer.Deferred()

        @run_in_cassandra_thread(deferred=deferred)
        def query_tokens(account):
            try:
                chat_account = ChatAccount.objects(ChatAccount.account == account)[0]
            except (IndexError, InvalidRequest):
                reactor.callFromThread(deferred.callback, None)
            else:
                reactor.callFromThread(deferred.callback, chat_account.api_token)

        query_tokens(account)
        return deferred

    @run_in_cassandra_thread
    def add_account(self, account):
        timestamp = datetime.datetime.now()

        try:
            ChatAccount.create(account=account, last_login=timestamp)
        except (CQLEngineException, InvalidRequest) as e:
            log.error(f'Storing account failed: {e}')
            raise StorageError

    @run_in_cassandra_thread
    def add_account_token(self, account, token):
        try:
            chat_account = ChatAccount.objects(account=account)[0]
            chat_account.ttl(API_TOKEN_TTL).update(api_token=token)
        except IndexError:
            log.error(f'Updating API token for {account} failed')
            raise StorageError

    @run_in_cassandra_thread
    def mark_conversation_read(self, account, contact):
        self._retry_queue.flush(always=True)
        for message in ChatMessage.objects(ChatMessage.account == account).limit(None):
            if message.contact == contact:
                if message.content_type == 'application/sylk-conversation-read':
                    message.delete()
                else:
                    message.disposition.clear()
                    message.save()

    def get_public_key(self, account):
        deferred = defer.Deferred()

        @run_in_cassandra_thread(deferred=deferred)
        def query_key(account):
            # no key is None; a failed query is an error, never "no key": a client
            # told there is no key generates a new one and orphans the old messages
            try:
                public_key = PublicKey.objects(PublicKey.account == account)[0]
            except IndexError:
                reactor.callFromThread(deferred.callback, None)
            except Exception as e:
                reactor.callFromThread(deferred.errback, e)
            else:
                reactor.callFromThread(deferred.callback, public_key.public_key)

        query_key(account)
        return deferred

    # How far from the time noted for a message ID a row of it can be. The sender and the recipient
    # have a row each, written by nodes that may not see what the other noted yet, or be in other
    # time zones (26 hours at most).
    ROW_TIME_MARGIN = datetime.timedelta(hours=36)

    @classmethod
    def _find_rows_nearby(cls, account, noted):
        """The time of the rows of these messages ({message ID: time noted for it}) in the journal of
        the account, for those not at the time noted. Without the ones it does not have."""
        windows = []
        for noted_at in sorted(noted.values()):
            start, end = noted_at - cls.ROW_TIME_MARGIN, noted_at + cls.ROW_TIME_MARGIN
            if windows and start <= windows[-1][1]:
                windows[-1][1] = end
            else:
                windows.append([start, end])
        found = {}
        for start, end in windows:
            for row in ChatMessage.objects(ChatMessage.account == account, ChatMessage.created_at >= start,
                                           ChatMessage.created_at <= end).only(['created_at', 'message_id']).limit(None):
                if row.message_id in noted:
                    found[row.message_id] = row.created_at
        return found

    @classmethod
    def _find_row(cls, account, message_id):
        """The time of the row of a message in the journal of the account, None when it has none."""
        try:
            noted_at = ChatMessageIdMapping.objects(ChatMessageIdMapping.message_id == message_id)[0].created_at
        except IndexError:
            return None
        if ChatMessage.objects(ChatMessage.account == account, ChatMessage.created_at == noted_at,
                               ChatMessage.message_id == message_id).count() > 0:
            return noted_at
        return cls._find_rows_nearby(account, {message_id: noted_at}).get(message_id)

    @run_in_cassandra_thread
    def update(self, account, state, message_id):
        self._retry_queue.run_after('State %s of message %s of %s' % (state, message_id, account), partial(self._update, account, state, message_id))

    @classmethod
    def _update(cls, account, state, message_id):
        created_at = cls._find_row(account, message_id)
        if created_at is None:
            return
        else:
            try:
                message = ChatMessage.objects(ChatMessage.account == account,
                                              ChatMessage.created_at == created_at,
                                              ChatMessage.message_id == message_id)[0]
            except IndexError:
                pass
            else:
                if message.state == 'displayed':
                    return  # final
                if message.state != 'received':
                    message.state = state
                if state == 'delivered':
                    try:
                        message.disposition.remove('positive-delivery')
                    except ValueError:
                        pass
                elif state == 'displayed':
                    message.disposition.clear()
                message.save()

    @run_in_cassandra_thread
    def add(self, account, contact, direction, content, content_type, timestamp, disposition_notification, message_id, state=None, metadata=None):
        Metrics().count_message(content_type)
        try:
            msg_timestamp = datetime.datetime.fromisoformat(timestamp)
        except ValueError:
            msg_timestamp = datetime.datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%S.%f%z")
        # one timestamp for all the attempts: one that failed may still have written the row
        self._retry_queue.run('Storing message %s of %s' % (message_id, account),
                              partial(self._write, account, contact, direction, content, content_type, msg_timestamp,
                                      disposition_notification, message_id, state, metadata, datetime.datetime.now()))

    @staticmethod
    def _write(account, contact, direction, content, content_type, msg_timestamp, disposition_notification, message_id, state, metadata, timestamp):
        timestamp_not_found = True
        try:
            created_at = ChatMessageIdMapping.objects(ChatMessageIdMapping.message_id == message_id)[0]
        except IndexError:
            pass
        else:
            timestamp_not_found = False
            timestamp = created_at.created_at
            if content_type == 'message/imdn+json':
                return
            if ChatMessage.objects(ChatMessage.account == account,
                                   ChatMessage.created_at == created_at.created_at,
                                   ChatMessage.message_id == message_id).count() != 0:
                return

        if content_type == 'text/pgp-public-key':
            try:
                PublicKey.create(account=account if direction == "outgoing" else contact, public_key=content, created_at=timestamp)
                ChatMessageIdMapping.create(created_at=timestamp, message_id=message_id)
            except (CQLEngineException, InvalidRequest) as e:
                log.error(f'Storing public key failed: {e}')
                raise StorageError
            else:
                return

        if content_type == 'text/pgp-private-key':
            if timestamp_not_found:
                try:
                    ChatMessageIdMapping.create(created_at=timestamp, message_id=message_id)
                except (CQLEngineException, InvalidRequest):
                    pass
            return

        try:
            ChatMessage.create(account=account, direction=direction, contact=contact, content_type=content_type,
                               content=content, created_at=timestamp, message_id=message_id,
                               disposition=disposition_notification, state=state, msg_timestamp=msg_timestamp,
                               metadata=metadata)
            if timestamp_not_found:
                ChatMessageIdMapping.create(created_at=timestamp, message_id=message_id)
        except (CQLEngineException, InvalidRequest) as e:
            log.error(f'Storing message failed: {e}')
            raise StorageError

    @run_in_cassandra_thread
    def removeChat(self, account, contact):
        self._retry_queue.flush(always=True)
        try:
            messages = ChatMessage.objects(ChatMessage.account == account).limit(None)
        except LWTException:
            pass
        else:
            for message in messages:
                if message.contact == contact:
                    message.delete()

    def removeMessage(self, account, message_id):
        deferred = defer.Deferred()

        @run_in_cassandra_thread(deferred=deferred)
        def remove(account, message_id):
            self._retry_queue.flush(always=True)
            created_at = self._find_row(account, message_id)
            if created_at is None:
                reactor.callFromThread(deferred.callback, False)
                return
            else:
                try:
                    result = True
                    messages = ChatMessage.objects(ChatMessage.account == account,
                                                ChatMessage.created_at == created_at,
                                                # ChatMessage.message_id == message_id).if_exists().delete()
                                                ChatMessage.message_id == message_id)

                    session_id = None
                    for message in messages:
                        if message.content_type == 'application/sylk-file-transfer':
                            release_transfer_files(message.account, message.contact, message.message_id,
                                                   message.contact != message.account and self._peer_has_message(message.contact, message.message_id))

                        if session_id is None:
                            session_id = location_track_session_id(message.content_type, message.content, getattr(message, 'metadata', None))
                    
                    if not messages:
                        result = False

                    messages.if_exists().delete()

                    if session_id is not None:
                        cascaded = 0
                        try:
                            for m in ChatMessage.objects(ChatMessage.account == account).limit(None):
                                if location_track_session_id(m.content_type, m.content, getattr(m, 'metadata', None)) == session_id:
                                    m.delete()
                                    cascaded += 1
                        except Exception as e:
                            messaging_log.warning('removeMessage: location-track cascade scan failed for session %s (account %s): %s' % (session_id, account, e))
                        messaging_log.info('removed %d messages for location session %s of %s' % (cascaded, session_id, account))

                    reactor.callFromThread(deferred.callback, result)
                except LWTException:
                    reactor.callFromThread(deferred.callback, False)

        remove(account, message_id)
        return deferred

    @classmethod
    def _peer_has_message(cls, contact, message_id):
        if not contact:
            return False
        try:
            return cls._find_row(contact, message_id) is not None
        except Exception as e:
            messaging_log.warning('Cannot tell if %s still has message %s, keeping its files: %s' % (contact, message_id, e))
            return True

    BULK_CONCURRENCY = 64
    _bulk_statements = None

    @classmethod
    def _bulk_prepared(cls):
        if cls._bulk_statements is None:
            session = connection.get_session()
            ids_table = ChatMessageIdMapping.column_family_name()
            table = ChatMessage.column_family_name()
            cls._bulk_statements = (session,
                                    session.prepare(f'SELECT created_at FROM {ids_table} WHERE message_id = ?'),
                                    session.prepare(f'SELECT contact, content_type FROM {table} WHERE account = ? AND created_at = ? AND message_id = ?'),
                                    session.prepare(f'DELETE FROM {table} WHERE account = ? AND created_at = ? AND message_id = ?'))
        return cls._bulk_statements

    @staticmethod
    def _column(row, name):
        return row[name] if isinstance(row, dict) else getattr(row, name)

    def removeMessages(self, account, message_ids, progress=None, every=100, should_stop=None):
        """Remove these messages of the account, without cascade or tombstone. Fires with (removed ids, transfer folders removed)."""
        deferred = defer.Deferred()

        @run_in_cassandra_thread(deferred=deferred)
        def remove(account, message_ids):
            self._retry_queue.flush(always=True)
            removed = []
            files = 0
            try:
                session, lookup, read, delete = self._bulk_prepared()
            except Exception as e:
                messaging_log.warning('removeMessages: cannot prepare statements: %s' % e)
                reactor.callFromThread(deferred.callback, (removed, files))
                return

            def run(statement, parameters):
                return execute_concurrent_with_args(session, statement, parameters, concurrency=self.BULK_CONCURRENCY, raise_on_first_error=False)

            step = max(int(every or 100), 1)
            for start in range(0, len(message_ids), step):
                if should_stop is not None and should_stop():
                    messaging_log.info('removeMessages: stopped for %s after %d of %d' % (account, start, len(message_ids)))
                    break
                chunk = message_ids[start:start + step]
                keys = []
                for message_id, (ok, result) in zip(chunk, run(lookup, [(message_id,) for message_id in chunk])):
                    if not ok:
                        messaging_log.warning('removeMessages: lookup of %s for %s failed: %s' % (message_id, account, result))
                        continue
                    rows = list(result)
                    if rows:
                        keys.append((message_id, self._column(rows[0], 'created_at')))
                present = []

                def read_rows(keys):
                    missing = {}
                    for (message_id, created_at), (ok, result) in zip(keys, run(read, [(account, created_at, message_id) for message_id, created_at in keys])):
                        if not ok:
                            messaging_log.warning('removeMessages: reading %s for %s failed: %s' % (message_id, account, result))
                            continue
                        rows = list(result)
                        if rows:
                            present.append((message_id, created_at, self._column(rows[0], 'contact'), self._column(rows[0], 'content_type')))
                        else:
                            missing[message_id] = created_at
                    return missing

                missing = read_rows(keys)
                if missing:
                    read_rows(list(self._find_rows_nearby(account, missing).items()))
                for (message_id, created_at, contact, content_type), (ok, result) in zip(present, run(delete, [(account, created_at, message_id) for message_id, created_at, _, _ in present])):
                    if not ok:
                        messaging_log.warning('removeMessages: removing %s for %s failed: %s' % (message_id, account, result))
                        continue
                    removed.append(message_id)
                    if content_type == 'application/sylk-file-transfer':
                        files += release_transfer_files(account, contact, message_id,
                                                        contact != account and self._peer_has_message(contact, message_id))
                if progress is not None:
                    progress(min(start + len(chunk), len(message_ids)), len(removed))
            reactor.callFromThread(deferred.callback, (removed, files))

        remove(account, list(message_ids))
        return deferred

    def find_message(self, account, message_id, content_type=None, contact=None, direction=None):
        """
        Cassandra-side mirror of FileMessageStorage.find_message.
        Returns a Deferred firing True when a row matching account
        + message_id (+ optional content_type, contact and direction) exists.
        """
        deferred = defer.Deferred()

        @run_in_cassandra_thread(deferred=deferred)
        def lookup(account, message_id, content_type):
            created_at = self._find_row(account, message_id)
            if created_at is None:
                reactor.callFromThread(deferred.callback, False)
                return
            try:
                msgs = ChatMessage.objects(
                    ChatMessage.account == account,
                    ChatMessage.created_at == created_at,
                    ChatMessage.message_id == message_id)
                for m in msgs:
                    if content_type is not None and m.content_type != content_type:
                        continue
                    if contact is not None and (m.contact or '').lower() != contact.lower():
                        continue
                    if direction is not None and m.direction != direction:
                        continue
                    reactor.callFromThread(deferred.callback, True)
                    return
                reactor.callFromThread(deferred.callback, False)
            except Exception:
                reactor.callFromThread(deferred.callback, False)

        lookup(account, message_id, content_type)
        return deferred


class TokenStorage(object, metaclass=Singleton):
    def __new__(self):
        if CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points:
            return CassandraTokenStorage()
        else:
            return FileTokenStorage()


class MessageStorage(object, metaclass=Singleton):
    def __new__(self):
        if CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points:
            log.info(f"Using cassandra backend for message storage: {CassandraConfig.cluster_contact_points}")
            return CassandraMessageStorage()
        else:
            storage_path = os.path.join(FileStorageConfig.storage_dir, 'conversations')
            log.info(f"Using file backend for message storage: {storage_path}")
            return FileMessageStorage()
