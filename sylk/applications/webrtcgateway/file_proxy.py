
"""Relaying a file transfer stored on another node of the SIP Thor network.

A download that lands on a node without the file is answered from a node that
has it (see file_locations.py and docs/MULTI-NODE-FILE-TRANSFERS.md): the
request is repeated to the internal endpoint of that node and its answer is
streamed back as it arrives, with flow control, as files run to hundreds of MB.
Range requests pass through, so an interrupted download still resumes.

The nodes connect to each other by IP on [WebServer] local_port, and only
answer the live nodes of the SIP Thor network. With filetransfer_proxy_verify_tls
enabled, the certificate of the other node is also verified against
[WebServer] hostname, the name all nodes share.
"""

import json
import os
import urllib.parse

from email.utils import parsedate_to_datetime

from twisted.internet import defer, reactor
from twisted.internet.protocol import Protocol
from twisted.internet.ssl import CertificateOptions, optionsForClientTLS
from twisted.web.client import Agent, HTTPConnectionPool, ResponseDone, readBody
from twisted.web.http_headers import Headers
from twisted.web.iweb import IPolicyForHTTPS
from werkzeug.exceptions import NotFound
from zope.interface import implementer

from sylk.configuration import WebServerConfig

from .configuration import GeneralConfig
from .logger import file_transfers_log

__all__ = 'INTERNAL_PATH', 'proxy_download', 'fetch_transfer', 'remove_remote', 'cancel_remote', 'fetch_json'


INTERNAL_PATH = '/webrtcgateway/internal/filetransfer'
INTERNAL_CANCEL_PATH = '/webrtcgateway/internal/cancel'

CONNECT_TIMEOUT = 5

FORWARDED_REQUEST_HEADERS = ('Range', 'If-Range')
FORWARDED_RESPONSE_HEADERS = ('Content-Type', 'Content-Length', 'Content-Range', 'Accept-Ranges',
                              'Content-Disposition', 'Last-Modified', 'ETag')

# The answers of a node that has the file. Anything else -- 404 above all --
# means asking the next node.
RELAYED_CODES = (200, 206, 304, 416)


@implementer(IPolicyForHTTPS)
class NodeTLSPolicy(object):
    """TLS to a node reached by IP, verified against the name in its certificate."""

    def creatorForNetloc(self, hostname, port):
        if GeneralConfig.filetransfer_proxy_verify_tls and WebServerConfig.hostname:
            return optionsForClientTLS(hostname=WebServerConfig.hostname)
        return CertificateOptions(verify=False)


_agent = None


def agent():
    global _agent
    if _agent is None:
        _agent = Agent(reactor, contextFactory=NodeTLSPolicy(), connectTimeout=CONNECT_TIMEOUT, pool=HTTPConnectionPool(reactor))
    return _agent


def node_url(node, path):
    scheme = 'https' if WebServerConfig.certificate or WebServerConfig.certificate_letsencrypt_dir else 'http'
    host = f'[{node}]' if ':' in node else node
    return f'{scheme}://{host}:{WebServerConfig.local_port}{urllib.parse.quote(path)}'


def internal_url(node, folder, filename=None):
    return node_url(node, f'{INTERNAL_PATH}/{folder}/{filename}' if filename else f'{INTERNAL_PATH}/{folder}')


class _Discard(Protocol):
    def dataReceived(self, data):
        pass


class _BodyRelay(Protocol):
    """Streams the body of a node's answer into the client's request, pausing the node while the client is slow."""

    def __init__(self, request, done, node, log_path):
        self.request = request
        self.done = done
        self.node = node
        self.log_path = log_path
        self.client_gone = False

    def connectionMade(self):
        self.request.registerProducer(self.transport, True)
        self.request.notifyFinish().addErrback(self._client_gone)

    def dataReceived(self, data):
        if not self.client_gone:
            self.request.write(data)

    def connectionLost(self, reason):
        if not self.client_gone:
            try:
                self.request.unregisterProducer()
            except Exception:
                pass
            if not reason.check(ResponseDone):
                # the status and the length are sent already: cut the client off, so it does not take a truncated file as complete
                file_transfers_log.warning(f'Relay of {self.log_path} from node {self.node} broke off: {reason.getErrorMessage()}')
                transport = getattr(self.request, 'transport', None)
                if transport is not None:
                    transport.abortConnection()
        if not self.done.called:
            self.done.callback(None)

    def _client_gone(self, failure):
        self.client_gone = True
        self.transport.stopProducing()


def proxy_download(request, nodes, folder, filename, log_path):
    """Answer the request with the file from the first of nodes that has it.

    Returns a Deferred firing when the answer is complete, for Klein to wait
    on, or failing with NotFound when no node has the file.
    """
    method = request.method.upper()
    headers = Headers()
    for name in FORWARDED_REQUEST_HEADERS:
        values = request.requestHeaders.getRawHeaders(name)
        if values:
            headers.setRawHeaders(name, values)
    done = defer.Deferred()
    remaining = list(nodes)

    def ask_next():
        if not remaining:
            file_transfers_log.warning(f'Download failed, {log_path} is on none of the nodes {", ".join(nodes)}')
            done.errback(NotFound())
            return
        node = remaining.pop(0)
        url = internal_url(node, folder, filename)
        deferred = agent().request(method, url.encode(), headers)
        deferred.addCallbacks(answered, failed, callbackArgs=(node,), errbackArgs=(node,))

    def failed(failure, node):
        file_transfers_log.warning(f'Could not ask node {node} for {log_path}: {failure.getErrorMessage()}')
        ask_next()

    def answered(response, node):
        if response.code not in RELAYED_CODES:
            file_transfers_log.debug(f'Node {node} answered {response.code} for {log_path}')
            response.deliverBody(_Discard())
            ask_next()
            return
        request.setResponseCode(response.code)
        for name in FORWARDED_RESPONSE_HEADERS:
            values = response.headers.getRawHeaders(name)
            if values:
                request.responseHeaders.setRawHeaders(name, values)
        file_transfers_log.info(f'Web file download {log_path} relayed from node {node} ({response.code})')
        response.deliverBody(_BodyRelay(request, done, node, log_path))

    ask_next()
    return done


