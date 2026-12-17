
"""Call detail records, one per leg of a call, in Cassandra."""

import datetime
import json
import os
import urllib.parse
import weakref

from application.notification import IObserver, NotificationCenter
from application.python.types import Singleton
from twisted.internet import reactor
from twisted.internet.task import LoopingCall
from twisted.web.client import Agent, readBody
from twisted.web.http_headers import Headers
from zope.interface import implementer

from sylk.configuration import ServerConfig, SIPConfig

from .configuration import CassandraConfig, GeneralConfig
from .janus_events import JanusEvents
from .logger import log
from .storage import CASSANDRA_MODULES_AVAILABLE, cassandra_error, run_in_cassandra_thread

__all__ = 'CallRecords', 'CallLeg', 'SessionCallRecord'


# How often the packet loss of a SIP session leg in progress is written.
LIVE_INTERVAL = 10

# The QoS summary of a leg is asked for this many seconds after it ended (the
# capture finalizes when Janus reports the hangup), and again after
# QOS_RETRY_DELAY while it is not there yet, QOS_ATTEMPTS times in all.
QOS_DELAY = 15
QOS_RETRY_DELAY = 60
QOS_ATTEMPTS = 3

# The legs a node had in progress when it stopped without ending them (a crash,
# a kill, Cassandra down at shutdown) are ended at its next start, as of the
# last time it was alive: the mtime of HEARTBEAT_FILE, touched every
# HEARTBEAT_INTERVAL seconds. The legs started in the last RECOVERY_DAYS days
# are looked at.
HEARTBEAT_FILE = 'call-records.alive'
HEARTBEAT_INTERVAL = 30
RECOVERY_DAYS = 7
RECOVERY_REASON = 'server restarted'


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


class CallLeg(object):
    """What is known of one leg of a call; written whole on every change (an upsert)."""

    def __init__(self, kind, session_id, direction=None, account=None, remote=None, remote_display=None, room=None, app='webrtc'):
        self.kind = kind
        self.app = app
        self.session_id = session_id
        self.direction = direction
        self.account = account
        self.remote = remote
        self.remote_display = remote_display
        self.room = room
        self.node = SIPConfig.local_ip.normalized
        self.call_id = None
        self.started_at = _now()
        self.answered_at = None
        self.ended_at = None
        self.status = None
        self.reason = None
        self.media = set()
        self.remote_rtp = {}
        self.local_rtp = {}
        self.encryption = {}
        self.loss_pct = {}
        self.client_ip = None
        self.client_port = None
        self.user_agent = None
        self.relayed_by = None
        self.sip_backend = None
        self.call_link = None
        self.remote_user_agent = None   # the far end's, on the SIP side of a webrtc leg
        self.sip_local_rtp = {}         # media -> our RTP endpoint on the SIP side
        self.sip_remote_rtp = {}        # media -> the far end's RTP endpoint, as its SDP has it
        self.from_tag = None            # the SIP dialog's tags
        self.to_tag = None
        self.qos = {}   # qos_* columns, from the node's sylk-qos-server
        self.quality = {}   # quality* columns and the per-media averages, from the Janus statistics at its end
        # not written: what carries the leg's media in Janus (a session with a
        # janus_handle), for the live statistics of the leg in progress
        self.media_owner = None
        self._janus_handle_id = None

    @property
    def janus_handle_id(self):
        """The Janus handle of the leg's media; the last one known once its owner let go of it."""
        handle = getattr(self.media_owner, 'janus_handle', None)
        handle_id = getattr(handle, 'id', None)
        if handle_id is not None:
            self._janus_handle_id = handle_id
        return self._janus_handle_id

    def add_quality(self, report):
        """The quality report of the leg's Janus media (JanusEvents.report) as columns:
        the grade, R and MOS, and per medium (simulcast layers together: the worst of
        their loss, RTT and jitter, the sum of their bandwidth) the averages."""
        quality = dict(quality=report['grade'], quality_r=report['r'], quality_mos=report['mos'],
                       quality_summary=json.dumps(report, separators=(',', ':')))
        per_media = {name: {} for name in ('loss_pct', 'loss_out_pct', 'rtt_ms', 'jitter_ms', 'kbps_in', 'kbps_out')}
        for name, stream in report.get('media', {}).items():
            medium = stream.get('media') or name.split('/')[0]
            for column, key, combine in (('loss_pct', 'loss_in_pct', max), ('loss_out_pct', 'loss_out_pct', max), ('rtt_ms', 'rtt_avg', max),
                                         ('jitter_ms', 'jitter_in_avg', max), ('kbps_in', 'kbps_in_avg', sum), ('kbps_out', 'kbps_out_avg', sum)):
                value = stream.get(key)
                if value is None:
                    continue
                previous = per_media[column].get(medium)
                per_media[column][medium] = float(value if previous is None else combine((previous, value)))
        self.loss_pct.update(per_media.pop('loss_pct'))
        quality.update({column: values for column, values in per_media.items() if values})
        self.quality = quality

    @property
    def leg(self):
        """Tells apart the legs of one Call-ID: the forked devices of an account differ by their connection."""
        client = '{}:{}'.format(self.client_ip, self.client_port) if self.client_port else (self.client_ip or '-')
        return '{}/{}/{}/{}/{}'.format(self.node, self.app if self.app != 'webrtc' else self.kind, self.direction or '-', self.account or '-', client)

    @property
    def key(self):
        # without a Call-ID (a call that got no SIP response at all): the client's id of the session
        return self.call_id or 'session:{}'.format(self.session_id)

    def values(self):
        duration = int((self.ended_at - self.answered_at).total_seconds()) if self.answered_at and self.ended_at else None
        values = dict(node=self.node, kind=self.kind, app=self.app, direction=self.direction, remote=self.remote,
                      remote_display=self.remote_display, room=self.room, answered_at=self.answered_at, ended_at=self.ended_at,
                      duration=duration, status=self.status, reason=self.reason, media=set(self.media) or None,
                      remote_rtp=dict(self.remote_rtp) or None, local_rtp=dict(self.local_rtp) or None, encryption=dict(self.encryption) or None, loss_pct=dict(self.loss_pct) or None, client_ip=self.client_ip, user_agent=self.user_agent,
                      relayed_by=self.relayed_by, sip_backend=self.sip_backend, call_link=self.call_link,
                      remote_user_agent=self.remote_user_agent, sip_local_rtp=dict(self.sip_local_rtp) or None,
                      sip_remote_rtp=dict(self.sip_remote_rtp) or None, from_tag=self.from_tag, to_tag=self.to_tag)
        values.update(self.qos)
        values.update(self.quality)
        values = {name: (str(value) if isinstance(value, str) else value) for name, value in values.items() if value is not None}
        if isinstance(values.get('status'), str):
            values['status'] = int(values['status'])
        return values


