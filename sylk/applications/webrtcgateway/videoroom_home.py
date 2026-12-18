
"""Video rooms on their home node of the SIP Thor network."""

import json
import uuid

from application.python.types import Singleton
from autobahn.twisted.websocket import WebSocketClientFactory, WebSocketClientProtocol, connectWS
from sipsimple.core import SIPURI
from twisted.internet import reactor
from twisted.internet.task import LoopingCall

from sylk import __version__ as sylk_version
from sylk.configuration import SIPConfig, ThorNodeConfig, WebServerConfig

from .logger import log
from .models import sylkrtc

__all__ = 'VideoroomHomes', 'VideoroomRelay'


CONNECT_TIMEOUT = 10

# How often the rooms hosted here are checked against their home node. A room
# found on another node's home twice in a row is ended here, and its clients,
# rejoining, are relayed to its home: two checks, so that the moment the SIP
# Thor nodes do not agree yet on a membership change ends nothing.
PLACEMENT_CHECK_INTERVAL = 30

# An upstream whose last room session ended is closed after this many seconds,
# so the last events of the room (feeds detaching) still reach the client and a
# quick rejoin reuses it.
IDLE_CLOSE_DELAY = 10


class VideoroomHomes(object, metaclass=Singleton):
    """Which node a video room lives on."""

    def __init__(self):
        self._misplaced = {}    # room uri -> its home node, found at the last check
        self._checker = None

    def start(self):
        if self.enabled:
            reactor.callFromThread(self._start_checker)

    def stop(self):
        reactor.callFromThread(self._stop_checker)

    def _start_checker(self):
        if self._checker is None:
            self._checker = LoopingCall(self._check_rooms)
            self._checker.start(PLACEMENT_CHECK_INTERVAL, now=False)

    def _stop_checker(self):
        if self._checker is not None and self._checker.running:
            self._checker.stop()
        self._checker = None

    def _check_rooms(self):
        from .factory import SylkWebSocketServerFactory
        misplaced = {}
        for room in list(SylkWebSocketServerFactory.videorooms):
            home = self.home_of(room.uri, warn=False)
            if home is not None:
                misplaced[room.uri] = home
        for uri, home in misplaced.items():
            if self._misplaced.get(uri) != home:
                log.info(f'[videoroom-home] Room {uri} is hosted here, but its home is now node {home}')
                continue
            room = next((room for room in list(SylkWebSocketServerFactory.videorooms) if room.uri == uri), None)
            if room is None:
                continue
            sessions = [session for session in list(room._sessions) if getattr(session, 'type', None) == 'publisher' and getattr(session, 'owner', None) is not None]
            log.warning(f'[videoroom-home] Room {uri} lives on node {home} now: ending its {len(sessions)} session(s) here, its clients rejoin there')
            for session in sessions:
                session.owner.evict_videoroom_session(session, 'room moved')
        self._misplaced = misplaced

    @property
    def enabled(self):
        return bool(ThorNodeConfig.enabled)

    @property
    def node(self):
        return SIPConfig.local_ip.normalized

    @staticmethod
    def conference_key(room_uri):
        """The room's conference AoR: the address its SIP chat legs go to (see
        VideoroomChatHandler.start), as SIP Thor and OpenSIPS hash it."""
        uri = SIPURI.parse('sip:{}'.format(room_uri))
        uri.host = uri.host.replace(b'videoconference', b'conference', 1)
        return '{}@{}'.format(uri.user.decode(), uri.host.decode())

    def live_nodes(self):
        """The IPs of the webrtc_gateway nodes now in the SIP Thor network, this one included."""
        if not self.enabled:
            return {self.node}
        from sylk.interfaces.sipthor import ConferenceNode
        network = getattr(ConferenceNode(), 'networks', {}).get('webrtc_gateway')
        nodes = {item.decode() if isinstance(item, bytes) else item for item in list(network.nodes)} if network is not None else set()
        return nodes | {self.node}

    def home_or_self(self, room_uri):
        return self.home_of(room_uri, warn=False) or self.node

    def relaying_node(self, peer):
        """The IP of the SIP Thor node a WebSocket peer ('tcp4:ip:port') is, when it is
        another webrtc_gateway node: a connection relaying its clients' video rooms."""
        if not self.enabled or not peer:
            return None
        ip = peer.rsplit(':', 1)[0].partition(':')[2].strip('[]')
        if not ip or ip == self.node:
            return None
        from sylk.interfaces.sipthor import ConferenceNode
        network = getattr(ConferenceNode(), 'networks', {}).get('webrtc_gateway')
        if network is None:
            return None
        nodes = {item.decode() if isinstance(item, bytes) else item for item in list(network.nodes)}
        return ip if ip in nodes else None

    def home_of(self, room_uri, warn=True):
        """The IP of the node the room lives on, or None when that is this node or cannot be told."""
        if not self.enabled or not room_uri:
            return None
        from sylk.interfaces.sipthor import ConferenceNode
        thor = ConferenceNode()
        try:
            key = self.conference_key(room_uri)
        except Exception as e:
            log.warning(f'[videoroom-home] Cannot tell the conference of room {room_uri}: {e}')
            return None
        node = thor.lookup_node('conference_server', key)
        if node is None or node == self.node:
            return None
        network = getattr(thor, 'networks', {}).get('webrtc_gateway')
        live = {item.decode() if isinstance(item, bytes) else item for item in list(network.nodes)} if network is not None else set()
        if node not in live:
            if not warn:
                return None
            log.warning(f'[videoroom-home] Room {room_uri} maps to conference_server node {node}, which does not run webrtc_gateway: kept here, its WebRTC participants on other nodes will not meet')
            return None
        return node


