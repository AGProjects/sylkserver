
"""The events of the co-located Janus (its sample event handler, sampleevh),
received on a loopback HTTP listener ([Janus] events_listen).

The media statistics Janus emits for every handle and medium every
stats_period seconds (janus.jcfg, events: { stats_period }) are kept in
memory, the last sample and the one before, so the bandwidth and the packet
loss of the calls in progress can be shown without writing them anywhere.
A handle's statistics are dropped when Janus reports it detached or hung up,
and when no sample came for STALE_AFTER seconds.

Janus has one backend for its sample event handler: when [General]
qos_server_url is set (and [Janus] forward_events is on), every batch is
passed on as received to the /janus-events endpoint of the node's
sylk-qos-server, which starts and stops its captures from them. At most
MAX_PENDING batches are on their way at a time; more are dropped while the
QoS server is slow or down."""

import json
import time
import zlib

from io import BytesIO

from application.python.types import Singleton
from twisted.internet import reactor
from twisted.internet.task import LoopingCall
from twisted.web.client import Agent, FileBodyProducer, HTTPConnectionPool
from twisted.web.http_headers import Headers
from twisted.web.resource import Resource
from twisted.web.server import Site

from .configuration import GeneralConfig, JanusConfig
from .logger import log

__all__ = 'JanusEvents',


MAX_BODY = 4 * 1024 * 1024      # bytes in one POST; Janus batches events_per_post events
STALE_AFTER = 300               # seconds without a sample after which a handle is dropped
SWEEP_INTERVAL = 60
MAX_PENDING = 100               # batches being forwarded to the QoS server at a time
FORWARD_TIMEOUT = 5             # seconds to connect to the QoS server

# Janus event types (janus/events.h)
TYPE_SESSION = 1
TYPE_HANDLE = 2
TYPE_WEBRTC = 16
TYPE_MEDIA = 32
# media event subtypes (Janus >= 1.0; older versions send stats without one)
MEDIA_STATS = 3

STAT_FIELDS = ('packets-received', 'packets-sent', 'bytes-received', 'bytes-sent', 'bytes-received-lastsec', 'bytes-sent-lastsec',
               'lost', 'lost-by-remote', 'jitter-local', 'jitter-remote', 'rtt', 'in-link-quality', 'in-media-link-quality',
               'out-link-quality', 'out-media-link-quality', 'nacks-received', 'nacks-sent', 'retransmissions-received')


class _Stream(object):
    """The samples of one medium (one mid, one simulcast substream) of a handle."""

    __slots__ = 'media', 'mid', 'substream', 'codec', 'sample', 'previous', 'received_at', 'previous_at'

    def __init__(self, media, mid, substream):
        self.media, self.mid, self.substream = media, mid, substream
        self.codec = None
        self.sample = self.previous = None
        self.received_at = self.previous_at = None

    def add(self, event, now):
        self.previous, self.previous_at = self.sample, self.received_at
        self.sample = {name: event[name] for name in STAT_FIELDS if isinstance(event.get(name), (int, float))}
        self.received_at = now
        self.codec = event.get('codec') or self.codec

    def summary(self, now):
        """The stream as shown: kbit/s each way, the packet loss since the previous
        sample and over the whole call, both in %, and the age of the sample."""
        sample, previous = self.sample, self.previous

        def loss(lost, received):
            return round(100.0 * lost / (lost + received), 1) if lost is not None and received is not None and lost + received > 0 else None

        def kbps(name):
            value = sample.get(name)
            return round(value * 8 / 1000.0, 1) if value is not None else None

        lost, received = sample.get('lost'), sample.get('packets-received')
        loss_now = None
        if previous is not None and lost is not None and received is not None and 'lost' in previous and 'packets-received' in previous:
            loss_now = loss(max(0, lost - previous['lost']), max(0, received - previous['packets-received']))
        result = dict(media=self.media, mid=self.mid, substream=self.substream, codec=self.codec,
                      kbps_in=kbps('bytes-received-lastsec'), kbps_out=kbps('bytes-sent-lastsec'),
                      loss_pct_now=loss_now, loss_pct_total=loss(lost, received),
                      lost_by_remote=sample.get('lost-by-remote'), packets_in=received, packets_out=sample.get('packets-sent'),
                      jitter_in=sample.get('jitter-local'), jitter_out=sample.get('jitter-remote'), rtt=sample.get('rtt'),
                      age=round(now - self.received_at, 1))
        return {name: value for name, value in result.items() if value is not None}


