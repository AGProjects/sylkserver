
"""Which nodes of a SIP Thor network hold the files of a file transfer.

A file transfer is stored on the webrtcgateway node that received it. With
several nodes, the one asked for the file is not necessarily that one, so each
node records itself in the file_transfer_locations Cassandra table as holding
the transfers it stores (see docs/MULTI-NODE-FILE-TRANSFERS.md):

- when an upload (HTTP or MSRP) is stored here: :meth:`FileLocations.stored`
- reconcile: every transfer folder found on disk that this node has not
  claimed since it started, at startup and after each housekeeper run:
  :meth:`FileLocations.reconcile`. That backfills the transfers stored before
  the table existed, and picks up files copied in from a backup and an IP
  change of the node.

A download of a transfer not on this node's disk asks :meth:`FileLocations.holders`
which live nodes have it, and is relayed from one of them (see file_proxy.py).

Removing a transfer:

- :meth:`FileLocations.release` -- the transfer is deleted (its message, an
  admin action): the live nodes holding it remove their copy and the location
  rows go. A copy on a node that is down stays there until it expires.
- :meth:`FileLocations.dropped` -- this node removed its own copy (the
  housekeeper, an admin cleanup): it takes itself off the row.

A node is known by [SIP] local_ip, the address it has in the SIP Thor network.
Only active with SIP Thor enabled and the Cassandra backend.
"""

import datetime
import json
import os
import threading
import time

from application.python.types import Singleton
from twisted.internet import defer, reactor

from sylk.configuration import SIPConfig, ThorNodeConfig

from .configuration import CassandraConfig, GeneralConfig
from .errors import StorageError
from .logger import file_transfers_log
from .storage import CASSANDRA_MODULES_AVAILABLE, cassandra_error, run_in_cassandra_thread

__all__ = 'FileLocations',


META_PREFIX = 'meta-'

# The transfers a reconcile writes to Cassandra at a time. The next chunk is
# only queued once this one is written, so message storage lookups queued in
# the cassandra thread meanwhile wait for one chunk at most.
RECONCILE_CHUNK = 200
RECONCILE_CHUNK_TIMEOUT = 60

# A location row outlives its file by this much: the housekeeper removes a file
# at the latest 2 * filetransfer_expire_days after it was last modified.
TTL_MARGIN = 86400

# How long the per-node usage read from the location table is reused.
USAGE_CACHE_TTL = 120


