import random
import uuid

from application.notification import IObserver, NotificationCenter
from application.python import Null
from sipsimple.account.bonjour import BonjourPresenceState
from sipsimple.configuration.settings import SIPSimpleSettings
from sipsimple.core import (SIPURI, FromHeader, Header, Message, Request,
                            Route, RouteHeader, ToHeader)
from sipsimple.lookup import DNSLookup, DNSLookupError
from sipsimple.payloads.imdn import DeliveryNotification, IMDNDocument
from sipsimple.streams.msrp.chat import CPIMParserError, CPIMPayload
from sipsimple.threading.green import run_in_green_thread
from sipsimple.util import ISOTimestamp
from twisted.internet import reactor
from zope.interface import implementer

from sylk.applications import ApplicationLogger, SylkApplication
from sylk.applications.echo.configuration import EchoConfig
from sylk.bonjour import BonjourService
from sylk.configuration import ServerConfig, SIPConfig
from sylk.rtpstatistics import RTPStatisticsLogger

log = ApplicationLogger(__package__)


def format_identity(identity):
    if identity.display_name:
        return '%s <sip:%s@%s>' % (identity.display_name, identity.uri.user, identity.uri.host)
    else:
        return 'sip:%s@%s' % (identity.uri.user, identity.uri.host)


def format_user_agent(user_agent):
    if isinstance(user_agent, bytes):
        user_agent = user_agent.decode(errors='replace')
    return str(user_agent).strip() if user_agent else 'unknown'


def strip_sip_prefix(uri):
    uri = str(uri)
    for prefix in ('sip:', 'sips:'):
        if uri.startswith(prefix):
            return uri[len(prefix):]
    return uri


class EchoApplication(SylkApplication):
    def __init__(self):
        self.bonjour_services = set()

    def start(self):
        if ServerConfig.enable_bonjour:
            application_map = dict((item.split(':')) for item in ServerConfig.application_map)
            for uri, app in application_map.items():
                if app == 'echo':
                    service = BonjourService(service='sipuri', name='Echo Test', uri_user=uri, is_focus=False)
                    service.start()
                    service.presence_state = BonjourPresenceState('available', 'Call me to test your client')
                    self.bonjour_services.add(service)

    def stop(self):
        for service in self.bonjour_services:
            service.stop()
        self.bonjour_services.clear()

    def incoming_session(self, session):
        peer = '%s:%s' % (session.transport, session.peer_address)
        caller = '%s@%s' % (session.remote_identity.uri.user, session.remote_identity.uri.host)
        user_agent = format_user_agent(session.remote_user_agent)
        destination = '%s@%s' % (session.local_identity.uri.user, session.local_identity.uri.host)
        log.info('Session %s from %s %s (%s) to %s' % (session.call_id, caller, peer, user_agent, destination))
        audio_streams = [stream for stream in session.proposed_streams if stream.type=='audio']
        chat_streams = [stream for stream in session.proposed_streams if stream.type=='chat']
        if not audio_streams and not chat_streams:
            log.info('Session %s from %s rejected: invalid media, only RTP audio and MSRP chat are supported' % (session.call_id, caller))
            session.reject(488)
            return
        if audio_streams:
            session.send_ring_indication()

        handler = EchoHandler(session, audio_streams[0] if audio_streams else None, chat_streams[0] if chat_streams else None)
        handler.run()

    def incoming_subscription(self, request, data):
        request.reject(405)

    def incoming_referral(self, request, data):
        request.reject(405)

    def incoming_message(self, request, data):
        content_type = data.headers.get('Content-Type', Null).content_type
        from_header = data.headers.get('From', Null)
        to_header = data.headers.get('To', Null)

        if Null in (content_type, from_header, to_header):
            request.answer(400)
            return

        if not data.body:
            log.warning('SIP message from %s to %s rejected: empty body' % (from_header.uri, '%s@%s' % (to_header.uri.user, to_header.uri.host)))
            request.answer(400)
            return

        cpim_message = None
        if content_type == 'message/cpim':
            try:
                cpim_message = CPIMPayload.decode(data.body)
            except (CPIMParserError, UnicodeDecodeError):  # TODO: fix decoding in sipsimple
                log.warning('SIP message from %s to %s rejected: CPIM parse error' % (from_header.uri, '%s@%s' % (to_header.uri.user, to_header.uri.host)))
                request.answer(400)
                return
            else:
                content_type = cpim_message.content_type

        log.info('received SIP message (%s) from %s to %s' % (content_type, from_header.uri, '%s@%s' % (to_header.uri.user, to_header.uri.host)))

        request.answer(200)

        message_handler = MessageHandler(log)
        message_handler.incoming_message(data, content_type=content_type, cpim_message=cpim_message)