class _EventsResource(Resource):
    isLeaf = True

    def __init__(self, receiver):
        Resource.__init__(self)
        self.receiver = receiver

    def render_POST(self, request):
        request.setHeader(b'Content-Type', b'application/json')
        if request.path.rstrip(b'/') != b'/janus-events':
            request.setResponseCode(404)
            return b'{"error":"not found"}'
        body = request.content.read(MAX_BODY + 1)
        if len(body) > MAX_BODY:
            request.setResponseCode(413)
            return b'{"error":"too large"}'
        try:
            events = json.loads(body)
        except ValueError:
            try:
                body = zlib.decompress(body)    # sampleevh with compress = true
                events = json.loads(body)
            except (zlib.error, ValueError):
                request.setResponseCode(400)
                return b'{"error":"invalid JSON body"}'
        self.receiver.forwarder.send(body)     # the QoS server is given it as JSON, uncompressed
        self.receiver.feed(events)
        return b'{"ok":true}'


class _Forwarder(object):
    """Passes the event batches on to the QoS server's /janus-events, without waiting for it."""

    def __init__(self):
        self.url = None
        self._agent = None
        self._pool = None
        self._pending = 0
        self._dropped = 0
        self._failing = False

    def start(self):
        base = GeneralConfig.qos_server_url
        if not base or not JanusConfig.forward_events:
            return
        self.url = (base.rstrip('/') + '/janus-events').encode()
        self._pool = HTTPConnectionPool(reactor, persistent=True)
        self._pool.maxPersistentPerHost = 4
        self._agent = Agent(reactor, connectTimeout=FORWARD_TIMEOUT, pool=self._pool)
        log.info('Janus events: passed on to the QoS server at {}'.format(self.url.decode()))

    def stop(self):
        if self._pool is not None:
            self._pool.closeCachedConnections()
        self._agent = self._pool = self.url = None

    def send(self, body):
        if self._agent is None:
            return
        if self._pending >= MAX_PENDING:
            self._dropped += 1
            if self._dropped == 1:
                log.warning('Janus events: {} batches on their way to the QoS server, dropping more until it catches up'.format(MAX_PENDING))
            return
        self._pending += 1
        headers = Headers({'Content-Type': ['application/json']})
        deferred = self._agent.request(b'POST', self.url, headers, FileBodyProducer(BytesIO(body)))
        deferred.addCallbacks(self._answered, self._failed)
        deferred.addBoth(self._done)

    def _answered(self, response):
        response.deliverBody(_Discard())
        if response.code == 200:
            if self._failing or self._dropped:
                log.info('Janus events: the QoS server takes them again{}'.format(' ({} batches dropped)'.format(self._dropped) if self._dropped else ''))
            self._failing, self._dropped = False, 0
        elif not self._failing:
            self._failing = True
            log.warning('Janus events: the QoS server answered {} (logged once, until it takes them again)'.format(response.code))

    def _failed(self, failure):
        if not self._failing:
            self._failing = True
            log.warning('Janus events: cannot pass them on to the QoS server: {} (logged once, until it takes them again)'.format(failure.getErrorMessage()))

    def _done(self, result):
        self._pending -= 1


class _Discard(object):
    """Body consumer for answers whose body is not needed."""

    def makeConnection(self, transport):
        pass

    def dataReceived(self, data):
        pass

    def connectionLost(self, reason):
        pass