class FileLocations(object, metaclass=Singleton):
    def __init__(self):
        self._claimed = set()   # the folders this node has written its location for since it started
        self._usage = (0, None)  # (time, result) of the last usage() scan

    @property
    def enabled(self):
        return bool(ThorNodeConfig.enabled and CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points)

    @property
    def node(self):
        return SIPConfig.local_ip.normalized

    def live_nodes(self):
        """The IPs of the webrtc_gateway nodes now in the SIP Thor network, this one included."""
        if not ThorNodeConfig.enabled:
            return set()
        from sylk.interfaces.sipthor import ConferenceNode
        network = getattr(ConferenceNode(), 'networks', {}).get('webrtc_gateway')
        if network is None:
            return set()
        for attempt in range(3):
            try:
                # also read from other threads, while the reactor thread may be updating it
                nodes = list(network.nodes)
            except RuntimeError:
                continue
            return {node.decode() if isinstance(node, bytes) else node for node in nodes}
        return set()

    def usage(self):
        """Deferred firing with {node: {'transfers', 'bytes', 'live'}} from the
        location table: the transfers each node holds a copy of. Every live
        node is listed, with zero transfers when the table names it nowhere.
        A full table scan, cached for USAGE_CACHE_TTL seconds."""
        ts, cached = self._usage
        if cached is not None and time.time() - ts < USAGE_CACHE_TTL:
            return defer.succeed(self._mark_live(cached))
        deferred = defer.Deferred()

        @run_in_cassandra_thread(deferred=deferred)
        def scan():
            from .models.storage.cassandra import FileTransferLocation
            usage = {}
            for row in FileTransferLocation.objects.all().only(['nodes', 'size']).limit(None):
                for node in row.nodes or ():
                    entry = usage.setdefault(node, {'transfers': 0, 'bytes': 0})
                    entry['transfers'] += 1
                    entry['bytes'] += row.size or 0
            reactor.callFromThread(deferred.callback, usage)

        def cache(usage):
            self._usage = (time.time(), usage)
            return self._mark_live(usage)

        scan()
        deferred.addCallback(cache)
        return deferred

    def _mark_live(self, usage):
        live = self.live_nodes()
        result = {node: dict(entry, live=node in live) for node, entry in usage.items()}
        for node in live - set(usage):
            result[node] = {'transfers': 0, 'bytes': 0, 'live': True}
        return result

    def find(self, transfer_id, folders):
        """The location row of the transfer in one of folders (relative), or None.
        Synchronous: call it in the cassandra thread."""
        if not self.enabled:
            return None
        from .models.storage.cassandra import FileTransferLocation
        try:
            for row in FileTransferLocation.objects(transfer_id=transfer_id):
                if row.folder in folders and row.nodes:
                    return row
        except Exception as e:
            file_transfers_log.warning(f'[locations] Could not look up transfer {transfer_id}: {cassandra_error(e)}')
        return None

    def locate(self, transfer_id, folders):
        """Deferred firing with (folder, filename, live nodes other than this one, all its nodes)
        of the transfer in one of folders (relative), or None without a location row."""
        deferred = defer.Deferred()

        @run_in_cassandra_thread(deferred=deferred)
        def lookup():
            row = self.find(transfer_id, folders)
            result = None if row is None else (row.folder, row.filename, set(row.nodes))
            reactor.callFromThread(deferred.callback, result)

        def live(result):
            if result is None:
                return None
            folder, filename, nodes = result
            return folder, filename, sorted(nodes & (self.live_nodes() - {self.node})), nodes

        lookup()
        deferred.addCallback(live)
        return deferred

    def claim_folder(self, folder):
        """A transfer was copied to folder (relative) on this node: add this node to its row."""
        if not self.enabled:
            return
        entry = self._entry(GeneralConfig.file_transfer_dir.normalized, folder)
        if entry is not None:
            self._claim([entry])

    def release(self, transfer_id, folders):
        """The transfer in any of folders (relative) is deleted: ask the live nodes
        holding it to remove it and delete its location rows. Synchronous: call
        it in the cassandra thread. Returns the folders it was known in."""
        if not self.enabled:
            return set()
        from .file_proxy import remove_remote
        from .models.storage.cassandra import FileTransferLocation
        released = set()
        others = self.live_nodes() - {self.node}
        try:
            for row in FileTransferLocation.objects(transfer_id=transfer_id):
                if row.folder not in folders:
                    continue
                for node in sorted(set(row.nodes or ()) - {self.node}):
                    if node in others:
                        reactor.callFromThread(remove_remote, node, row.folder)
                    else:
                        file_transfers_log.info(f'[locations] Transfer {row.folder} stays on unreachable node {node} until it expires there')
                FileTransferLocation.objects(transfer_id=transfer_id, folder=row.folder).delete()
                self._claimed.discard(row.folder)
                released.add(row.folder)
        except Exception as e:
            file_transfers_log.warning(f'[locations] Could not release transfer {transfer_id}: {cassandra_error(e)}')
        return released

    def forget_claim(self, folder):
        """This node removed folder for the node that deleted its location row."""
        self._claimed.discard(folder)

    def dropped(self, folders):
        """This node removed these transfer folders (relative) from its disk."""
        if not self.enabled or not folders:
            return
        for folder in folders:
            self._claimed.discard(folder)
        self._drop(list(folders))

    @run_in_cassandra_thread
    def _drop(self, folders):
        from .models.storage.cassandra import FileTransferLocation
        node = self.node
        try:
            for folder in folders:
                FileTransferLocation.objects(transfer_id=os.path.basename(folder), folder=folder).update(nodes__remove={node})
        except Exception as e:
            file_transfers_log.warning(f'[locations] Could not remove node {node} from transfer locations: {cassandra_error(e)}')

    def holders(self, transfer_id, folder):
        """Deferred firing with (nodes, stored_on): the live nodes other than this
        one to ask for the transfer in folder, and the nodes its location row
        names, or None when it has no row. Without a row -- a transfer not
        reconciled yet -- or with Cassandra unavailable, that is every other live
        node."""
        deferred = defer.Deferred()

        @run_in_cassandra_thread(deferred=deferred)
        def lookup():
            from .models.storage.cassandra import FileTransferLocation
            stored_on = None
            for row in FileTransferLocation.objects(transfer_id=transfer_id, folder=folder):
                stored_on = set(row.nodes or ())
            reactor.callFromThread(deferred.callback, stored_on)

        def storage_failed(failure):
            failure.trap(StorageError)
            file_transfers_log.warning(f'[locations] Could not look up the location of {folder}, asking every node')
            return None

        def live(stored_on):
            others = self.live_nodes() - {self.node}
            if stored_on is None:
                return sorted(others), None
            return sorted(stored_on & others), stored_on

        lookup()
        deferred.addErrback(storage_failed)
        deferred.addCallback(live)
        return deferred

    @staticmethod
    def _ttl(mtime):
        return int(mtime + 2 * 86400 * GeneralConfig.filetransfer_expire_days + TTL_MARGIN - time.time())

    def stored(self, metadata):
        """A transfer (a sylkrtc.TransferredFile) was stored on this node."""
        if not self.enabled:
            return
        root = GeneralConfig.file_transfer_dir.normalized
        try:
            mtime = os.stat(os.path.join(metadata.path, metadata.filename)).st_mtime
        except OSError:
            mtime = time.time()
        # plain str and int: the driver writes a value of any other type into
        # the CQL unquoted (FileSelector's hash, sha-1:..., became a subtraction)
        def text(value):
            return None if value is None else str(value)
        entry = dict(transfer_id=str(metadata.transfer_id),
                     folder=os.path.relpath(metadata.path, root),
                     filename=str(metadata.filename),
                     sender=text(metadata.sender.uri),
                     receiver=text(metadata.receiver.uri),
                     size=None if metadata.filesize is None else int(metadata.filesize),
                     content_type=text(metadata.filetype),
                     hash=text(metadata.hash),
                     mtime=mtime)
        self._claim([entry])

    def reconcile(self):
        """Claim the transfers on this node's disk not claimed yet. Blocks: run it in the file-io thread."""
        if not self.enabled:
            return
        root = GeneralConfig.file_transfer_dir.normalized
        claimed = 0
        chunk = []
        for folder in self._transfer_folders(root):
            if folder in self._claimed:
                continue
            entry = self._entry(root, folder)
            if entry is None:
                continue
            chunk.append(entry)
            if len(chunk) >= RECONCILE_CHUNK:
                if not self._claim_and_wait(chunk):
                    return
                claimed += len(chunk)
                chunk = []
        if chunk:
            if not self._claim_and_wait(chunk):
                return
            claimed += len(chunk)
        if claimed:
            file_transfers_log.info(f'[locations] Claimed {claimed} transfers stored on node {self.node}')

    def _claim_and_wait(self, entries):
        done = threading.Event()
        self._claim(entries, done)
        if not done.wait(RECONCILE_CHUNK_TIMEOUT):
            file_transfers_log.warning(f'[locations] Cassandra did not write the transfer locations within {RECONCILE_CHUNK_TIMEOUT}s, reconcile stopped, it resumes after the next housekeeper run')
            return False
        return True

    @run_in_cassandra_thread
    def _claim(self, entries, done=None):
        from .models.storage.cassandra import FileTransferLocation
        node = self.node
        try:
            for entry in entries:
                ttl = self._ttl(entry['mtime'])
                if ttl <= 0:
                    continue    # the housekeeper is about to remove it
                values = dict(filename=entry['filename'],
                              sender=entry['sender'],
                              receiver=entry['receiver'],
                              content_type=entry['content_type'],
                              hash=entry['hash'])
                values = {name: str(value) for name, value in values.items() if value is not None}
                if entry['size'] is not None:
                    values['size'] = int(entry['size'])
                values['created_at'] = datetime.datetime.fromtimestamp(entry['mtime'], datetime.timezone.utc)
                FileTransferLocation.objects(transfer_id=entry['transfer_id'], folder=entry['folder']).ttl(ttl).update(nodes__add={node}, **values)
                self._claimed.add(entry['folder'])
        except Exception as e:
            # the rest is claimed by the next reconcile
            file_transfers_log.warning(f'[locations] Could not write transfer locations: {cassandra_error(e)}')
        finally:
            if done is not None:
                done.set()

    @staticmethod
    def _transfer_folders(root):
        """The transfer folders under root, as <H[0]>/<top>/<sub>/<transfer_id>."""
        def subdirs(path):
            try:
                with os.scandir(path) as entries:
                    return [entry.name for entry in entries if entry.is_dir(follow_symlinks=False)]
            except OSError:
                return []
        for prefix in subdirs(root):
            for top in subdirs(os.path.join(root, prefix)):
                for sub in subdirs(os.path.join(root, prefix, top)):
                    for transfer_id in subdirs(os.path.join(root, prefix, top, sub)):
                        yield os.path.join(prefix, top, sub, transfer_id)

    @staticmethod
    def _entry(root, folder):
        """The location of the transfer in folder, from its file and its meta- sidecar; None without a file."""
        path = os.path.join(root, folder)
        try:
            with os.scandir(path) as entries:
                files = {entry.name: entry.stat() for entry in entries if entry.is_file(follow_symlinks=False)}
        except OSError:
            return None
        data_files = [name for name in files if not name.startswith(META_PREFIX)]
        if not data_files:
            return None
        # the file that has a sidecar, else the largest one
        filename = next((name for name in data_files if META_PREFIX + name in files), None)
        filename = filename or max(data_files, key=lambda name: files[name].st_size)
        metadata = {}
        if META_PREFIX + filename in files:
            try:
                with open(os.path.join(path, META_PREFIX + filename)) as meta_file:
                    metadata = json.load(meta_file)
            except (OSError, ValueError):
                metadata = {}
            if not isinstance(metadata, dict):
                metadata = {}

        def uri(identity):
            return identity.get('uri') if isinstance(identity, dict) else None

        return dict(transfer_id=os.path.basename(folder),
                    folder=folder,
                    filename=filename,
                    sender=uri(metadata.get('sender')),
                    receiver=uri(metadata.get('receiver')),
                    size=files[filename].st_size,
                    content_type=metadata.get('filetype'),
                    hash=metadata.get('hash'),
                    mtime=files[filename].st_mtime)