class CallRecords(object, metaclass=Singleton):
    """Writes the call legs; only with the Cassandra backend. A failure is logged, never fatal to the call."""

    @property
    def enabled(self):
        return bool(CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points)

    def __init__(self):
        self._heartbeat = None
        self._live = weakref.WeakValueDictionary()  # id(leg) -> the legs of this node in progress

    @property
    def heartbeat_path(self):
        return os.path.join(ServerConfig.spool_dir.normalized, HEARTBEAT_FILE)

    def start(self):
        """End the legs of this node a previous run left in progress, and start the heartbeat."""
        if not self.enabled or self._heartbeat is not None:
            return
        path = self.heartbeat_path
        try:
            last_alive = datetime.datetime.fromtimestamp(os.stat(path).st_mtime, datetime.timezone.utc)
        except OSError:
            last_alive = None
        self._recover(SIPConfig.local_ip.normalized, _now(), last_alive)
        self._heartbeat = LoopingCall(self._beat)
        self._heartbeat.start(HEARTBEAT_INTERVAL, now=True)

    def stop(self):
        if self._heartbeat is not None and self._heartbeat.running:
            self._heartbeat.stop()
        self._heartbeat = None
        self._beat()

    def _beat(self):
        path = self.heartbeat_path
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'a'):
                pass
            os.utime(path)
        except OSError as e:
            log.warning(f'Could not touch {path}: {e}')

    @run_in_cassandra_thread
    def _recover(self, node, started, last_alive):
        from .models.storage.cassandra import CallRecord, CallRecordByAccount, CallRecordByDay, CallRecordByMonth
        from .storage import CassandraConnection
        cassandra = CassandraConnection()
        if not cassandra.connected:
            cassandra.when_connected(lambda: self._recover(node, started, last_alive))
            return

        def utc(value):
            return value if value is None or value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)
        open_legs = []
        for days_ago in range(RECOVERY_DAYS):
            day = (started - datetime.timedelta(days=days_ago)).strftime('%Y-%m-%d')
            open_legs.extend(row for row in CallRecordByDay.objects(day=day).limit(None)
                             if row.node == node and row.ended_at is None and utc(row.started_at) < started)
        if not open_legs:
            return
        how = f'last alive {last_alive.isoformat(timespec="seconds")}' if last_alive else 'no heartbeat: ended now'
        log.info(f'[cdr] Ending {len(open_legs)} call leg(s) left in progress by the previous run of this node ({how})')
        for row in open_legs:
            started_at, answered_at = utc(row.started_at), utc(row.answered_at)
            ended_at = max(value for value in (last_alive or started, started_at, answered_at) if value is not None)
            values = dict(ended_at=ended_at, reason=RECOVERY_REASON)
            if answered_at is not None:
                values['duration'] = int((ended_at - answered_at).total_seconds())
            month = row.started_at.strftime('%Y-%m')
            try:
                CallRecord.objects(call_id=row.call_id, leg=row.leg).update(**values)
                CallRecordByDay.objects(day=row.day, started_at=row.started_at, call_id=row.call_id, leg=row.leg).update(**values)
                CallRecordByMonth.objects(month=month, started_at=row.started_at, call_id=row.call_id, leg=row.leg).update(**values)
                if row.account:
                    CallRecordByAccount.objects(account=row.account, month=month, started_at=row.started_at, call_id=row.call_id, leg=row.leg).update(**values)
                log.info(f'[cdr] Ended call leg {row.call_id} ({row.leg}) at {ended_at.isoformat(timespec="seconds")}: {RECOVERY_REASON}')
            except Exception as e:
                log.warning(f'[cdr] Could not end call leg {row.call_id} ({row.leg}): {cassandra_error(e)}')

    def save(self, leg):
        if leg.ended_at is None:
            self._live[id(leg)] = leg
            leg.janus_handle_id     # remembered: the owner may let go of its handle before the leg ends
        else:
            self._live.pop(id(leg), None)
        if not self.enabled:
            return
        if leg.app == 'webrtc' and leg.kind in ('call', 'videoroom') and leg.call_id is None and leg.ended_at is None:
            return  # written once its Call-ID is known (an outgoing call's, a video room participant's chat leg's), keyed by it
        from .storage import CassandraConnection
        CassandraConnection()   # the webrtcgateway opens it; echo, playback and conference may run without it
        self._write(leg.key, leg.leg, leg.account, leg.started_at, leg.values())

    def answered(self, leg):
        if leg.answered_at is None:
            leg.answered_at = _now()
            self.save(leg)

    def ended(self, leg, reason=None, status=None):
        if leg.ended_at is not None:
            return
        leg.ended_at = _now()
        if reason is not None:
            leg.reason = str(reason)
        if status is not None:
            leg.status = int(status)
        if leg.app == 'webrtc' and leg.answered_at is not None and leg.janus_handle_id is not None:
            reactor.callFromThread(self._end_with_quality, leg)     # the Janus statistics are the reactor's
        else:
            self.save(leg)
        if self.enabled and GeneralConfig.qos_server_url and leg.app == 'webrtc' and leg.kind == 'call' and leg.call_id and leg.answered_at:
            reactor.callFromThread(reactor.callLater, QOS_DELAY, self._fetch_qos, leg, 1)

    def _end_with_quality(self, leg):
        """Write the end of a webrtc leg with the quality of its media over the call (reactor thread)."""
        try:
            report = JanusEvents().report(leg.janus_handle_id)
            if report:
                leg.add_quality(report)
                log.info('Call quality of {} ({}): {grade}, R {r} MOS {mos}'.format(leg.key, leg.leg, **report))
        except Exception as e:
            log.warning('Call quality of {} ({}): {}'.format(leg.key, leg.leg, e))
        self.save(leg)

    def live_stats(self, call_id, leg):
        """The media statistics Janus last reported for a leg in progress on this
        node (JanusEvents.stats), by its call_id and leg columns; None when unknown."""
        for candidate in list(self._live.values()):
            if candidate.key == call_id and candidate.leg == leg and candidate.ended_at is None:
                handle_id = candidate.janus_handle_id
                return (JanusEvents().stats(handle_id) or None) if handle_id is not None else None
        return None

    def all_live_stats(self):
        """[{'call_id', 'leg', 'live'}]: the live statistics of every leg of this node in
        progress that has some, for the other nodes' admin API (/internal/calls)."""
        result = []
        for leg in list(self._live.values()):
            if leg.ended_at is None and leg.janus_handle_id is not None:
                stats = JanusEvents().stats(leg.janus_handle_id)
                if stats:
                    result.append(dict(call_id=leg.key, leg=leg.leg, live=stats))
        return result

    def live_legs(self):
        """The legs of this node in progress as the live statistics see them, to tell why a
        leg has none: its keys, the Janus handle it points at, its media owner."""
        return [dict(call_id=leg.key, leg=leg.leg, app=leg.app, kind=leg.kind, janus_handle_id=leg.janus_handle_id,
                     media_owner=type(leg.media_owner).__name__ if leg.media_owner is not None else None,
                     owner_handle=repr(getattr(leg.media_owner, 'janus_handle', None)))
                for leg in list(self._live.values()) if leg.ended_at is None]

    def _fetch_qos(self, leg, attempt):
        """Add the QoS summary of the node's sylk-qos-server to the leg (reactor thread).

        The QoS server keeps one capture per leg, '<Call-ID>.<direction>'; a
        QoS server keeping one per Call-ID (before it told legs apart) is asked
        by the Call-ID, and its summary taken when it is not another leg's."""
        exact = '{}.{}'.format(leg.call_id, leg.direction) if leg.direction else leg.call_id
        idents = [exact] if exact == leg.call_id else [exact, leg.call_id]
        self._ask_qos(leg, attempt, idents)

    def _ask_qos(self, leg, attempt, idents):
        ident, rest = idents[0], idents[1:]
        url = '{}/calls/{}/summary'.format(GeneralConfig.qos_server_url.rstrip('/'), urllib.parse.quote(ident, safe=''))
        headers = Headers()
        if GeneralConfig.qos_server_token:
            headers.addRawHeader('Authorization', 'Bearer ' + GeneralConfig.qos_server_token)

        def not_found():
            if rest:
                self._ask_qos(leg, attempt, rest)
            elif attempt < QOS_ATTEMPTS:
                reactor.callLater(QOS_RETRY_DELAY, self._fetch_qos, leg, attempt + 1)

        def answered(response):
            if response.code == 200:
                return readBody(response).addCallback(got_summary)
            response.deliverBody(_Discard())
            if response.code == 404:
                not_found()
            else:
                log.warning('QoS summary of {}: the QoS server answered {}'.format(ident, response.code))

        def got_summary(body):
            try:
                summary = json.loads(body)
            except ValueError:
                log.warning('QoS summary of {}: not JSON'.format(ident))
                return
            if not isinstance(summary, dict):
                return
            if summary.get('direction') not in (None, leg.direction):
                not_found()  # the other leg's capture
                return

            def number(name, kind):
                try:
                    return kind(summary[name])
                except (KeyError, TypeError, ValueError):
                    return None
            leg.qos = dict(qos_evaluation=summary.get('evaluation'), qos_media_ok=summary.get('media_ok'),
                           qos_loss_pct=number('loss_pct', float), qos_packets_in=number('in_total', int),
                           qos_packets_out=number('out_total', int), qos_conclusion=summary.get('evaluation_text') or summary.get('conclusion'),
                           qos_summary=json.dumps(summary, separators=(',', ':')))
            leg.qos = {name: value for name, value in leg.qos.items() if value is not None}
            if isinstance(leg.qos.get('qos_media_ok'), str):
                leg.qos['qos_media_ok'] = leg.qos['qos_media_ok'].lower() == 'true'
            log.info('QoS summary of {} ({}): {}'.format(ident, leg.leg, leg.qos.get('qos_conclusion') or leg.qos.get('qos_evaluation') or 'stored'))
            self.save(leg)

        def failed(failure):
            log.warning('QoS summary of {}: {}'.format(ident, failure.getErrorMessage()))

        deferred = Agent(reactor, connectTimeout=5).request(b'GET', url.encode(), headers)
        deferred.addCallback(answered)
        deferred.addErrback(failed)

    @run_in_cassandra_thread
    def _write(self, call_id, leg, account, started_at, values):
        from .models.storage.cassandra import CallRecord, CallRecordByAccount, CallRecordByDay, CallRecordByMonth
        try:
            CallRecord.create(call_id=call_id, leg=leg, account=account, started_at=started_at, **values)
            listed = {name: value for name, value in values.items() if name not in ('qos_summary', 'quality_summary')}   # only in call_records
            month = started_at.strftime('%Y-%m')
            if account:
                CallRecordByAccount.create(account=account, month=month, started_at=started_at, call_id=call_id, leg=leg, **listed)
            CallRecordByDay.create(day=started_at.strftime('%Y-%m-%d'), started_at=started_at, call_id=call_id, leg=leg, account=account, **listed)
            CallRecordByMonth.create(month=month, started_at=started_at, call_id=call_id, leg=leg, account=account, **listed)
        except Exception as e:
            log.warning('Could not write the call record of {} ({}): {}'.format(call_id, leg, cassandra_error(e)))