@implementer(IObserver)
class EchoHandler(object):

    def __init__(self, session, audio_stream, chat_stream):
        self.session = session
        self.caller = '%s@%s' % (session.remote_identity.uri.user, session.remote_identity.uri.host)
        self.audio_stream = audio_stream
        self.chat_stream = chat_stream

        self.end_timer = None
        self.stats_logger = None
        self.cdr = None

    def run(self):
        from sylk.applications.webrtcgateway.cdr import SessionCallRecord
        self.cdr = SessionCallRecord('echo', self.session)
        notification_center = NotificationCenter()
        notification_center.add_observer(self, sender=self.session)

        streams = []
        if self.audio_stream is not None:
            streams.append(self.audio_stream)
        if self.chat_stream is not None:
            streams.append(self.chat_stream)
        reactor.callLater(2 if self.audio_stream is not None else 0, self._accept_session, self.session, streams)

    def _accept_session(self, session, streams):
        if session.state == 'incoming':
            session.accept(streams)

    def _log_audio_stream(self, stream):
        encryption = stream.encryption.type if stream.encryption.active else 'unencrypted'
        log.info('Session %s audio stream codec %s: %s:%d <-> %s:%d (%s)' % (self.session.call_id, stream.codec,
                                                                             stream.local_rtp_address, stream.local_rtp_port,
                                                                             stream.remote_rtp_address, stream.remote_rtp_port,
                                                                             encryption))

    def _make_audio_stream_echo(self, stream):
        if stream.producer_slot is not None and stream.consumer_slot is not None:
            # TODO: handle slot changes
            stream.bridge.remove(stream.device)
            stream.mixer.connect_slots(stream.producer_slot, stream.consumer_slot)

    def _start_statistics(self):
        if self.stats_logger is not None or self.session is None:
            return
        EchoConfig.read()
        self.stats_logger = RTPStatisticsLogger.start_for(self.session, self.caller,
                                                          EchoConfig.rtp_statistics_enabled,
                                                          EchoConfig.rtp_statistics_log,
                                                          EchoConfig.rtp_statistics_interval, log)

    def _cleanup(self):
        if self.stats_logger is not None:
            self.stats_logger.stop()
            self.stats_logger = None

        notification_center = NotificationCenter()

        notification_center.remove_observer(self, sender=self.session)
        self.session = None

        if self.audio_stream is not None:
            notification_center.discard_observer(self, sender=self.audio_stream)
            self.audio_stream = None

        if self.chat_stream is not None:
            notification_center.discard_observer(self, sender=self.chat_stream)
            self.chat_stream = None

        if self.end_timer is not None and self.end_timer.active():
            self.end_timer.cancel()
        self.end_timer = None

    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_SIPSessionDidStart(self, notification):
        session = notification.sender
        try:
            audio_stream = next(stream for stream in session.streams if stream.type == 'audio')
        except StopIteration:
            audio_stream = None
        try:
            chat_stream = next(stream for stream in session.streams if stream.type == 'chat')
        except StopIteration:
            chat_stream = None
        log.info('Session %s from %s started' % (session.call_id, self.caller))
        if audio_stream is not None:
            self._log_audio_stream(audio_stream)
            self._make_audio_stream_echo(audio_stream)
            notification.center.add_observer(self, sender=audio_stream)
            self._start_statistics()
        self.audio_stream = audio_stream
        if chat_stream is not None:
            notification.center.add_observer(self, sender=chat_stream)
        self.chat_stream = chat_stream
        self.end_timer = reactor.callLater(600, self.session.end)

    def _NH_SIPSessionDidEnd(self, notification):
        session = notification.sender
        log.info('Session %s from %s ended' % (session.call_id, self.caller))
        self._cleanup()

    def _NH_SIPSessionDidFail(self, notification):
        session = notification.sender
        log.info('Session %s failed from %s' % (session.call_id, format_identity(session.remote_identity)))
        self._cleanup()

    def _NH_SIPSessionNewProposal(self, notification):
        if notification.data.originator == 'remote':
            session = notification.sender
            audio_streams = [stream for stream in notification.data.proposed_streams if stream.type=='audio']
            chat_streams = [stream for stream in notification.data.proposed_streams if stream.type=='chat']
            if not audio_streams and not chat_streams:
                session.reject_proposal()
                return
            streams = [streams[0] for streams in (audio_streams, chat_streams) if streams]
            session.accept_proposal(streams)

    def _NH_SIPSessionDidRenegotiateStreams(self, notification):
        session = notification.sender
        for stream in notification.data.added_streams:
            notification.center.add_observer(self, sender=stream)
            log.info('Session %s from %s has added %s' % (session.call_id, self.caller, stream.type))
            if stream.type == 'audio':
                self._log_audio_stream(stream)
                self._make_audio_stream_echo(stream)
                self.audio_stream = stream
                self._start_statistics()
            elif stream.type == 'chat':
                self.chat_stream = stream

        for stream in notification.data.removed_streams:
            notification.center.remove_observer(self, sender=stream)
            log.info('Session %s from %s has removed %s' % (session.call_id, self.caller, stream.type))
            if stream.type == 'audio':
                self.audio_stream = None
            elif stream.type == 'chat':
                self.chat_stream = None

        if not session.streams:
            log.info('Session %s from %s has removed all streams, session will be terminated' % (session.call_id, self.caller))
            session.end()

    def _NH_SIPSessionTransferNewIncoming(self, notification):
        notification.sender.reject_transfer(403)

    def _NH_AudioStreamGotDTMF(self, notification):
        log.info('Session %s from %s received DTMF: %s' % (self.session.call_id, self.caller, notification.data.digit))

    def _NH_ChatStreamGotMessage(self, notification):
        stream = notification.sender
        message = notification.data.message
        stream.msrp_session.send_report(notification.data.chunk, 200, 'OK')
        stream.send_message(message.content, message.content_type)


