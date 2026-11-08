
"""The events of the co-located Janus (its sample event handler, sampleevh),
received on a loopback HTTP listener ([Janus] events_listen).

The media statistics Janus emits for every handle and medium every
stats_period seconds (janus.jcfg, events: { stats_period }) are kept in
memory, the last sample and the one before, so the bandwidth and the packet
loss of the calls in progress can be shown without writing them anywhere.
A handle's statistics are dropped when Janus reports it detached or hung up,
and when no sample came for STALE_AFTER seconds.

Over the whole call every stream also keeps running totals (RTT, jitter,
loss each way, bandwidth) and scores each sample with a simplified ITU-T
G.107 E-model (r_factor), so that the call's quality can be told at its end
(JanusEvents.report) without a packet capture. The totals of a dropped handle
are kept FINISHED_KEEP seconds more, for the end of its call record, which
can come after Janus reports the hangup.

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
FINISHED_KEEP = 300             # seconds the totals of a dropped handle are kept for its call record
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


# Call quality: a simplified ITU-T G.107 E-model (Cole & Rosenbluth, 2001), per sample
#
#   d   = rtt/2 + 2 * jitter + 10 ms              one-way delay: network, jitter buffer, codec
#   Id  = d / 40 below 160 ms, else (d - 120) / 10
#   Ie  = 95 * P / (P + BPL)                      P: % lost, the worse direction
#   R   = 93.2 - Id - Ie                          0 .. 100
#   MOS = 1 + 0.035 R + 7e-6 R (R - 60) (100 - R)
#
# The RTT is Janus <-> client only: the far end's network is not in it. An
# audio sample in which no packet came in scores R = 0 (one-way audio, a
# break). The call's R is the average over its samples; it is good from
# R_GOOD, medium from R_MEDIUM, bad below, and one grade worse when R was
# below R_POOR for POOR_SHARE of the samples or more (a break is not averaged away).
BPL = 25.0          # packet loss robustness of Opus with loss concealment
R_GOOD = 80.0       # MOS 4.0: users satisfied
R_MEDIUM = 70.0     # MOS 3.6: some users dissatisfied
R_POOR = 60.0       # MOS 3.1: many dissatisfied
POOR_SHARE = 0.10
GRADES = ('good', 'medium', 'bad')


def r_factor(rtt=None, jitter=None, loss_pct=0.0):
    delay = (rtt or 0) / 2.0 + 2.0 * (jitter or 0) + 10.0
    delay_impairment = delay / 40.0 if delay < 160 else (delay - 120.0) / 10.0
    loss = max(0.0, loss_pct or 0.0)
    loss_impairment = 95.0 * loss / (loss + BPL)
    return max(0.0, min(100.0, 93.2 - delay_impairment - loss_impairment))


def mos(r):
    return max(1.0, min(4.5, 1 + 0.035 * r + 7e-6 * r * (r - 60) * (100 - r)))


def grade(r, poor_share=0.0):
    index = 0 if r >= R_GOOD else 1 if r >= R_MEDIUM else 2
    if poor_share >= POOR_SHARE:
        index = min(2, index + 1)
    return GRADES[index]


class _Totals(object):
    """Running totals of a stream over the call, a sample at a time."""

    __slots__ = 'samples', 'rtt_n', 'rtt_sum', 'rtt_max', 'jitter_in_sum', 'jitter_in_max', 'jitter_out_sum', 'jitter_n', \
                'kbps_in_sum', 'kbps_out_sum', 'kbps_n', 'loss_in_max', 'loss_out_max', 'r_sum', 'r_min', 'poor', 'silent'

    def __init__(self):
        for name in self.__slots__:
            setattr(self, name, 0)
        self.r_min = None

    def add(self, sample, previous, audio):
        def delta(name):
            value, before = sample.get(name), (previous or {}).get(name, 0)
            return max(0, value - before) if value is not None else None
        received, lost = delta('packets-received'), delta('lost')
        sent, lost_by_remote = delta('packets-sent'), delta('lost-by-remote')
        loss_in = 100.0 * lost / (lost + received) if received is not None and lost is not None and lost + received > 0 else 0.0
        loss_out = 100.0 * lost_by_remote / sent if sent and lost_by_remote is not None else 0.0
        loss_out = min(100.0, loss_out)
        rtt, jitter_in, jitter_out = sample.get('rtt'), sample.get('jitter-local'), sample.get('jitter-remote')
        self.samples += 1
        if rtt:
            self.rtt_n += 1
            self.rtt_sum += rtt
            self.rtt_max = max(self.rtt_max, rtt)
        if jitter_in is not None or jitter_out is not None:
            self.jitter_n += 1
            self.jitter_in_sum += jitter_in or 0
            self.jitter_in_max = max(self.jitter_in_max, jitter_in or 0)
            self.jitter_out_sum += jitter_out or 0
        if sample.get('bytes-received-lastsec') is not None or sample.get('bytes-sent-lastsec') is not None:
            self.kbps_n += 1
            self.kbps_in_sum += (sample.get('bytes-received-lastsec') or 0) * 8 / 1000.0
            self.kbps_out_sum += (sample.get('bytes-sent-lastsec') or 0) * 8 / 1000.0
        self.loss_in_max = max(self.loss_in_max, loss_in)
        self.loss_out_max = max(self.loss_out_max, loss_out)
        if audio and received == 0:
            self.silent += 1
            r = 0.0
        else:
            r = r_factor(rtt, max(jitter_in or 0, jitter_out or 0), max(loss_in, loss_out))
        self.r_sum += r
        self.r_min = r if self.r_min is None else min(self.r_min, r)
        if r < R_POOR:
            self.poor += 1


class _Stream(object):
    """The samples of one medium (one mid, one simulcast substream) of a handle."""

    __slots__ = 'media', 'mid', 'substream', 'codec', 'sample', 'previous', 'received_at', 'previous_at', 'first_at', 'totals'

    def __init__(self, media, mid, substream):
        self.media, self.mid, self.substream = media, mid, substream
        self.codec = None
        self.sample = self.previous = None
        self.received_at = self.previous_at = self.first_at = None
        self.totals = _Totals()

    def add(self, event, now):
        self.previous, self.previous_at = self.sample, self.received_at
        self.sample = {name: event[name] for name in STAT_FIELDS if isinstance(event.get(name), (int, float))}
        self.received_at = now
        if self.first_at is None:
            self.first_at = now
        self.codec = event.get('codec') or self.codec
        # the first sample counts from the start of the stream (counters at 0)
        self.totals.add(self.sample, self.previous, self.media == 'audio')

    def report(self):
        """The stream over the whole call: averages, worst samples, totals, its R."""
        totals, sample = self.totals, self.sample or {}
        if not totals.samples:
            return {}

        def average(total, count):
            return round(total / count, 1) if count else None
        received, lost = sample.get('packets-received'), sample.get('lost')
        sent, lost_by_remote = sample.get('packets-sent'), sample.get('lost-by-remote')
        r = totals.r_sum / totals.samples
        result = dict(media=self.media, mid=self.mid, substream=self.substream, codec=self.codec, samples=totals.samples,
                      seconds=round(self.received_at - self.first_at) if self.first_at is not None else None,
                      rtt_avg=average(totals.rtt_sum, totals.rtt_n), rtt_max=totals.rtt_max or None,
                      jitter_in_avg=average(totals.jitter_in_sum, totals.jitter_n), jitter_in_max=totals.jitter_in_max if totals.jitter_n else None,
                      jitter_out_avg=average(totals.jitter_out_sum, totals.jitter_n),
                      kbps_in_avg=average(totals.kbps_in_sum, totals.kbps_n), kbps_out_avg=average(totals.kbps_out_sum, totals.kbps_n),
                      loss_in_pct=round(100.0 * lost / (lost + received), 2) if received is not None and lost is not None and lost + received > 0 else None,
                      loss_out_pct=round(min(100.0, 100.0 * lost_by_remote / sent), 2) if sent and lost_by_remote is not None else None,
                      loss_in_max=round(totals.loss_in_max, 1), loss_out_max=round(totals.loss_out_max, 1),
                      packets_in=received, packets_out=sent,
                      r=round(r, 1), r_min=round(totals.r_min, 1), mos=round(mos(r), 2),
                      poor_pct=round(100.0 * totals.poor / totals.samples, 1), silent_samples=totals.silent or None)
        return {name: value for name, value in result.items() if value is not None}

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
        self._finished = {}     # handle id -> (when dropped, its streams): the totals, for the end of its call record
        self._first_push = True
        self._unrecognized = True   # the first media statistics event not understood is logged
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
        self._finished.clear()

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

    @staticmethod
    def _media_stats(body):
        """The per-medium statistics in the body of a media stats event: one object, or with
        combine_media_stats = true in janus.jcfg (events), an array of them, one per medium."""
        if isinstance(body, dict):
            return [body] if 'packets-received' in body else []
        if isinstance(body, list):
            return [item for item in body if isinstance(item, dict) and 'packets-received' in item]
        return []

    def _handle(self, event, now):
        kind, handle_id, body = event.get('type'), event.get('handle_id'), event.get('event')
        if kind == TYPE_MEDIA and handle_id is not None:
            if event.get('subtype', MEDIA_STATS) != MEDIA_STATS:
                return  # state changes and slow_link notices
            items = self._media_stats(body)
            if not items:
                if self._unrecognized:
                    self._unrecognized = False
                    log.warning('Janus events: media statistics in an unknown form (logged once): {}'.format(json.dumps(event)[:500]))
                return
            streams = self._streams.setdefault(handle_id, {})
            for item in items:
                media = item.get('media') or item.get('type')
                mid = item.get('mid', item.get('mindex'))
                substream = item.get('substream')
                key = (mid if mid is not None else media, substream)
                stream = streams.get(key)
                if stream is None:
                    stream = streams[key] = _Stream(media, mid, substream)
                stream.add(item, now)
            if event.get('session_id') is not None:
                self._sessions[handle_id] = event['session_id']
            return
        if not isinstance(body, dict):
            return
        if kind == TYPE_HANDLE and body.get('name') == 'detached' and handle_id is not None:
            self._drop(handle_id)
        elif kind == TYPE_WEBRTC and str(body.get('connection', '')).lower() == 'hangup' and handle_id is not None:
            self._drop(handle_id)
        elif kind == TYPE_SESSION and body.get('name') in ('destroyed', 'timeout'):
            session_id = event.get('session_id')
            for handle in [handle for handle, session in self._sessions.items() if session == session_id]:
                self._drop(handle)

    def _drop(self, handle_id):
        streams = self._streams.pop(handle_id, None)
        self._sessions.pop(handle_id, None)
        if streams:
            self._finished[handle_id] = (time.monotonic(), streams)

    def _sweep(self):
        now = time.monotonic()
        for handle_id in [handle for handle, streams in self._streams.items() if all(stream.received_at < now - STALE_AFTER for stream in streams.values())]:
            self._drop(handle_id)
        for handle_id in [handle for handle, (dropped, streams) in self._finished.items() if dropped < now - FINISHED_KEEP]:
            del self._finished[handle_id]

    @staticmethod
    def _names(streams):
        """(name, stream) per stream: 'audio', 'video', 'video/<substream>' for a simulcast layer."""
        names = {}
        for stream in streams:
            name = stream.media or str(stream.mid)
            if stream.substream is not None:
                name = '{}/{}'.format(name, stream.substream)
            if name in names:
                name = '{}/{}'.format(name, stream.mid)     # a second stream of the same medium
            names[name] = stream
        return names.items()

    def report(self, handle_id):
        """The quality of a handle's media over the call, live or dropped not long ago:
        {'media': {name: _Stream.report}, 'r', 'mos', 'grade', 'basis', 'poor_pct'}, or None.
        Audio decides the grade (the worst audio stream); without audio, the worst video stream."""
        streams = self._streams.get(handle_id)
        if streams is None:
            streams = self._finished.get(handle_id, (None, {}))[1]
        media = {name: stream.report() for name, stream in self._names(streams.values())}
        media = {name: report for name, report in media.items() if report}
        if not media:
            return None
        basis = 'audio' if any(report.get('media') == 'audio' for report in media.values()) else 'video'
        scored = [report for report in media.values() if report.get('media', basis) == basis] or list(media.values())
        worst = min(scored, key=lambda report: report['r'])
        return dict(media=media, r=worst['r'], mos=worst['mos'], grade=grade(worst['r'], worst['poor_pct'] / 100.0),
                    basis=basis, poor_pct=worst['poor_pct'])

    def stats(self, handle_id):
        """The streams of a handle as summarized by _Stream.summary, by medium
        ('audio', 'video', or 'video/<substream>' for simulcast layers); {} when none."""
        now = time.monotonic()
        return {name: stream.summary(now) for name, stream in self._names(self._streams.get(handle_id, {}).values())}

    @property
    def handles(self):
        return list(self._streams)