def encryption_type(stream, active=None):
    """DTLS / SDES / ZRTP for an RTP stream whose encryption is active, else None.
    active=True skips reading encryption.active, which must not be read while
    the stream's media is stopped (only while it runs or from its notifications)."""
    encryption = getattr(stream, 'encryption', None)
    if encryption is None or not (active or getattr(encryption, 'active', False)):
        return None
    kind = str(getattr(encryption, 'type', '') or '').upper()
    for name in ('ZRTP', 'DTLS', 'SDES'):
        if name in kind:
            return name
    return kind or None


def _text(value):
    return value.decode() if isinstance(value, bytes) else str(value)


@implementer(IObserver)
class SessionCallRecord(object):
    """The leg of a SylkServer SIP session, for the applications that answer calls
    themselves (echo, playback, conference): the caller is its account, the
    service or room it called its remote party. It follows the session itself:
    answered at SIPSessionDidStart, ended at SIPSessionDidEnd / SIPSessionDidFail
    (also when the application rejects it before observing it)."""

    def __init__(self, app, session, kind='call', room=None):
        self.session = session
        try:
            caller = '{}@{}'.format(_text(session.remote_identity.uri.user), _text(session.remote_identity.uri.host))
            service = '{}@{}'.format(_text(session.local_identity.uri.user), _text(session.local_identity.uri.host))
            display_name = session.remote_identity.display_name
        except AttributeError:
            caller = service = display_name = None
        if kind == 'bridge' or caller == service:
            # the audio bridge of a video room calls into the room as the room
            # itself: no account takes part, the leg is the room's own
            caller = None
        self.leg = CallLeg(kind, session.call_id, 'incoming', account=caller, remote=service, room=room, app=app)
        self.leg.remote_display = _text(display_name) if display_name else None
        self.leg.call_id = session.call_id
        peer = str(getattr(session, 'peer_address', '') or '')
        if peer:
            ip, _, port = peer.rpartition(':')
            self.leg.client_ip, self.leg.client_port = (ip.strip('[]'), port) if ip else (peer, None)
        user_agent = getattr(session, 'remote_user_agent', None)
        self.leg.user_agent = _text(user_agent) if user_agent else None
        self._live = None
        self._streams = set()
        CallRecords().save(self.leg)
        NotificationCenter().add_observer(self, sender=session)

    def _media(self, encryption=False):
        streams = list(getattr(self.session, 'streams', None) or [])
        if not streams:
            return      # keep what was learned (the streams are gone at the end of some sessions)
        self.leg.media = {stream.type for stream in streams}
        invitation = getattr(self.session, '_invitation', None)
        for name in ('from', 'to'):     # the dialog's tags
            tag = getattr(getattr(invitation, '{}_header'.format(name), None), 'tag', None)
            if tag:
                setattr(self.leg, '{}_tag'.format(name), _text(tag))
        for stream in streams:
            if stream.type not in ('audio', 'video'):
                continue
            remote = self._endpoint(stream, 'remote')
            if remote:
                self.leg.remote_rtp[stream.type] = remote
            local = self._endpoint(stream, 'local')
            if local:
                self.leg.local_rtp[stream.type] = local
        if encryption:
            self.leg.encryption.update({stream.type: kind for stream, kind in ((stream, encryption_type(stream)) for stream in streams) if kind})
        self._loss(streams)

    def _observe_streams(self, streams):
        center = NotificationCenter()
        for stream in streams or ():
            if stream.type in ('audio', 'video') and stream not in self._streams:
                self._streams.add(stream)
                center.add_observer(self, sender=stream)

    def _forget_streams(self):
        center = NotificationCenter()
        for stream in self._streams:
            center.discard_observer(self, sender=stream)
        self._streams.clear()

    def _endpoint(self, stream, side):
        """'ip:port' of a stream's RTP, side 'remote' or 'local', or None while either is unknown.
        The stream's own property first; for the remote side, when its port is not known yet (it
        can be None while the address is), the RTP transport's received and SDP ports, then the
        m= line of the remote SDP."""
        address = getattr(stream, '{}_rtp_address'.format(side), None)
        port = getattr(stream, '{}_rtp_port'.format(side), None)
        if side == 'remote' and (not address or not port):
            transport = getattr(stream, '_rtp_transport', None)
            for suffix in ('received', 'sdp'):
                address = address or getattr(transport, 'remote_rtp_address_{}'.format(suffix), None)
                port = port or getattr(transport, 'remote_rtp_port_{}'.format(suffix), None)
            if not address or not port:
                sdp_address, sdp_port = self._sdp_endpoint(stream)
                address, port = address or sdp_address, port or sdp_port
        if not address or not port:
            return None
        return '{}:{}'.format(_text(address), port)

    def _sdp_endpoint(self, stream):
        """(address, port) of a stream's line in the remote SDP of the session, (None, None) when not there."""
        try:
            sdp = self.session._invitation.sdp.active_remote
            media = sdp.media[stream.index]
        except (AttributeError, IndexError, TypeError):
            return None, None
        if not media.port:
            return None, None
        connection = media.connection if getattr(media, 'connection', None) is not None else getattr(sdp, 'connection', None)
        return (_text(connection.address) if connection is not None else None), media.port

    def _loss(self, streams):
        loss = {}
        for stream in streams:
            if stream.type not in ('audio', 'video'):
                continue
            try:
                received = stream.statistics['rx']['packets']
                lost = stream.statistics['rx']['packets_lost']
            except (TypeError, KeyError, AttributeError):
                continue
            if received + lost > 0:
                loss[stream.type] = round(100.0 * lost / (received + lost), 1)
        if loss:
            self.leg.loss_pct = loss

    def _update(self):
        """Every LIVE_INTERVAL seconds while the session runs: what changed since -- the
        RTP endpoints (known only once ICE completed, which can be after the start)
        and the packet loss so far; encryption enabled later (ZRTP) comes from the
        streams' notifications."""
        previous = (dict(self.leg.remote_rtp), dict(self.leg.local_rtp), dict(self.leg.encryption), dict(self.leg.loss_pct))
        self._media()
        if (self.leg.remote_rtp, self.leg.local_rtp, self.leg.encryption, self.leg.loss_pct) != previous:
            CallRecords().save(self.leg)

    def _start_live(self):
        if self._live is None:
            self._live = LoopingCall(self._update)
            self._live.start(LIVE_INTERVAL, now=False)

    def _stop_live(self):
        if self._live is not None and self._live.running:
            self._live.stop()
        self._live = None

    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, None)
        if handler is not None:
            handler(notification)

    def _NH_SIPSessionDidStart(self, notification):
        self._media(encryption=True)
        self._observe_streams(getattr(self.session, 'streams', None))
        CallRecords().answered(self.leg)
        reactor.callFromThread(self._start_live)

    def _NH_SIPSessionDidRenegotiateStreams(self, notification):
        self._observe_streams(getattr(notification.data, 'added_streams', None))

    def _NH_RTPStreamDidEnableEncryption(self, notification):
        kind = encryption_type(notification.sender, active=True)
        if kind and self.leg.encryption.get(notification.sender.type) != kind:
            self.leg.encryption[notification.sender.type] = kind
            CallRecords().save(self.leg)

    def _NH_SIPSessionDidEnd(self, notification):
        notification.center.remove_observer(self, sender=self.session)
        self._forget_streams()
        reactor.callFromThread(self._stop_live)
        self._media()   # the loss over the whole call
        originator = getattr(notification.data, 'originator', None)
        CallRecords().ended(self.leg, 'ended by {}'.format('the caller' if originator == 'remote' else 'the server') if originator else 'ended')

    def _NH_SIPSessionDidFail(self, notification):
        notification.center.remove_observer(self, sender=self.session)
        self._forget_streams()
        reactor.callFromThread(self._stop_live)
        data = notification.data
        reason = getattr(data, 'reason', None) or getattr(data, 'failure_reason', None) or 'failed'
        CallRecords().ended(self.leg, reason, getattr(data, 'code', None))


class _Discard(object):
    """Body consumer for answers whose body is not needed."""

    def makeConnection(self, transport):
        pass

    def dataReceived(self, data):
        pass

    def connectionLost(self, reason):
        pass