@implementer(IObserver)
class MessageHandler(object):

    def __init__(self, log=None):
        self.resolver = DNSLookup()
        if log is None:
            log = ApplicationLogger(self.__class__.__module__.split('.')[0])
        self.log = log
        self.from_header = None
        self.to_header = None
        self.content_type = None
        self.body = None
        self.disposition = None
        self.message_id = None

    def _lookup_sip_target_route(self, uri):
        proxy = SIPConfig.outbound_proxy
        if proxy is not None:
            sip_uri = SIPURI(host=proxy.host, port=proxy.port, parameters={'transport': proxy.transport})
        else:
            sip_uri = SIPURI.parse('sip:%s' % uri)

        settings = SIPSimpleSettings()
        try:
            routes = self.resolver.lookup_sip_proxy(sip_uri, settings.sip.transport_list).wait()
        except DNSLookupError as e:
            raise DNSLookupError('DNS lookup error: {exception!s}'.format(exception=e))
        if not routes:
            raise DNSLookupError('DNS lookup error: no results found')

        route = random.choice([r for r in routes if r.transport == routes[0].transport])
        self.log.info('DNS lookup for SIP message proxy for {} yielded {}'.format(strip_sip_prefix(uri), strip_sip_prefix(route)))
        return route

    def handle_incoming_message(self):
        if self.content_type in ('text/plain', 'text/html'):
            if self.disposition:
                self.imdn_message()
            self.echo_message()

    def incoming_message(self, data, content_type=None, cpim_message=None):
        self.content_type = content_type if content_type is not None else data.headers.get('Content-Type', Null).content_type
        self.from_header = data.headers.get('From', Null)
        self.to_header = data.headers.get('To', Null)
        if cpim_message:
            self.body = cpim_message.content if isinstance(cpim_message.content, str) else cpim_message.content.decode()
            self.content_type = cpim_message.content_type
            self.disposition = next(([item.strip() for item in header.value.split(',')] for header in cpim_message.additional_headers if header.name == 'Disposition-Notification'), None)
            self.message_id = next((header.value for header in cpim_message.additional_headers if header.name == 'Message-ID'), str(uuid.uuid4()))
        else:
            self.body = data.body
            self.content_type = content_type if content_type is not None else data.headers.get('Content-Type', Null).content_type

        self.timestamp = str(cpim_message.timestamp) if cpim_message is not None and cpim_message.timestamp is not None else str(ISOTimestamp.now())
        self.log.debug(f'Incoming {self.content_type} message {self.message_id} from {strip_sip_prefix(self.from_header.uri)} to {strip_sip_prefix(self.to_header.uri)}')
        self.handle_incoming_message()


    @run_in_green_thread
    def _send_message(self, to_header, from_header, content, content_type, route, observe=True):
        from_uri = SIPURI.parse('%s' % from_header.uri)
        to_uri = SIPURI.parse('%s' % to_header.uri)
        headers = [Header('X-Sylk-To-Sip', 'yes')]
        message_request = Message(FromHeader(from_uri),
                                  ToHeader(to_uri),
                                  RouteHeader(route.uri),
                                  content_type,
                                  content,
                                  extra_headers=headers)
        if observe:
            notification_center = NotificationCenter()
            notification_center.add_observer(self, sender=message_request)
        message_request.send()

    @run_in_green_thread
    def echo_message(self):
        to_uri = self.from_header.uri
        route = self._lookup_sip_target_route(to_uri)
        if not route:
            log.error("No route found for echo message to %s" % strip_sip_prefix(to_uri))
            return

        self.log.info("Echo message to %s using proxy %s" % (strip_sip_prefix(to_uri), strip_sip_prefix(route)))

        content = self.body
        if self.content_type == 'text/plain':
            content = content.replace('\r\n', '\n').replace('\r', '')
            content = "\n".join([f">> {line}" for line in content.split('\n')])

        content = f"Echo:\n{content}"

        # Swap from and to since it is a reply
        self._send_message(self.from_header, self.to_header, content, self.content_type, route)

    @run_in_green_thread
    def imdn_message(self):
        if not self.disposition or 'positive-delivery' not in self.disposition:
            return

        notification = DeliveryNotification('delivered')
        to_uri = self.from_header.uri
        content = IMDNDocument.create(message_id=self.message_id, datetime=self.timestamp, recipient_uri=to_uri, notification=notification)

        route = self._lookup_sip_target_route(to_uri)
        if not route:
            log.error("No route found for imdn message to %s" % strip_sip_prefix(to_uri))
            return

        self.log.debug('sending IMDN delivered for message {id} to {uri}'.format(id=self.message_id, uri=strip_sip_prefix(to_uri)))

        # Swap from and to since it is a reply
        self._send_message(self.from_header, self.to_header, content, IMDNDocument.content_type, route, observe=False)

    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_SIPMessageDidSucceed(self, notification):
        notification_center = NotificationCenter()
        notification_center.remove_observer(self, sender=notification.sender)
        self.log.info('Echo message was accepted by remote party')

    def _NH_SIPMessageDidFail(self, notification):
        notification_center = NotificationCenter()
        notification_center.remove_observer(self, sender=notification.sender)
        data = notification.data
        reason = data.reason.decode() if isinstance(data.reason, bytes) else data.reason
        self.log.warning('Could not deliver echo message %s (%s)' % (reason, data.code))