class _UpstreamProtocol(WebSocketClientProtocol):
    def onOpen(self):
        self.factory.upstream.opened(self)

    def onMessage(self, payload, is_binary):
        if not is_binary:
            self.factory.upstream.received(payload)

    def onClose(self, was_clean, code, reason):
        self.factory.upstream.closed(reason or 'closed with code {}'.format(code))


class _UpstreamFactory(WebSocketClientFactory):
    protocol = _UpstreamProtocol

    def clientConnectionFailed(self, connector, reason):
        self.upstream.closed(reason.getErrorMessage())


class Upstream(object):
    """The sylkrtc connection to a home node, on behalf of one client connection."""

    def __init__(self, relay, node):
        self.relay = relay
        self.node = node
        self.protocol = None
        self.buffer = []            # messages sent before the connection is open
        self.accounts = set()       # accounts added on the home node
        self.transactions = set()   # transactions of our own requests (account-add)
        self.sessions = set()       # room sessions (not feeds) relayed through it
        self.is_closed = False
        self._idle_timer = None
        scheme = 'wss' if WebServerConfig.certificate or WebServerConfig.certificate_letsencrypt_dir else 'ws'
        host = '[{}]'.format(node) if ':' in node else node
        url = '{}://{}:{}/webrtcgateway/ws'.format(scheme, host, WebServerConfig.local_port)
        from .protocol import SYLK_WS_PROTOCOL  # here: protocol imports handler, which imports this module
        headers = getattr(relay.handler.protocol, 'http_headers', None) or {}
        self.factory = _UpstreamFactory(url, protocols=[SYLK_WS_PROTOCOL], origin=headers.get('origin'),
                                        useragent='SylkServer/{} relay'.format(sylk_version))
        self.factory.upstream = self
        context = None
        if scheme == 'wss':
            from .file_proxy import NodeTLSPolicy
            context = NodeTLSPolicy().creatorForNetloc(node.encode(), WebServerConfig.local_port)
        self.connector = connectWS(self.factory, contextFactory=context, timeout=CONNECT_TIMEOUT)

    # sending

    def send(self, message):
        if self.is_closed:
            return
        self.cancel_idle()
        if self.protocol is None:
            self.buffer.append(message)
        else:
            self.protocol.sendMessage(json.dumps(message).encode())

    def add_account(self, account):
        if account.id in self.accounts:
            return
        self.accounts.add(account.id)
        transaction = str(uuid.uuid4())
        self.transactions.add(transaction)
        message = dict(sylkrtc='account-add', transaction=transaction, account=account.id, password=account.password)
        if account.display_name:
            message['display_name'] = account.display_name
        if account.user_agent:
            message['user_agent'] = account.user_agent
        self.send(message)

    # connection events (reactor thread)

    def opened(self, protocol):
        self.protocol = protocol
        self.relay.log.info('[videoroom-home] relaying to node {}'.format(self.node))
        buffer, self.buffer = self.buffer, []
        for message in buffer:
            protocol.sendMessage(json.dumps(message).encode())

    def received(self, payload):
        try:
            text = payload.decode() if isinstance(payload, bytes) else payload
            message = json.loads(text)
        except (UnicodeDecodeError, ValueError):
            self.relay.log.warning('[videoroom-home] unparseable message from node {}'.format(self.node))
            return
        kind = message.get('sylkrtc')
        if kind in ('ack', 'error'):
            transaction = message.get('transaction')
            if transaction in self.transactions:
                self.transactions.discard(transaction)
                if kind == 'error':
                    self.relay.log.warning('[videoroom-home] node {} refused the account: {}'.format(self.node, message.get('error')))
                return
        elif kind == 'videoroom-event':
            if message.get('event') == 'session-state' and message.get('state') == 'terminated':
                self.relay.session_ended(self, message.get('session'))
        else:
            return  # ready, account events: about the relay itself, not for the client
        self.relay.deliver(text)

    def closed(self, reason):
        if self.is_closed:
            return
        self.is_closed = True
        self.cancel_idle()
        self.relay.upstream_closed(self, reason)

    # lifetime

    def close(self):
        self.is_closed = True
        self.cancel_idle()
        if self.protocol is not None:
            self.protocol.sendClose()
        else:
            self.connector.disconnect()

    def close_when_idle(self):
        if not self.sessions and self._idle_timer is None and not self.is_closed:
            self._idle_timer = reactor.callLater(IDLE_CLOSE_DELAY, self._idle_close)

    def cancel_idle(self):
        if self._idle_timer is not None and self._idle_timer.active():
            self._idle_timer.cancel()
        self._idle_timer = None

    def _idle_close(self):
        self._idle_timer = None
        if not self.sessions:
            self.relay.log.info('[videoroom-home] no room sessions left on node {}, closing the relay'.format(self.node))
            self.relay.remove(self)
            self.close()