def fetch_json(node, path, timeout=5):
    """Deferred firing with the JSON a node answers to GET path, failing on an
    error answer or after timeout seconds."""
    def answered(response):
        if response.code != 200:
            response.deliverBody(_Discard())
            raise RuntimeError(f'answered {response.code}')
        return readBody(response).addCallback(lambda body: json.loads(body.decode('utf-8')))

    deferred = agent().request(b'GET', node_url(node, path).encode())
    deferred.addCallback(answered)
    deferred.addTimeout(timeout, reactor)
    return deferred


def remove_remote(node, folder):
    """Ask node to remove its copy of the transfer folder. Best effort: a copy left behind expires there."""
    def answered(response):
        response.deliverBody(_Discard())
        if response.code == 200:
            file_transfers_log.info(f'Node {node} removed transfer files {folder}')
        elif response.code != 404:
            file_transfers_log.warning(f'Node {node} answered {response.code} to removing transfer files {folder}')

    def failed(failure):
        file_transfers_log.warning(f'Could not ask node {node} to remove transfer files {folder}: {failure.getErrorMessage()}')

    deferred = agent().request(b'DELETE', internal_url(node, folder).encode())
    deferred.addCallbacks(answered, failed)
    return deferred


def cancel_remote(nodes, transfer_id):
    """Ask nodes to cancel the upload of transfer_id. Deferred firing with the node that had it, or None."""
    def answered(response, node):
        response.deliverBody(_Discard())
        return node if response.code == 200 else None

    def failed(failure, node):
        file_transfers_log.warning(f'Could not ask node {node} to cancel upload {transfer_id}: {failure.getErrorMessage()}')
        return None

    requests = []
    for node in nodes:
        deferred = agent().request(b'POST', node_url(node, f'{INTERNAL_CANCEL_PATH}/{transfer_id}').encode())
        deferred.addCallbacks(answered, failed, callbackArgs=(node,), errbackArgs=(node,))
        requests.append(deferred)
    deferred = defer.DeferredList(requests, consumeErrors=True)
    deferred.addCallback(lambda results: next((node for ok, node in results if ok and node), None))
    return deferred


class _FileWriter(Protocol):
    """Writes the body of a node's answer to path, through path.part, firing done with True once
    complete. The file keeps the modification time of the original, which its expiry counts from."""

    def __init__(self, path, done, mtime=None):
        self.path = path
        self.mtime = mtime
        self.partial = path + '.part'
        self.done = done
        self.file = open(self.partial, 'wb')

    def dataReceived(self, data):
        self.file.write(data)

    def connectionLost(self, reason):
        self.file.close()
        complete = reason.check(ResponseDone) is not None
        try:
            if complete:
                os.replace(self.partial, self.path)
                if self.mtime is not None:
                    os.utime(self.path, (self.mtime, self.mtime))
            else:
                os.unlink(self.partial)
        except OSError as e:
            file_transfers_log.warning(f'Could not store {self.path}: {e}')
            complete = False
        self.done.callback(complete)


def fetch_file(node, folder, filename, path):
    """Copy folder/filename from node to path. Deferred firing with True when done."""
    def answered(response):
        if response.code != 200:
            response.deliverBody(_Discard())
            return False
        done = defer.Deferred()
        try:
            mtime = parsedate_to_datetime(response.headers.getRawHeaders('Last-Modified')[0]).timestamp()
        except (TypeError, IndexError, ValueError):
            mtime = None
        try:
            writer = _FileWriter(path, done, mtime)
        except OSError as e:
            file_transfers_log.warning(f'Could not store {path}: {e}')
            response.deliverBody(_Discard())
            return False
        response.deliverBody(writer)
        return done

    def failed(failure):
        file_transfers_log.warning(f'Could not fetch {folder}/{filename} from node {node}: {failure.getErrorMessage()}')
        return False

    deferred = agent().request(b'GET', internal_url(node, folder, filename).encode())
    deferred.addCallbacks(answered, failed)
    return deferred


@defer.inlineCallbacks
def fetch_transfer(nodes, folder, filename, directory):
    """Copy a transfer -- its file and its meta- sidecar -- from the first of nodes
    that has it into directory. Deferred firing with that node, or None."""
    os.makedirs(directory, exist_ok=True)
    for node in nodes:
        fetched = yield fetch_file(node, folder, filename, os.path.join(directory, filename))
        if not fetched:
            continue
        meta = 'meta-' + filename
        if not (yield fetch_file(node, folder, meta, os.path.join(directory, meta))):
            file_transfers_log.warning(f'Node {node} has no {meta} for {folder}')
        file_transfers_log.info(f'Copied transfer {folder}/{filename} from node {node}')
        return node
    return None