class JanusEvents(object, metaclass=Singleton):
    """The Janus event sink of this node and the media statistics it keeps,
    by Janus handle id. Used from the reactor thread only."""

    def __init__(self):
        self._listener = None
        self._sweeper = None
        self._streams = {}      # handle id -> {(mid or media, substream): _Stream}
        self._sessions = {}     # handle id -> Janus session id
        self._first_push = True
        self.forwarder = _Forwarder()

    def start(self):
        address = JanusConfig.events_listen
        if address is None:
            return
        host, port = address
        try:
            self._listener = reactor.listenTCP(port, Site(_EventsResource(self)), interface=host)
        except Exception as e:
            log.error('Janus events: cannot listen on {}:{}: {}'.format(host, port, e))
            return
        self._sweeper = LoopingCall(self._sweep)
        self._sweeper.start(SWEEP_INTERVAL, now=False)
        self.forwarder.start()
        log.info('Janus events: listening on http://{}:{}/janus-events (set it as backend in janus.eventhandler.sampleevh.jcfg)'.format(host, port))

    def stop(self):
        if self._sweeper is not None and self._sweeper.running:
            self._sweeper.stop()
        self._sweeper = None
        if self._listener is not None:
            self._listener.stopListening()
        self._listener = None
        self.forwarder.stop()
        self._streams.clear()
        self._sessions.clear()

    def feed(self, events):
        if self._first_push:
            self._first_push = False
            log.info('Janus events: first push received')
        if isinstance(events, dict):
            events = [events]
        if not isinstance(events, list):
            return
        now = time.monotonic()
        for event in events:
            if isinstance(event, dict):
                try:
                    self._handle(event, now)
                except Exception as e:
                    log.warning('Janus events: cannot process an event: {}'.format(e))

    def _handle(self, event, now):
        kind, handle_id, body = event.get('type'), event.get('handle_id'), event.get('event')
        if not isinstance(body, dict):
            return
        if kind == TYPE_MEDIA and handle_id is not None:
            if event.get('subtype', MEDIA_STATS) != MEDIA_STATS or 'packets-received' not in body:
                return  # state changes and slow_link notices
            media = body.get('media') or body.get('type')
            mid = body.get('mid', body.get('mindex'))
            substream = body.get('substream')
            streams = self._streams.setdefault(handle_id, {})
            key = (mid if mid is not None else media, substream)
            stream = streams.get(key)
            if stream is None:
                stream = streams[key] = _Stream(media, mid, substream)
            stream.add(body, now)
            if event.get('session_id') is not None:
                self._sessions[handle_id] = event['session_id']
        elif kind == TYPE_HANDLE and body.get('name') == 'detached' and handle_id is not None:
            self._drop(handle_id)
        elif kind == TYPE_WEBRTC and str(body.get('connection', '')).lower() == 'hangup' and handle_id is not None:
            self._drop(handle_id)
        elif kind == TYPE_SESSION and body.get('name') in ('destroyed', 'timeout'):
            session_id = event.get('session_id')
            for handle in [handle for handle, session in self._sessions.items() if session == session_id]:
                self._drop(handle)

    def _drop(self, handle_id):
        self._streams.pop(handle_id, None)
        self._sessions.pop(handle_id, None)

    def _sweep(self):
        limit = time.monotonic() - STALE_AFTER
        for handle_id in [handle for handle, streams in self._streams.items() if all(stream.received_at < limit for stream in streams.values())]:
            self._drop(handle_id)

    def stats(self, handle_id):
        """The streams of a handle as summarized by _Stream.summary, by medium
        ('audio', 'video', or 'video/<substream>' for simulcast layers); {} when none."""
        now = time.monotonic()
        result = {}
        for stream in self._streams.get(handle_id, {}).values():
            name = stream.media or str(stream.mid)
            if stream.substream is not None:
                name = '{}/{}'.format(name, stream.substream)
            if name in result:
                name = '{}/{}'.format(name, stream.mid)     # a second stream of the same medium
            result[name] = stream.summary(now)
        return result

    @property
    def handles(self):
        return list(self._streams)