class VideoroomRelay(object):
    """The video room requests of one client connection that go to other nodes."""

    def __init__(self, handler):
        self.handler = handler
        self.upstreams = {}     # node -> Upstream
        self.routes = {}        # room session or feed id -> Upstream
        self.is_closed = False

    @property
    def log(self):
        return self.handler.log

    def handle(self, message):
        """Relay a client message when it belongs to a room on another node. Returns True when it was."""
        if self.is_closed or not isinstance(message, dict):
            return False
        kind = message.get('sylkrtc') or ''
        if not kind.startswith('videoroom-'):
            return False
        session = message.get('session')
        if kind == 'videoroom-join':
            parent = message.get('parent')
            if parent:
                upstream = self.routes.get(parent)  # an extra video goes where its participant is
                if upstream is None:
                    return False
            else:
                node = VideoroomHomes().home_of(message.get('uri'))
                if node is None:
                    return False
                upstream = self.upstreams.get(node)
                if upstream is None or upstream.is_closed:
                    upstream = self.upstreams[node] = Upstream(self, node)
            account = self.handler.accounts_map.get(message.get('account'))
            if account is None:
                return False  # answered here: unknown account
            upstream.add_account(account)
            if session:
                self.routes[session] = upstream
                upstream.sessions.add(session)
            self.log.info('[videoroom-home] room {} lives on node {}, relaying session {}'.format(message.get('uri'), upstream.node, session))
            upstream.send(message)
            return True
        upstream = self.routes.get(session)
        if upstream is None:
            return False
        if kind == 'videoroom-feed-attach' and message.get('feed'):
            self.routes[message['feed']] = upstream
        if kind == 'videoroom-leave':
            self.log.info('[videoroom-home] relaying leave of session {} to node {}'.format(session, upstream.node))
        else:
            self.log.debug('[videoroom-home] relaying {} of session {} to node {}'.format(kind, session, upstream.node))
        upstream.send(message)
        if kind == 'videoroom-feed-detach':
            self.routes.pop(message.get('feed'), None)
        return True

    def deliver(self, text):
        protocol = self.handler.protocol
        if protocol is not None:
            protocol.sendMessage(text)

    def session_ended(self, upstream, session):
        if session in upstream.sessions:
            upstream.sessions.discard(session)
            self.routes.pop(session, None)
            upstream.close_when_idle()
        else:
            self.routes.pop(session, None)  # a feed

    def upstream_closed(self, upstream, reason):
        self.remove(upstream)
        if self.is_closed:
            return
        self.log.warning('[videoroom-home] relay to node {} closed: {}'.format(upstream.node, reason))
        for message in upstream.buffer:
            if message.get('transaction') and message.get('sylkrtc') != 'account-add':
                self.handler.send(sylkrtc.ErrorResponse(transaction=message['transaction'], error='Video room unavailable'))
        upstream.buffer = []
        for session in upstream.sessions:
            self.handler.send(sylkrtc.VideoroomSessionTerminatedEvent(session=session, reason='Video room unavailable'))
        upstream.sessions.clear()

    def remove(self, upstream):
        if self.upstreams.get(upstream.node) is upstream:
            del self.upstreams[upstream.node]
        for key in [key for key, value in self.routes.items() if value is upstream]:
            del self.routes[key]

    def close(self):
        """The client connection is gone: so is every relay of it."""
        if self.is_closed:
            return
        self.is_closed = True
        for upstream in list(self.upstreams.values()):
            upstream.close()
        self.upstreams.clear()
        self.routes.clear()
