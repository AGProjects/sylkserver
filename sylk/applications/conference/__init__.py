
import os
import re
import shutil

from collections import defaultdict

from application.notification import IObserver, NotificationCenter
from application.python import Null
from eventlib import proc
from sipsimple.account.bonjour import BonjourPresenceState
from sipsimple.audio import WavePlayer, WavePlayerError
from sipsimple.configuration.settings import SIPSimpleSettings
from sipsimple.core import SIPURI, SIPCoreError
from sipsimple.core import Header, FromHeader, ToHeader, SubjectHeader
from sipsimple.lookup import DNSLookup
from sipsimple.streams import MediaStreamRegistry
from sipsimple.threading import run_in_twisted_thread
from sipsimple.threading.green import run_in_green_thread
from twisted.internet import reactor
from zope.interface import implementer

from sylk.accounts import DefaultAccount
from sylk.applications import SylkApplication
from sylk.applications.conference.admin_web import AdminWebHandler
from sylk.applications.conference.audio_level_udp import LevelUDPServer
from sylk.applications.conference.configuration import get_room_config, ConferenceConfig
from sylk.applications.conference.logger import log
from sylk.payloads import conference_info_extensions as _payloads  # noqa: F401 -- registers conference-info+xml extensions on import
from sylk.applications.conference.registrar import RoomRegistrar
from sylk.applications.conference.room import Room
from sylk.audio import conference_room_key, new_room_stereo, offer_wants_stereo, prepare_conference_stream, room_modes
from sylk.applications.conference.web import ConferenceWeb
from sylk.bonjour import BonjourService
from sylk.configuration import ServerConfig, ThorNodeConfig
from sylk.session import Session, IllegalStateError
from sylk.web import server as web_server


def _uri_field(value):
    """Helper: SIPURI.user/.host may be bytes or str depending on call path."""
    if isinstance(value, bytes):
        return value.decode()
    return value


def _parse_media_csv(value):
    """Parse a `media=<csv>` parameter value into a normalised set of
    sipsimple stream type names. `msrp` and `text` are mapped to `chat`
    (the sipsimple stream registry name). Empty result is returned as
    None so callers can distinguish "no restriction" from "no valid
    items". Accepts either str or bytes input.
    """
    if value is None:
        return None
    if isinstance(value, bytes):
        try:
            value = value.decode()
        except Exception:
            return None
    value = str(value).strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]     # a list needs quoting in a header parameter: media="audio,chat"
    items = set()
    for token in value.split(','):
        token = token.strip().lower()
        if not token:
            continue
        if token in ('msrp', 'text'):
            token = 'chat'
        items.add(token)
    return items or None


_VIDEO_ROOM_PROTOCOLS = ('sylkrtc',)


def _parse_video_room(value):
    """The protocol of a Refer-To `video-room` parameter (how the room's
    video is reached, e.g. `sylkrtc`), or None when absent or unknown (it
    goes into a header of the INVITE as is)."""
    if value is None:
        return None
    if isinstance(value, bytes):
        try:
            value = value.decode()
        except Exception:
            return None
    value = str(value).strip().strip('"').strip().lower()
    return value if value in _VIDEO_ROOM_PROTOCOLS else None


def _refer_destination_eligible_for_eviction(refer_to_uri):
    """Decide whether a REFER ;method=INVITE target should be tagged
    for anti-fraud eviction tracking, based on the configured
    ConferenceConfig.inviter_eviction_destinations pattern:

        pstn (default) — user part starts with `0` or `+`. Outbound
                         PSTN calls, where the inviter's account is
                         actually billed for termination minutes.
        sip            — anything that is NOT a PSTN-shaped user
                         (i.e. SIP / WebRTC URIs). Useful when SIP
                         trunks also bill per leg and PSTN-only is
                         too narrow.
        all            — every Refer-To destination, no filtering.

    Unrecognised values fall back to `pstn` so a typo in the config
    file never silently widens the protection scope. Returns False
    when the URI's user part can't be derived (defensive — we'd
    rather under-track than mis-track on a malformed URI).
    """
    try:
        user = refer_to_uri.user
        user = user.decode() if isinstance(user, bytes) else (user or '')
        user = user.strip()
    except Exception:
        return False
    if not user:
        return False
    pattern = getattr(ConferenceConfig, 'inviter_eviction_destinations', 'pstn')
    pattern = str(pattern or 'pstn').strip().lower()
    is_pstn = user.startswith(('0', '+'))
    if pattern == 'all':
        return True
    if pattern == 'sip':
        return not is_pstn
    # 'pstn' and any unrecognised value
    return is_pstn


class _RoomTargetURI(object):
    """Minimal user@host carrier with .user/.host as plain strings.

    SIPURI.parse(...) and SIPURI(user=..., host=...) both yield objects whose
    .user/.host attributes are bytes in this build of sipsimple, which breaks
    `'%s@%s' % (uri.user, uri.host)` formatting (it produces "b'…'@b'…'").
    The session.request_uri objects that arrive via real SIP parsing have
    these attributes as strings, which is what ConferenceApplication.get_room,
    validate_acl, and _NH_SIPSessionDidEnd assume. We only need .user and
    .host here, so a tiny proxy is the safest fix.
    """

    def __init__(self, user, host):
        self.user = user
        self.host = host

    def __repr__(self):
        return '<_RoomTargetURI %s@%s>' % (self.user, self.host)


class ACLValidationError(Exception): pass

class RoomNotFoundError(Exception): pass


@implementer(IObserver)
class ConferenceApplication(SylkApplication):

    def __init__(self):
        self._rooms = {}
        # room_uri_str -> set of id(session) for calls that have passed the
        # per-room limit check but not yet been added to Room.sessions. Counted
        # alongside the room's live sessions so a burst of INVITEs arriving
        # within the accept delay can't all slip past the cap. Entries are
        # cleared when the session joins the room, ends, or fails.
        self._pending_room_joins = defaultdict(set)
        self.invited_participants_map = {}
        # Maps (selector_uri_str, caller_from_uri_str) -> real room_uri_str.
        # Populated when a caller is routed through the conference selector IVR;
        # used so in-dialog SUBSCRIBE requests for the selector URI can be
        # routed to the actual room the caller joined.
        self._selector_redirects = {}
        # Owns sipsimple Accounts that register conference rooms at foreign
        # SIP domains; consulted in incoming_session / incoming_subscription
        # to route inbound traffic for the registered AOR into the
        # matching room.
        self.registrar = RoomRegistrar()
        self.bonjour_focus_service = Null
        self.bonjour_room_service = Null
        self.web = Null
        self.admin_web = Null

    @property
    def admin_url(self):
        """Base URL of the conference admin web API, e.g. http://192.168.1.10:10889.

        Computed from ConferenceConfig.http_management_interface. Returns
        None when the admin API is disabled (interface unset) or the
        handler has not been started.
        """
        if self.admin_web is Null or self.admin_web is None:
            return None
        addr = ConferenceConfig.http_management_interface
        if not addr:
            return None
        host, port = addr
        # 0.0.0.0 / :: aren't a useful base for an externally-published URL.
        # Best-effort upgrade to a routable private IP.
        if host in ('0.0.0.0', '::', ''):
            from sylk.applications.conference.configuration import pick_default_admin_ip
            host = pick_default_admin_ip()
        return 'http://%s:%d' % (host, port)

    def start(self):
        self.web = ConferenceWeb(self)
        web_server.register_resource(b'conference', self.web.resource)

        # Administrative HTTP API — separate listener bound to the host:port
        # configured in ConferenceConfig.http_management_interface. Provides
        # per-room audio level publishing and accepts mute/kick commands.
        # If http_management_interface is empty the handler will no-op.
        self.admin_web = AdminWebHandler(self)
        self.admin_web.start()

        # UDP server for cross-host real-time audio-level streaming. Its
        # listen address is published in every conference-info NOTIFY
        # (on the bridge participant's User element); webrtcgateways
        # running on other hosts subscribe by datagram.
        LevelUDPServer().start()

        # We listen to SIPSessionNewIncoming directly so we can capture the
        # original INVITE headers on the session. The application loader only
        # passes us the Session object via incoming_session(session), which
        # doesn't expose arbitrary headers. Registering here, before the
        # loader installs its own observer, means our handler runs first.
        NotificationCenter().add_observer(self, name='SIPSessionNewIncoming')

        # Per-room SIP REGISTER at foreign domains. Reads conference.ini,
        # creates one sipsimple Account per section with `registrar_uri`
        # set, and keeps each registration alive perpetually. Inbound
        # calls hitting the registered Contact are routed into the room
        # via `self.registrar.room_for_inbound(...)` in incoming_session.
        try:
            self.registrar.start()
        except Exception:
            log.exception('Conference registrar failed to start')

        # cleanup old files
        for path in (ConferenceConfig.file_transfer_dir, ConferenceConfig.screensharing_images_dir):
            try:
                shutil.rmtree(path)
            except EnvironmentError:
                pass

        if ServerConfig.enable_bonjour and ServerConfig.default_application == 'conference':
            self.bonjour_focus_service = BonjourService(service='sipfocus')
            self.bonjour_focus_service.start()
            log.info("Bonjour publication started for service 'sipfocus'")
            self.bonjour_room_service = BonjourService(service='sipuri', name='Conference Room', uri_user='conference')
            self.bonjour_room_service.start()
            self.bonjour_room_service.presence_state = BonjourPresenceState('available', 'No participants')
            log.info("Bonjour publication started for service 'sipuri'")

    def stop(self):
        try:
            NotificationCenter().remove_observer(self, name='SIPSessionNewIncoming')
        except KeyError:
            pass
        try:
            self.registrar.stop()
        except Exception:
            log.exception('Conference registrar failed to stop cleanly')
        if self.admin_web is not Null:
            try:
                self.admin_web.stop()
            except Exception:
                log.exception('Conference admin API failed to stop cleanly')
            self.admin_web = Null
        try:
            LevelUDPServer().stop()
        except Exception:
            log.exception('Audio-level UDP server failed to stop cleanly')
        self.bonjour_focus_service.stop()
        self.bonjour_room_service.stop()

    def _NH_SIPSessionNewIncoming(self, notification):
        # Stash the INVITE headers on the session so incoming_session() can
        # inspect them. The application loader fires our incoming_session
        # synchronously in this notification fan-out, but its handler is
        # decorated @run_in_twisted_thread (so deferred), while ours is sync —
        # we therefore run first within the notification post and the session
        # has the attribute set by the time incoming_session is invoked.
        notification.sender._sylk_invite_headers = notification.data.headers

    def get_room(self, uri, create=False):
        room_uri = '%s@%s' % (uri.user, uri.host)
        try:
            room = self._rooms[room_uri]
        except KeyError:
            if create:
                room = Room(room_uri)
                self._rooms[room_uri] = room
                return room
            else:
                raise RoomNotFoundError
        else:
            return room

    def remove_room(self, uri):
        room_uri = '%s@%s' % (uri.user, uri.host)
        self._rooms.pop(room_uri, None)
        if not self._pending_room_joins.get(room_uri):
            room_modes.clear(room_uri)

    def _set_room_audio(self, session, stream, room_uri):
        """The audio of a participant, before it is accepted. A room that neither exists nor is being joined takes
        its mode from its conference.ini section (stereo = True) or from this offer: stereo when it asks for stereo
        Opus (and the SDK has stereo audio), mono otherwise; the mode holds for the room's life. The stream goes on the room's mixer, stereo or mono. A stereo room takes
        mono participants too: they join mono (the stereo bridge converts them)."""
        room_uri_str = '%s@%s' % (room_uri.user, room_uri.host)
        key = conference_room_key(room_uri_str)
        try:
            remote_sdp = session._invitation.sdp.proposed_remote
        except Exception:
            remote_sdp = None
        wants_stereo = offer_wants_stereo(remote_sdp)
        stereo = room_modes.get(key)
        if stereo is None:
            stereo = new_room_stereo(room_uri_str, remote_sdp)
            room_modes.set(key, stereo)
            if stereo:
                log.info('Room %s - stereo audio, %s session %s' % (room_uri_str.partition('@')[0], 'as asked by' if wants_stereo else 'by configuration, made by', session.call_id))
            elif wants_stereo:
                log.warning('Room %s - session %s asks for stereo: needs python3-sipsimple 5.7 (stereo audio), the room is mono' % (room_uri_str.partition('@')[0], session.call_id))
        elif stereo and not wants_stereo:
            log.info('Room %s - session %s joins the stereo room in mono' % (room_uri_str.partition('@')[0], session.call_id))
        prepare_conference_stream(stream, key, stereo)

    def _release_room_audio(self, room_uri):
        """A room mode set by a call that never made the room (it failed, or was cancelled before it was accepted):
        dropped once no room and no other pending call holds it."""
        room_uri_str = '%s@%s' % (room_uri.user, room_uri.host)
        if room_uri_str not in self._rooms and not self._pending_room_joins.get(room_uri_str):
            room_modes.clear(room_uri_str)

    # --- per-room call limit ------------------------------------------------

    def _room_call_count(self, room_uri_str):
        """Current load for a room: live sessions plus accepted-but-not-yet-
        joined calls held in the pending set."""
        room = self._rooms.get(room_uri_str)
        live = len(room.sessions) if room is not None else 0
        return live + len(self._pending_room_joins.get(room_uri_str, ()))

    def _track_pending_room_join(self, session, room_uri_str):
        self._pending_room_joins[room_uri_str].add(id(session))
        session._sylk_pending_room = room_uri_str

    def _clear_pending_room_join(self, session):
        room_uri_str = getattr(session, '_sylk_pending_room', None)
        if room_uri_str is None:
            return
        pending = self._pending_room_joins.get(room_uri_str)
        if pending is not None:
            pending.discard(id(session))
            if not pending:
                self._pending_room_joins.pop(room_uri_str, None)
        session._sylk_pending_room = None

    # --- conference selector redirects --------------------------------------
    #
    # When the IVR hands a session off, we remember which room each caller
    # actually landed in, keyed by (selector_uri, caller_from_uri). This lets
    # in-dialog SUBSCRIBE requests (which still carry the selector URI in the
    # Request-URI / To header) find the right room.

    @staticmethod
    def _uri_key(uri):
        return '%s@%s' % (_uri_field(uri.user), _uri_field(uri.host))

    def register_selector_redirect(self, session, target_uri):
        selector_key = self._uri_key(session.request_uri)
        from_key = str(session.remote_identity.uri)
        target_key = self._uri_key(target_uri)
        self._selector_redirects[(selector_key, from_key)] = target_key
        log.info('select_conference: session %s redirect registered %s/%s -> %s' %
                 (session.call_id, selector_key, from_key, target_key))

    def unregister_selector_redirect(self, session):
        selector_key = self._uri_key(session.request_uri)
        from_key = str(session.remote_identity.uri)
        self._selector_redirects.pop((selector_key, from_key), None)

    def _lookup_selector_redirect(self, request_uri, from_uri):
        if request_uri is Null or from_uri is Null:
            return None
        try:
            selector_key = self._uri_key(request_uri)
        except AttributeError:
            return None
        target_key = self._selector_redirects.get((selector_key, str(from_uri)))
        if target_key is None:
            return None
        return self._rooms.get(target_key)

    def validate_acl(self, room_uri, from_uri):
        room_uri = '%s@%s' % (room_uri.user, room_uri.host)
        cfg = get_room_config(room_uri)
        if cfg.access_policy == 'allow,deny':
            if cfg.allow.match(from_uri) and not cfg.deny.match(from_uri):
                return
            raise ACLValidationError
        else:
            if cfg.deny.match(from_uri) and not cfg.allow.match(from_uri):
                raise ACLValidationError

    @staticmethod
    def _should_disable_moh(session):
        """Decide whether the INVITE asks for MoH to be off in its room.

        Only checks ConferenceConfig.moh_disable_header — when set, an INVITE
        carrying that header with body 'Yes' (case-insensitive) disables MoH
        for the room the caller joins. The global / per-room
        `disable_music_on_hold` setting is already honored by the room config
        itself; this helper only deals with the per-INVITE header override.
        """
        header_name = ConferenceConfig.moh_disable_header
        if not header_name:
            return False
        headers = getattr(session, '_sylk_invite_headers', None) or {}
        h = headers.get(header_name)
        if h is None:
            return False
        body = getattr(h, 'body', h)
        if isinstance(body, bytes):
            try:
                body = body.decode()
            except Exception:
                return False
        return str(body).strip().lower() == 'yes'

    @staticmethod
    def _is_audio_bridge_session(session):
        """Return True if the INVITE's Contact URI carries the configured
        `;app=<ConferenceConfig.audio_bridge_app_param>` marker.

        The bridge places the marker on its Contact URI. URI parameter
        keys/values may be either str or bytes (sipsimple's SIPURI uses
        bytes on Python 3); both forms are handled. When
        `ConferenceConfig.audio_bridge_app_param` is empty, detection is
        disabled entirely and this returns False for every session.
        """
        expected = ConferenceConfig.audio_bridge_app_param
        if not expected:
            return False
        expected = str(expected).strip().lower()

        inv = getattr(session, '_invitation', None)
        if inv is None:
            return False
        contact_hdr = getattr(inv, 'remote_contact_header', None)
        if contact_hdr is None:
            return False
        contact_uri = getattr(contact_hdr, 'uri', None)
        if contact_uri is None:
            return False
        params = getattr(contact_uri, 'parameters', None) or {}
        for k, v in params.items():
            try:
                key = k.decode() if isinstance(k, bytes) else k
                val = v.decode() if isinstance(v, bytes) else v
            except Exception:
                continue
            if str(key).strip().lower() == 'app' and \
               str(val).strip().lower() == expected:
                return True
        return False

    @staticmethod
    def _is_videoroom_gateway_session(session):
        """Return True when the INVITE was placed by the webrtcgateway on
        behalf of a WebRTC participant.

        The gateway opens each WebRTC participant's conference chat leg under
        that participant's own real AoR (so the participant shows up as itself
        in the roster), which makes the leg indistinguishable from a native
        SIP phone by URI alone. It does, however, tag every such leg with an
        `X-Sylk-App: conference` header (added in VideoroomChatHandler.start to
        make application selection on the focus deterministic); no native SIP
        phone sends that header. We latch onto it here so the room can later
        recognise the gateway leg's conference-info subscription and feed it
        the full roster — including the audio-bridge User whose
        agp-conf:audio_levels_udp_endpoint / admin_endpoint_token the gateway
        needs to subscribe to the focus's real-time audio-level UDP stream.
        """
        headers = getattr(session, '_sylk_invite_headers', None) or {}
        h = headers.get('X-Sylk-App')
        if h is None:
            return False
        body = getattr(h, 'body', h)
        if isinstance(body, bytes):
            try:
                body = body.decode()
            except Exception:
                return False
        return str(body).strip().lower() == 'conference'

    def incoming_session(self, session):
        peer = '%s:%s' % (session.transport, session.peer_address)
        proposed_media = '+'.join(sorted(set(stream.type for stream in session.proposed_streams))) or 'none'
        log.info('Session %s from %s: %s -> %s (media: %s)' % (session.call_id, peer, session.remote_identity.uri, session.local_identity.uri, proposed_media))
        settings = SIPSimpleSettings()

        # Decide MoH disable up front while we still have easy access to the
        # invite headers. The flag is carried on the session and consumed when
        # the room is created in _NH_SIPSessionDidStart / IVR handoff. The
        # global default (ConferenceConfig.disable_music_on_hold) and any
        # per-room override come from RoomConfig and apply automatically.
        if self._should_disable_moh(session):
            session._sylk_disable_moh = True
            log.info('Session %s: music-on-hold disabled by %r header' %
                     (session.call_id, ConferenceConfig.moh_disable_header))

        # An incoming SIP-Janus audio bridge identifies itself by adding
        # `;app=<ConferenceConfig.audio_bridge_app_param>` to its Contact
        # URI. For these calls we (a) skip the 4-second human-ringback
        # delay (and the 180 Ringing entirely) before 200 OK and (b) force
        # MoH off — the bridge is just shoveling RTP between Janus and a
        # SIP UA, not a human who wants pleasantries.
        if self._is_audio_bridge_session(session):
            session._sylk_audio_bridge = True
            session._sylk_disable_moh = True

        # The webrtcgateway opens each WebRTC participant's conference chat leg
        # under that participant's real AoR, tagged with `X-Sylk-App: conference`.
        # Flag those legs so the room serves their conference-info subscription
        # the full roster (audio bridge included) rather than the bridge-stripped
        # SIP-only variant — the gateway needs the bridge User to learn the
        # audio-level UDP endpoint and subscribe to it.
        if self._is_videoroom_gateway_session(session):
            session._sylk_from_gateway = True

        # Its call detail record (one leg, following the session by itself):
        # 'bridge' for the audio bridge, 'chat' for the chat leg of a WebRTC
        # video room participant (sharing its Call-ID with that participant's
        # videoroom leg), 'conference' for a participant. Written before any
        # rejection below, so refused calls are recorded too.
        from sylk.applications.webrtcgateway.cdr import SessionCallRecord
        if getattr(session, '_sylk_audio_bridge', False):
            kind = 'bridge'
        elif getattr(session, '_sylk_from_gateway', False):
            kind = 'chat'
        else:
            kind = 'conference'
        try:
            room_text = '%s@%s' % (_uri_field(session.request_uri.user), _uri_field(session.request_uri.host))
        except Exception:
            room_text = None
        session._sylk_cdr = SessionCallRecord('conference', session, kind=kind, room=room_text)

        audio_streams = [stream for stream in session.proposed_streams if stream.type=='audio']
        chat_streams = [stream for stream in session.proposed_streams if stream.type=='chat']
        transfer_streams = [stream for stream in session.proposed_streams if stream.type=='file-transfer']
        # Conference rooms never negotiate OTR over their MSRP chat streams. OTR
        # is a 1-to-1 end-to-end feature; in a multiparty room the focus is the
        # MSRP endpoint, so OTR with the focus is meaningless and would garble
        # the messages the focus relays to other participants. The SDK
        # auto-starts OTR on MediaStreamDidStart when stream.start_otr is True
        # (the default), so disable it per chat stream here.
        for stream in chat_streams:
            stream.start_otr = False
        if not audio_streams and not chat_streams and not transfer_streams:
            log.info('Session %s rejected: invalid media' % session.call_id)
            session.reject(488)
            return
        audio_stream = audio_streams[0] if audio_streams else None
        chat_stream = chat_streams[0] if chat_streams else None
        transfer_stream = transfer_streams[0] if transfer_streams else None

        # Registered-room routing. If the INVITE arrived because we have a
        # REGISTER binding at a foreign domain (PSTN gateway, third-party
        # SIP provider) whose AOR matches the INVITE's Request-URI / To
        # header, redirect the caller into the room that owns that
        # registration. The Request-URI on inbound calls is the Contact
        # we registered (sip:<aor-user>@<our-sylk-ip>) on some registrars,
        # or still the foreign AOR on others; the To header always carries
        # the original AOR. Check both. ACL is then evaluated against the
        # ROOM URI rather than the registered AOR.
        invite_headers = getattr(session, '_sylk_invite_headers', None) or {}
        to_header = invite_headers.get('To') if invite_headers else None
        to_uri = getattr(to_header, 'uri', None) if to_header is not None else None
        registered_room = self.registrar.room_for_inbound(session.request_uri, to_uri)
        if registered_room is not None:
            user, _, host = registered_room.partition('@')
            target_uri = _RoomTargetURI(user=user, host=host)
            session._sylk_conference_target_uri = target_uri
            log.info('Session %s: routed via registration to room %s' %
                     (session.call_id, registered_room))

        # Detect the conference selector pseudo-room (default user 'conference',
        # configurable via ConferenceConfig.default_conference_selector). A
        # session already pinned to a room by the registrar mapping bypasses
        # the IVR — the room is unambiguous.
        if (getattr(session, '_sylk_conference_target_uri', None) is None and
                _uri_field(session.request_uri.user) == ConferenceConfig.default_conference_selector):
            if audio_stream is None:
                log.info('Session %s rejected: conference selector requires an audio stream' % session.call_id)
                session.reject(488)
                return
            # ACL is validated later, against the actual room URI chosen by
            # the caller. We do not validate against select_conference itself.
            handler = SelectConferenceHandler(self, session, audio_stream, chat_stream)
            handler.start()
            return

        # Use the registrar-pinned target URI for ACL / room lookup when
        # set; otherwise fall back to the on-the-wire Request-URI as
        # before. This makes the section's [room@host] ACL the one that
        # applies, rather than the foreign AOR's ACL (which would always
        # be the global default).
        routing_uri = getattr(session, '_sylk_conference_target_uri', None) or session.request_uri

        try:
            self.validate_acl(routing_uri, session.remote_identity.uri)
        except ACLValidationError:
            log.info('Session %s rejected: unauthorized by access list' % session.call_id)
            session.reject(403)
            return

        if transfer_stream is not None:
            try:
                room = self.get_room(routing_uri)
            except RoomNotFoundError:
                log.info('Session %s rejected: room not found' % session.call_id)
                session.reject(404)
                return
            if transfer_stream.direction == 'sendonly':
                # file transfer 'pull'
                try:
                    file = next(file for file in room.files if file.hash == transfer_stream.file_selector.hash)
                except StopIteration:
                    log.info('Session %s rejected: requested file not found' % session.call_id)
                    session.reject(404)
                    return
                try:
                    transfer_stream.file_selector = file.file_selector
                except EnvironmentError as e:
                    log.info('Session %s rejected: error opening requested file: %s' % (session.call_id, e))
                    session.reject(404)
                    return
            else:
                transfer_stream.handler.save_directory = os.path.join(settings.file_transfer.directory.normalized, room.uri)

        # Per-room DoS / overload mitigation. Reject the call with 603 when the
        # target room is already carrying its configured maximum number of
        # concurrent calls. The limit comes from the room's own section if it
        # sets maximum_call_count_per_room, otherwise the [Conference] default.
        # 0 disables the cap. The accepted call is recorded as pending until it
        # actually joins the room so a burst within the accept delay still
        # counts against the cap.
        room_uri_str = '%s@%s' % (routing_uri.user, routing_uri.host)
        room_config = get_room_config(room_uri_str)
        max_room_calls = getattr(room_config, 'maximum_call_count_per_room',
                                 ConferenceConfig.maximum_call_count_per_room)
        if max_room_calls and self._room_call_count(room_uri_str) >= max_room_calls:
            log.info('Session %s rejected: room %s call limit reached (%d)' % (session.call_id, room_uri_str, max_room_calls))
            session.reject(603, 'Maximum conference calls exceeded')
            return

        if audio_stream is not None:
            self._set_room_audio(session, audio_stream, routing_uri)

        NotificationCenter().add_observer(self, sender=session)
        self._track_pending_room_join(session, room_uri_str)
        if max_room_calls:
            log.info('Room %s - session %s active calls: %d/%d' % (room_uri_str.partition('@')[0], session.call_id, self._room_call_count(room_uri_str), max_room_calls))
        else:
            log.info('Room %s - session %s active calls: %d (no limit)' % (room_uri_str.partition('@')[0], session.call_id, self._room_call_count(room_uri_str)))
        is_bridge = getattr(session, '_sylk_audio_bridge', False)
        # Skip the 180 Ringing for bridge calls — there's no human on the
        # other end to comfort with ringback. The trace collapses to
        # 100 Trying → 200 OK. Human callers still get 180 Ringing so they
        # hear at least one ring tone before being thrown into the mix.
        if audio_stream and not is_bridge:
            session.send_ring_indication()
        streams = [stream for stream in (audio_stream, chat_stream, transfer_stream) if stream]
        # Bridge calls answer immediately; human callers get a 4-second hold
        # to let the ringback they just heard actually play out.
        if is_bridge or audio_stream is None:
            answer_delay = 0
        else:
            answer_delay = 4
        reactor.callLater(answer_delay, self.accept_session, session, streams)

    def incoming_subscription(self, subscribe_request, data):
        from_header = data.headers.get('From', Null)
        to_header = data.headers.get('To', Null)
        if Null in (from_header, to_header):
            subscribe_request.reject(400)
            return

        if subscribe_request.event != b'conference':
            log.info('Subscription for event %s rejected: only conference event is supported' % subscribe_request.event.decode())
            subscribe_request.reject(489)
            return

        try:
            self.validate_acl(data.request_uri, from_header.uri)
        except ACLValidationError:
            try:
                self.validate_acl(to_header.uri, from_header.uri)
            except ACLValidationError:
                # Check if we need to skip the ACL because this was an invited participant
                if not (str(from_header.uri) in self.invited_participants_map.get('%s@%s' % (data.request_uri.user, data.request_uri.host), {}) or
                        str(from_header.uri) in self.invited_participants_map.get('%s@%s' % (to_header.uri.user, to_header.uri.host), {})):
                    log.info('Subscription rejected: unauthorized by access list')
                    subscribe_request.reject(403)
                    return
        try:
            room = self.get_room(data.request_uri)
        except RoomNotFoundError:
            try:
                room = self.get_room(to_header.uri)
            except RoomNotFoundError:
                # Callers that came in via the conference selector IVR have
                # their dialog established to <selector>@<host>, but the real
                # room they joined is <digits>@<host>. Try the redirect map.
                room = self._lookup_selector_redirect(data.request_uri, from_header.uri) \
                    or self._lookup_selector_redirect(to_header.uri, from_header.uri)
                if room is None:
                    # SUBSCRIBE may also arrive at a registered AOR (the
                    # foreign account we REGISTER for the room). Map it
                    # back to the room URI just like incoming INVITEs.
                    registered_room = self.registrar.room_for_inbound(data.request_uri, to_header.uri)
                    if registered_room is not None:
                        user, _, host = registered_room.partition('@')
                        try:
                            room = self.get_room(_RoomTargetURI(user=user, host=host))
                        except RoomNotFoundError:
                            room = None
                if room is None:
                    log.info('Subscription rejected: room not yet created')
                    subscribe_request.reject(480)
                    return
        if not room.started:
            log.info('Subscription rejected: room not started yet')
            subscribe_request.reject(480)
        else:
            room.handle_incoming_subscription(subscribe_request, data)

    def incoming_referral(self, refer_request, data):
        from_header = data.headers.get('From', Null)
        to_header = data.headers.get('To', Null)
        refer_to_header = data.headers.get('Refer-To', Null)
        if Null in (from_header, to_header, refer_to_header):
            refer_request.reject(400)
            return

        log.info('Room %s - join request from %s to %s' % (_uri_field(to_header.uri.user), from_header.uri, refer_to_header.uri))

        try:
            self.validate_acl(data.request_uri, from_header.uri)
        except ACLValidationError:
            log.info('Room %s - invite participant request rejected: unauthorized by access list' % _uri_field(data.request_uri.user))
            refer_request.reject(403)
            return
        referral_handler = IncomingReferralHandler(refer_request, data)
        referral_handler.start()

    def incoming_message(self, message_request, data):
        try:
            from_uri = data.headers['From'].uri
        except Exception:
            from_uri = 'unknown'
        try:
            content_type = data.headers['Content-Type'].content_type
        except Exception:
            content_type = 'unknown'
        log.info('SIP MESSAGE (%s) from %s is not supported, use MSRP media instead' % (content_type, from_uri))
        message_request.answer(405)

    def incoming_publish(self, publish_request, data):
        # Event State Compositor (RFC 3903) for the videoroom roster. The
        # webrtcgateway PUBLISHes its roster to the conference room (Event:
        # conference) so the focus can include the WebRTC participants in the
        # conference-info NOTIFY it sends to SIP-only subscribers. sipsimple's
        # Publication primitive manages ETags itself, so we must behave as a
        # proper state agent:
        #   - initial PUBLISH (no SIP-If-Match) carries a body -> store it,
        #     return a fresh SIP-ETag;
        #   - modify (SIP-If-Match + body) -> validate the tag, replace body;
        #   - refresh (SIP-If-Match, no body) -> validate the tag, keep the
        #     existing body, just extend the expiry;
        #   - remove (Expires: 0) -> drop the stored state.
        # A SIP-If-Match that doesn't match the stored tag -> 412.
        request_uri = data.request_uri
        room_uri_str = '%s@%s' % (request_uri.user, request_uri.host)
        headers = data.headers

        def _hval(h):
            return str(getattr(h, 'body', h)).strip() if h is not None else None

        event_header = headers.get('Event')
        event = getattr(event_header, 'event', None) or (_hval(event_header) or '').split(';', 1)[0].strip() or None
        if event != 'conference':
            log.info('Room %s - PUBLISH rejected: unsupported event %r' % (room_uri_str.partition('@')[0], event))
            publish_request.answer(489)  # Bad Event
            return
        try:
            room = self.get_room(request_uri)
        except RoomNotFoundError:
            log.info('Room %s - PUBLISH rejected: room not found' % room_uri_str.partition('@')[0])
            publish_request.answer(404)
            return

        if_match = _hval(headers.get('SIP-If-Match'))
        try:
            expires = int(_hval(headers.get('Expires'))) if headers.get('Expires') is not None else 3600
        except (TypeError, ValueError):
            expires = 3600

        current = room.videoroom_roster  # {'body', 'content_type', 'etag'} or None

        # Conditional request: the referenced state must still exist and match.
        if if_match is not None and (current is None or current.get('etag') != if_match):
            log.info('Room %s - PUBLISH rejected: SIP-If-Match %r does not match current state' % (room_uri_str.partition('@')[0], if_match))
            publish_request.answer(412)  # Conditional Request Failed
            return

        if expires == 0:
            room.set_videoroom_roster(None)
            log.info('Room %s - videoroom roster removed via PUBLISH' % room_uri_str.partition('@')[0])
            publish_request.answer(200, extra_headers=[Header('Expires', '0')])
            return

        body = data.body or None
        if if_match is None and body is None:
            # Initial publication must carry the state document.
            log.info('Room %s - PUBLISH rejected: initial publication without a body' % room_uri_str.partition('@')[0])
            publish_request.answer(400)
            return

        if body is not None:
            content_type_header = headers.get('Content-Type')
            content_type = getattr(content_type_header, 'content_type', None) or (_hval(content_type_header) or None)
            action = 'initial' if if_match is None else 'modified'
        else:
            # Refresh: keep the existing document, only the expiry is renewed.
            body = current['body']
            content_type = current['content_type']
            action = 'refreshed'

        etag = os.urandom(8).hex()
        room.set_videoroom_roster(body, content_type, etag=etag)
        log.info('Room %s - videoroom roster %s via PUBLISH (%s, %d bytes, etag=%s, expires=%d)' % (
            room_uri_str.partition('@')[0], action, content_type, len(body or ''), etag, expires))
        publish_request.answer(200, extra_headers=[Header('SIP-ETag', etag), Header('Expires', str(expires))])

    def accept_session(self, session, streams):
        if session.state == 'incoming':
            try:
                session.accept(streams, is_focus=True)
            except IllegalStateError:
                pass

    def add_participant(self, session, room_uri):
        # Keep track of the invited participants, we must skip ACL policy
        # for SUBSCRIBE requests
        room_uri_str = '%s@%s' % (room_uri.user, room_uri.host)
        log.info('Room %s - outgoing session %s to %s started' % (room_uri_str.partition('@')[0], session.call_id, session.remote_identity.uri))
        d = self.invited_participants_map.setdefault(room_uri_str, {})
        d.setdefault(str(session.remote_identity.uri), 0)
        d[str(session.remote_identity.uri)] += 1
        NotificationCenter().add_observer(self, sender=session)
        room = self.get_room(room_uri, True)
        room.start()
        room.add_session(session)

    def remove_participant(self, participant_uri, room_uri, participant_id=None):
        try:
            room = self.get_room(room_uri)
        except RoomNotFoundError:
            pass
        else:
            log.info('Room %s - %s removed from conference' % (_uri_field(room_uri.user), participant_uri))
            room.terminate_sessions(participant_uri, participant_id=participant_id)

    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_SIPSessionDidStart(self, notification):
        session = notification.sender
        room_uri = getattr(session, '_sylk_conference_target_uri', None) or session.request_uri
        room = self.get_room(room_uri, True)
        # The global ConferenceConfig.disable_music_on_hold is only the
        # default for RoomConfig; a per-room disable_music_on_hold setting
        # overrides it. An INVITE carrying the configured MoH-disable header
        # (or coming from the audio bridge) still forces MoH off for the
        # room's lifetime.
        if getattr(session, '_sylk_disable_moh', False):
            room.config.disable_music_on_hold = True
        room.start()
        room.add_session(session)
        cdr = getattr(session, '_sylk_cdr', None)
        if cdr is not None:
            cdr.leg.room = room.uri     # the room it joined (after the conference selector, not the number dialed)
        # session start is logged by Room.add_session (started by/joined)
        for stream in (stream for stream in session.streams or [] if getattr(stream, 'msrp', None) is not None):
            try:
                local = stream.msrp.getHost()
                remote = stream.msrp.getPeer()
                scheme = 'MSRPS' if stream.transport == 'tls' else 'MSRP'
                log.info('Room %s - session %s %s stream %s %s:%s <-> %s:%s' % (room.name, session.call_id, stream.type, scheme, local.host, local.port, remote.host, remote.port))
            except Exception:
                pass
        # The call is now a live room session; drop it from the pending set so
        # it isn't double-counted against the per-room limit.
        self._clear_pending_room_join(session)

    @run_in_green_thread
    def _NH_SIPSessionDidEnd(self, notification):
        session = notification.sender
        notification.center.remove_observer(self, sender=session)
        self._clear_pending_room_join(session)
        if session.direction == 'incoming':
            # A session that came in through the conference selector IVR is
            # actually parked in a different room than its SIP Request-URI
            # indicates.
            if getattr(session, '_sylk_conference_target_uri', None) is not None:
                self.unregister_selector_redirect(session)
            room_uri = getattr(session, '_sylk_conference_target_uri', None) or session.request_uri
        else:
            # Clear invited participants mapping
            room_uri_str = '%s@%s' % (session.local_identity.uri.user, session.local_identity.uri.host)
            d = self.invited_participants_map[room_uri_str]
            d[str(session.remote_identity.uri)] -= 1
            if d[str(session.remote_identity.uri)] == 0:
                del d[str(session.remote_identity.uri)]
            room_uri = session.local_identity.uri
        # We could get this notifiction even if we didn't get SIPSessionDidStart
        try:
            room = self.get_room(room_uri)
        except RoomNotFoundError:
            self._release_room_audio(room_uri)
            return
        if session in room.sessions:
            room.remove_session(session)
        log.info('Room %s - session %s from %s ended' % (room.name, session.call_id, session.remote_identity.uri))
        if not room.stopping and room.empty:
            self.remove_room(room_uri)
            room.stop()

    def _NH_SIPSessionDidFail(self, notification):
        session = notification.sender
        notification.center.remove_observer(self, sender=session)
        self._clear_pending_room_join(session)
        room_uri = getattr(session, '_sylk_conference_target_uri', None) or session.request_uri
        room_uri_str = '%s@%s' % (room_uri.user, room_uri.host)
        log.info('Room %s - session %s from %s failed: %s (%s)' % (room_uri_str.partition('@')[0], session.call_id, session.remote_identity.uri, notification.data.reason, notification.data.failure_reason))
        self._release_room_audio(room_uri)


@implementer(IObserver)
class SelectConferenceHandler(object):
    """Conference IVR.

    Plays "please enter the conference number" (from asterisk-core-sounds-en-wav)
    on the audio stream, collects DTMF, then transfers the session over to the
    conference application's normal room-join flow as if the caller had dialed
    <digits>@<same host> in the first place.

    Digit collection rules:
        - '#' terminates the input and submits the collected digits.
        - '*' aborts the call (plays goodbye and hangs up).
        - Inter-digit silence beyond `select_conference_interdigit_timeout`
          submits whatever has been collected so far.
        - No digits at all by `select_conference_initial_timeout` ends the call.
        - An absolute timer (`select_conference_overall_timeout`) caps the IVR.
    """

    def __init__(self, application, session, audio_stream, chat_stream):
        self.application = application
        self.session = session
        self.audio_stream = audio_stream
        self.chat_stream = chat_stream
        self.digits = ''
        self.player = None
        self.play_proc = None
        self.interdigit_timer = None
        self.overall_timer = None
        self.finalized = False
        self.handed_off = False

    # --- lifecycle -----------------------------------------------------------

    def start(self):
        notification_center = NotificationCenter()
        notification_center.add_observer(self, sender=self.session)
        self.session.send_ring_indication()
        streams = [s for s in (self.audio_stream, self.chat_stream) if s is not None]
        # Match the small delay used by the regular conference flow so the
        # client has time to set up its audio pipeline before we start playing.
        reactor.callLater(2, self._accept_session, streams)

    def _accept_session(self, streams):
        if self.session is None or self.session.state != 'incoming':
            return
        try:
            # Accept with is_focus=True. select_conference IS a conference — we
            # just don't know which room yet — so the Contact header should
            # advertise ;isfocus from the start. Without this the client tends
            # to send a follow-up re-INVITE, and a late-arriving proposal can
            # race the handoff into the actual room.
            self.session.accept(streams, is_focus=True)
        except IllegalStateError:
            pass

    def _cancel_timers(self):
        if self.interdigit_timer is not None and self.interdigit_timer.active():
            self.interdigit_timer.cancel()
        self.interdigit_timer = None
        if self.overall_timer is not None and self.overall_timer.active():
            self.overall_timer.cancel()
        self.overall_timer = None

    def _cleanup(self):
        self._cancel_timers()
        notification_center = NotificationCenter()
        if self.session is not None:
            notification_center.discard_observer(self, sender=self.session)
        if self.audio_stream is not None:
            notification_center.discard_observer(self, sender=self.audio_stream)
        if self.play_proc is not None:
            try:
                self.play_proc.kill()
            except Exception:
                pass
            self.play_proc = None

    # --- audio prompts -------------------------------------------------------

    def _sounds_path(self, filename):
        return os.path.join(ConferenceConfig.asterisk_sounds_dir.normalized, filename)

    def _play_prompt(self, filename):
        """Play a prompt file on the audio stream. Runs in a green thread."""
        if self.audio_stream is None:
            return
        path = self._sounds_path(filename)
        if not os.path.isfile(path):
            log.warning('select_conference: prompt file not found: %s' % path)
            return
        player = WavePlayer(self.audio_stream.mixer, path, pause_time=0, initial_delay=0, volume=80)
        self.player = player
        self.audio_stream.bridge.add(player)
        try:
            player.play().wait()
        except (ValueError, WavePlayerError) as e:
            log.warning('select_conference: error playing %s: %s' % (path, e))
        except proc.ProcExit:
            pass
        finally:
            try:
                self.audio_stream.bridge.remove(player)
            except Exception:
                pass
            player.stop()
            if self.player is player:
                self.player = None

    def _spawn_prompt(self, filename):
        # Spawn so we don't block the reactor thread; DTMF events keep flowing.
        return proc.spawn(self._play_prompt, filename)

    # --- DTMF / timers -------------------------------------------------------

    def _start_collection(self):
        # Overall safety net regardless of digit activity.
        self.overall_timer = reactor.callLater(
            ConferenceConfig.select_conference_overall_timeout,
            self._on_overall_timeout,
        )
        # No-input timer until the first digit arrives.
        self.interdigit_timer = reactor.callLater(
            ConferenceConfig.select_conference_initial_timeout,
            self._on_interdigit_timeout,
        )

    def _restart_interdigit_timer(self):
        if self.interdigit_timer is not None and self.interdigit_timer.active():
            self.interdigit_timer.cancel()
        self.interdigit_timer = reactor.callLater(
            ConferenceConfig.select_conference_interdigit_timeout,
            self._on_interdigit_timeout,
        )

    def _on_interdigit_timeout(self):
        if self.finalized:
            return
        if not self.digits:
            log.info('select_conference: session %s no input from %s, hanging up' % (self.session.call_id, self.session.remote_identity.uri))
            self._abort('no input')
        else:
            self._finalize()

    def _on_overall_timeout(self):
        if self.finalized:
            return
        log.info('select_conference: session %s overall timeout for %s' % (self.session.call_id, self.session.remote_identity.uri))
        if self.digits:
            self._finalize()
        else:
            self._abort('overall timeout')

    # --- finalize / hand off -------------------------------------------------

    def _finalize(self):
        if self.finalized:
            return
        self.finalized = True
        self._cancel_timers()
        digits = self.digits

        # Sanity-check the collected digits: must be non-empty and digits-only.
        if not digits or not re.match(r'^[0-9]+$', digits):
            log.info('select_conference: session %s invalid input %r' % (self.session.call_id, digits))
            self._play_invalid_and_hangup()
            return

        host = _uri_field(self.session.request_uri.host)
        # Use a lightweight proxy whose .user/.host are guaranteed str. The
        # downstream consumers (get_room, validate_acl, _NH_SIPSessionDidEnd)
        # only ever read .user and .host, so this is sufficient and avoids
        # sipsimple's bytes-typed SIPURI attributes.
        target_uri = _RoomTargetURI(user=digits, host=host)

        # Validate ACL for the *real* room before we hand off.
        try:
            self.application.validate_acl(target_uri, self.session.remote_identity.uri)
        except ACLValidationError:
            log.info('select_conference: session %s %s denied access to %s@%s by ACL' %
                     (self.session.call_id, self.session.remote_identity.uri, digits, host))
            self._play_invalid_and_hangup()
            return

        log.info('select_conference: session %s %s selected room %s@%s' %
                 (self.session.call_id, self.session.remote_identity.uri, digits, host))

        # Stop the prompt if it is still running, then hand off ownership of
        # the session to the conference application.
        if self.play_proc is not None:
            try:
                self.play_proc.kill()
            except Exception:
                pass
            self.play_proc = None

        self._handoff(target_uri)

    def _handoff(self, target_uri):
        """Transfer observer ownership and place session into the chosen room."""
        self.handed_off = True
        session = self.session
        # Tag the session so the application's room lookup in
        # _NH_SIPSessionDidEnd routes to the room the caller actually joined,
        # not <selector>@host.
        session._sylk_conference_target_uri = target_uri

        # Register the selector -> real-room redirect so in-dialog SUBSCRIBE
        # requests (which still carry the selector URI) can find the room.
        self.application.register_selector_redirect(session, target_uri)

        notification_center = NotificationCenter()
        notification_center.discard_observer(self, sender=session)
        if self.audio_stream is not None:
            notification_center.discard_observer(self, sender=self.audio_stream)

        # Mirror what _NH_SIPSessionDidStart does for a normal incoming session.
        notification_center.add_observer(self.application, sender=session)
        room = self.application.get_room(target_uri, create=True)
        # Honor the same per-INVITE header force as the direct-dial path
        # (see ConferenceApplication._NH_SIPSessionDidStart). The global
        # disable_music_on_hold is only a default, overridable per room.
        if getattr(session, '_sylk_disable_moh', False):
            room.config.disable_music_on_hold = True
        room.start()
        room.add_session(session)

        # Drop references so we can be garbage collected.
        self.session = None
        self.audio_stream = None
        self.chat_stream = None

    def _play_invalid_and_hangup(self):
        # Best-effort: play the "invalid" prompt then hang up.
        @run_in_green_thread
        def run():
            try:
                self._play_prompt(ConferenceConfig.select_conference_invalid_prompt)
            finally:
                self._end_session()
        run()

    def _abort(self, reason):
        if self.finalized:
            return
        self.finalized = True
        self._cancel_timers()
        log.info('select_conference: session %s aborting (%s)' % (self.session.call_id, reason))

        @run_in_green_thread
        def run():
            try:
                self._play_prompt(ConferenceConfig.select_conference_goodbye_prompt)
            finally:
                self._end_session()
        run()

    def _end_session(self):
        if self.session is not None:
            try:
                self.session.end()
            except Exception:
                pass

    # --- notification handlers -----------------------------------------------

    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_SIPSessionDidStart(self, notification):
        session = notification.sender
        log.info('select_conference: session %s started, prompting %s' %
                 (session.call_id, session.remote_identity.uri))
        # Observe the audio stream for DTMF events.
        try:
            audio_stream = next(s for s in session.streams if s.type == 'audio')
        except StopIteration:
            log.warning('select_conference: session %s no audio stream after start, aborting' % session.call_id)
            self._abort('no audio')
            return
        self.audio_stream = audio_stream
        NotificationCenter().add_observer(self, sender=self.audio_stream)
        self._start_collection()
        self.play_proc = self._spawn_prompt(ConferenceConfig.select_conference_prompt)

    def _NH_SIPSessionDidFail(self, notification):
        log.info('select_conference: session %s session failed: %s' % (notification.sender.call_id, notification.data.reason))
        self._cleanup()

    def _NH_SIPSessionDidEnd(self, notification):
        if not self.handed_off:
            log.info('select_conference: session %s session ended before selection' % notification.sender.call_id)
        self._cleanup()

    def _NH_SIPSessionTransferNewIncoming(self, notification):
        notification.sender.reject_transfer(403)

    @run_in_twisted_thread
    def _NH_AudioStreamGotDTMF(self, notification):
        # DTMF notifications arrive on the SIP audio thread. We must bounce
        # onto the Twisted thread before touching reactor timers or spawning
        # eventlib greenlets (room.start() -> proc.spawn requires the
        # eventlib hub, which is wired up only in the reactor thread).
        if self.finalized:
            return
        digit = notification.data.digit
        if isinstance(digit, bytes):
            digit = digit.decode()
        log.info('select_conference: session %s got DTMF %r (collected so far: %r)' % (self.session.call_id, digit, self.digits))

        if digit == '#':
            # Terminator: submit what we have.
            self._finalize()
            return
        if digit == '*':
            # Cancel.
            self._abort('user pressed *')
            return
        if digit in '0123456789':
            self.digits += digit
            if len(self.digits) >= ConferenceConfig.select_conference_max_digits:
                self._finalize()
                return
            self._restart_interdigit_timer()
            return
        # Letters / other DTMF — ignore but reset the silence timer so the
        # caller has time to enter the actual digits.
        self._restart_interdigit_timer()


@implementer(IObserver)
class IncomingReferralHandler(object):

    # Class-level registry of in-flight outgoing INVITEs that were
    # started by a REFER ;method=INVITE but have not yet been
    # established. Keyed by lower-cased room AoR ("room@host") to a
    # set of handler instances. Lets REFER ;method=BYE and the admin
    # HTTP kick path CANCEL a still-ringing callee in addition to
    # BYE'ing already-joined sessions — `room.sessions` only carries
    # legs that have reached SIPSessionDidStart, so before this
    # registry existed a kick during the INVITE phase silently did
    # nothing and the callee, if they ever answered, was parked in
    # the conference. See cancel_pending_invites() for the lookup
    # entry point; room.terminate_sessions() consults it.
    _pending_invites = {}

    @classmethod
    def _register_pending(cls, handler):
        cls._pending_invites.setdefault(handler.room_uri_str.lower(), set()).add(handler)

    @classmethod
    def _unregister_pending(cls, handler):
        bucket = cls._pending_invites.get(handler.room_uri_str.lower())
        if bucket is None:
            return
        bucket.discard(handler)
        if not bucket:
            cls._pending_invites.pop(handler.room_uri_str.lower(), None)

    @classmethod
    def cancel_pending_invites(cls, room_uri_str, target_aor):
        """CANCEL any in-flight outgoing INVITE the given room has started
        via REFER ;method=INVITE whose Refer-To AoR matches `target_aor`
        (already lower-cased "user@host"). Returns the number of pending
        invites that were ended. Called by room.terminate_sessions() so
        that REFER ;method=BYE and the admin HTTP kick endpoint also
        take effect during the INVITE-ringing window, before the leg has
        been promoted into room.sessions.
        """
        bucket = cls._pending_invites.get(room_uri_str.lower())
        if not bucket:
            return 0
        cancelled = 0
        for handler in list(bucket):
            try:
                user = handler.refer_to_uri.user
                host = handler.refer_to_uri.host
                user = user.decode() if isinstance(user, bytes) else (user or '')
                host = host.decode() if isinstance(host, bytes) else (host or '')
                handler_aor = '{}@{}'.format(user, host).lower()
            except Exception:
                continue
            if not user or not host or handler_aor != target_aor:
                continue
            # Only act while the leg is still being negotiated.
            # session.end() dispatches to CANCEL for early states and
            # to BYE once established; the room.sessions walk in
            # terminate_sessions() owns the established case, so
            # gating here on early states keeps responsibilities
            # cleanly split and avoids double-BYE'ing a session that
            # happened to finish negotiating between the kick request
            # and us getting here.
            if handler.session is None:
                continue
            if handler.session.state not in (None, 'outgoing', 'connecting', 'received_proposal', 'sending_proposal'):
                continue
            try:
                handler.session.end()
                cancelled += 1
            except Exception as e:
                log.warning('Room %s - session %s cancel_pending_invites: session.end() raised for %s: %s' %
                            (room_uri_str.partition('@')[0], handler.session.call_id, handler_aor, e))
        return cancelled

    def __init__(self, refer_request, data):
        self._refer_request = refer_request
        self._refer_headers = data.headers
        self.room_uri = data.request_uri
        self.room_uri_str = '%s@%s' % (self.room_uri.user, self.room_uri.host)
        self.refer_to_uri = re.sub('<|>', '', data.headers.get('Refer-To').uri)
        refer_params = data.headers.get('Refer-To').parameters
        self.method = refer_params.get('method', 'INVITE').upper()
        # Optional per-REFER media restriction. A referrer can attach a
        # `;media=<csv>` parameter to the Refer-To header (e.g.
        # `Refer-To: <sip:alice@host>;method=INVITE;media=audio`), and
        # the conference will only offer the new participant the listed
        # media types regardless of what is otherwise active in the room.
        # Strictly more flexible than the Contact-level `;media=`
        # mechanism — that one applies to every REFER from a session;
        # this one is per-REFER. Both are still honoured; per-REFER wins.
        media_param = refer_params.get('media', None)
        if isinstance(media_param, bytes):
            try:
                media_param = media_param.decode()
            except Exception:
                media_param = None
        self.refer_media = _parse_media_csv(media_param) if media_param else None
        # Optional `;video-room=sylkrtc` from the webrtcgateway: the same
        # room has video over sylkrtc (WebRTC). Passed on to the invitee as
        # X-Video-Room so it can offer to switch.
        self.video_room = _parse_video_room(refer_params.get('video-room', None))
        self.session = None
        self.streams = []
        # Set when the referrer terminates the implicit REFER
        # subscription early (SUBSCRIBE Refer ;Expires=0 in the REFER
        # dialog). RFC 3515 does not define a method for the referrer
        # to abort the referenced operation once the REFER has been
        # accepted with 202, but terminating the subscription is the
        # only standards-compliant in-band signal of "I no longer want
        # this", and is what every interop-tested referrer (PJSIP,
        # Sofia, reSIProcate) does. We honour it by CANCEL'ing the
        # outgoing INVITE to the would-be participant if it is still
        # being negotiated. A fully established session is left alone —
        # an established participant must be removed with an explicit
        # REFER ;method=BYE, which is a separate transaction.
        self._cancelled = False

    def start(self):
        if not self.refer_to_uri.startswith(('sip:', 'sips:')):
            self.refer_to_uri = 'sip:%s' % self.refer_to_uri
        try:
            self.refer_to_uri = SIPURI.parse(self.refer_to_uri)
        except SIPCoreError:
            log.info('Room %s - failed to add %s' % (self.room_uri_str.partition('@')[0], self.refer_to_uri))
            self._refer_request.reject(488)
            return
        notification_center = NotificationCenter()
        notification_center.add_observer(self, sender=self._refer_request)
        if self.method == 'INVITE':
            self._refer_request.accept()
            settings = SIPSimpleSettings()
            account = DefaultAccount()
            if account.sip.outbound_proxy is not None:
                uri = SIPURI(host=account.sip.outbound_proxy.host,
                             port=account.sip.outbound_proxy.port,
                             parameters={'transport': account.sip.outbound_proxy.transport})
            else:
                uri = self.refer_to_uri
            lookup = DNSLookup()
            notification_center.add_observer(self, sender=lookup)
            lookup.lookup_sip_proxy(uri, settings.sip.transport_list)
        elif self.method == 'BYE':
            # Optional per-device disambiguation: a ;participant_id=<token>
            # parameter on the Refer-To header picks one endpoint when
            # several devices share an AoR — the same mechanism the
            # MUTE/UNMUTE branch below uses. Absent it, removal falls back
            # to AoR matching (legacy single-device behaviour). Some PJSIP
            # versions deliver parameter values as bytes; decode defensively.
            refer_params = self._refer_headers.get('Refer-To').parameters
            pid_param = refer_params.get('participant_id', None)
            if not pid_param:
                # or as a parameter of the Refer-To URI, <sip:user@host;participant_id=...>;method=BYE,
                # what a client whose SIP stack cannot set header parameters on Refer-To sends (sipsimple)
                uri_params = getattr(self.refer_to_uri, 'parameters', None) or {}
                pid_param = uri_params.get('participant_id', None)
                if pid_param:
                    parameters = dict(uri_params)
                    parameters.pop('participant_id', None)
                    self.refer_to_uri = SIPURI(user=self.refer_to_uri.user, host=self.refer_to_uri.host, port=self.refer_to_uri.port, parameters=parameters, secure=self.refer_to_uri.secure)
            if isinstance(pid_param, bytes):
                try:
                    pid_param = pid_param.decode()
                except Exception:
                    pid_param = None
            log.info('Room %s - %s removed %s (pid=%s) from the room' % (self.room_uri_str.partition('@')[0], self._refer_headers.get('From').uri, self.refer_to_uri, pid_param or '-'))
            self._refer_request.accept()
            conference_application = ConferenceApplication()
            conference_application.remove_participant(self.refer_to_uri, self.room_uri, participant_id=pid_param or None)
            self._refer_request.end(200)
        elif self.method in ('MUTE', 'UNMUTE'):
            # Per-participant moderator mute/unmute via REFER. The
            # referrer addresses the conference room itself (Request-URI
            # = the room's AoR, same as for INVITE / BYE refers) and
            # puts the target participant in the Refer-To header:
            #
            #   REFER sip:room@host SIP/2.0
            #   Refer-To: <sip:alice@host>;method=MUTE
            #   ...
            #
            # The mute state is taken from the method name (MUTE → True,
            # UNMUTE → False); the target is identified by AoR derived
            # from the Refer-To URI by default, or by an explicit
            # `;participant_id=<token>` parameter on the Refer-To header
            # when the moderator wants to disambiguate between several
            # devices sharing the same AoR. The room's own
            # `set_participant_muted` is the canonical implementation —
            # the same one driven by the admin HTTP API — so SIP and
            # HTTP moderation stay behaviourally identical (server-side
            # input mute, idempotent, republishes conference-info on
            # state change). The REFER subscription is terminated with
            # 200 on success, 404 when no matching participant was
            # found in the room, and 500 when the room itself is gone.
            target_muted = self.method == 'MUTE'
            # Re-fetch the Refer-To parameters dict from the cached
            # headers — `refer_params` was a local in __init__ and
            # isn't in scope here. self._refer_headers is the same
            # dict __init__ pulled the original parameters out of, so
            # this is a free lookup.
            refer_params = self._refer_headers.get('Refer-To').parameters
            # Optional disambiguation hint — participant_id beats AoR
            # whenever it's present. Some PJSIP versions deliver
            # parameter values as bytes; decode defensively.
            pid_param = refer_params.get('participant_id', None)
            if isinstance(pid_param, bytes):
                try:
                    pid_param = pid_param.decode()
                except Exception:
                    pid_param = None
            if pid_param:
                identifier = pid_param
            else:
                # AoR derived from the Refer-To URI. SIPURI user/host can
                # be bytes (Refer-To came off the wire); keep the same
                # decode-tolerant pattern terminate_sessions uses.
                try:
                    _u = self.refer_to_uri.user
                    _h = self.refer_to_uri.host
                    _u = _u.decode() if isinstance(_u, bytes) else (_u or '')
                    _h = _h.decode() if isinstance(_h, bytes) else (_h or '')
                except Exception:
                    _u = _h = ''
                if not _u or not _h:
                    log.info('Room %s - %s REFER ;method=%s rejected: cannot derive AoR from %s' % (
                        self.room_uri_str.partition('@')[0], self._refer_headers.get('From').uri, self.method, self.refer_to_uri))
                    self._refer_request.reject(488)
                    return
                identifier = '{}@{}'.format(_u, _h)
            self._refer_request.accept()
            conference_application = ConferenceApplication()
            try:
                room = conference_application.get_room(self.room_uri)
            except RoomNotFoundError:
                log.info('Room %s - %s REFER ;method=%s failed: no such room' % (
                    self.room_uri_str.partition('@')[0], self._refer_headers.get('From').uri, self.method))
                self._refer_request.end(500)
                return
            try:
                applied = room.set_participant_muted(identifier, target_muted)
            except Exception as e:
                log.warning('Room %s - %s REFER ;method=%s on %s raised: %s' % (
                    self.room_uri_str.partition('@')[0], self._refer_headers.get('From').uri, self.method, identifier, e))
                self._refer_request.end(500)
                return
            if not applied:
                log.info('Room %s - %s REFER ;method=%s on %s: no matching participant' % (
                    self.room_uri_str.partition('@')[0], self._refer_headers.get('From').uri, self.method, identifier))
                self._refer_request.end(404)
                return
            log.info('Room %s - %s %smuted %s via REFER' % (
                self.room_uri_str.partition('@')[0], self._refer_headers.get('From').uri,
                '' if target_muted else 'un', identifier))
            self._refer_request.end(200)
        else:
            self._refer_request.reject(488)

    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_DNSLookupDidSucceed(self, notification):
        notification_center = NotificationCenter()
        notification_center.remove_observer(self, sender=notification.sender)
        # Referrer cancelled while we were resolving — no session has
        # been created yet, so there is nothing to CANCEL on the SIP
        # bridge side. Just drop the result and stop. The REFER
        # subscription has already been torn down by sipsimple, so
        # `_refer_request` is None and we don't owe the referrer any
        # further NOTIFY.
        if self._cancelled:
            log.info('Room %s - DNS lookup for %s completed but REFER was cancelled by referrer; not inviting' %
                     (self.room_uri_str.partition('@')[0], self.refer_to_uri))
            return
        account = DefaultAccount()
        conference_application = ConferenceApplication()
        try:
            room = conference_application.get_room(self.room_uri)
        except RoomNotFoundError:
            log.info('Room %s - failed to add %s' % (self.room_uri_str.partition('@')[0], self.refer_to_uri))
            if self._refer_request is not None:
                self._refer_request.end(500)
            return
        # Decide what media to offer the new participant. A conference
        # hosts whatever media its participants bring; the new joiner is
        # NOT gated by what is currently active in the room. The first
        # audio leg into a previously chat-only room is a perfectly
        # valid join — the webrtcgateway uses exactly this pattern to
        # invite SIP UAs into Janus-bridged rooms with `media=audio`
        # regardless of the room's chat state.
        #
        # Precedence:
        #   1. `;media=<csv>` on the Refer-To URI — the referrer told
        #      us exactly what to invite the participant with. Used
        #      verbatim, clamped to media types we support.
        #   2. ConferenceConfig.default_refer_media — admin-configured
        #      default when the referrer did not specify a media set.
        #   3. The room's current active_media — legacy fallback when
        #      neither a per-REFER value nor an admin default is set.
        supported_media = ('audio', 'chat')
        if self.refer_media:
            offer_media = set(self.refer_media) & set(supported_media)
            offer_source = 'Refer-To media=%s' % sorted(self.refer_media)
        else:
            cfg_default = _parse_media_csv(ConferenceConfig.default_refer_media)
            if cfg_default:
                offer_media = set(cfg_default) & set(supported_media)
                offer_source = 'configured default_refer_media=%s' % sorted(cfg_default)
            else:
                offer_media = set(room.active_media) & set(supported_media)
                offer_source = "room's active media %s" % sorted(offer_media)
        if not offer_media:
            log.info('Room %s - failed to add %s: no usable media (%s yielded empty set)' %
                     (self.room_uri_str.partition('@')[0], self.refer_to_uri, offer_source))
            self._refer_request.end(500)
            return
        log.info('Room %s - inviting %s with media %s (from %s)' %
                 (self.room_uri_str.partition('@')[0], self.refer_to_uri, sorted(offer_media), offer_source))
        for stream_type in offer_media:
            stream = MediaStreamRegistry.get(stream_type)()
            if stream_type == 'chat':
                stream.start_otr = False  # conference rooms never negotiate OTR (see incoming_session)
            self.streams.append(stream)
        self.session = Session(account)
        notification_center.add_observer(self, sender=self.session)
        original_from_header = self._refer_headers.get('From')
        if original_from_header.display_name:
            original_identity = "%s <%s@%s>" % (original_from_header.display_name, original_from_header.uri.user, original_from_header.uri.host)
        else:
            original_identity = "%s@%s" % (original_from_header.uri.user, original_from_header.uri.host)
        from_header = FromHeader(SIPURI.new(self.room_uri), 'Conference Call')
        to_header = ToHeader(self.refer_to_uri)
        extra_headers = []
        if ThorNodeConfig.enabled:
            extra_headers.append(Header('Thor-Scope', 'conference-invitation'))
        extra_headers.append(Header('X-Originator-From', str(original_from_header.uri)))
        extra_headers.append(SubjectHeader('Join conference request from %s' % original_identity))
        if self._refer_headers.get('Referred-By', None) is not None:
            extra_headers.append(Header.new(self._refer_headers.get('Referred-By')))
        else:
            extra_headers.append(Header('Referred-By', str(original_from_header.uri)))
        if self.video_room is not None:
            extra_headers.append(Header('X-Video-Room', self.video_room))
        route = notification.data.result[0]
        # Anti-fraud tag: record the inviter's AoR on the outgoing
        # session when the Refer-To target matches the configured
        # destination pattern (ConferenceConfig.inviter_eviction_destinations).
        # Room.add_session() picks this up to populate
        # _invitee_inviter, which arms an eviction timer if the
        # inviter ever leaves the room before the invitee does. See
        # _refer_destination_eligible_for_eviction below and the
        # configuration setting's own docstring for the pattern
        # semantics — this file makes no assumption about which
        # destinations are in scope; the helper is the single source
        # of truth.
        if _refer_destination_eligible_for_eviction(self.refer_to_uri):
            try:
                _from_uri = original_from_header.uri
                _u = _from_uri.user
                _h = _from_uri.host
                _u = _u.decode() if isinstance(_u, bytes) else (_u or '')
                _h = _h.decode() if isinstance(_h, bytes) else (_h or '')
                if _u and _h:
                    self.session._sylk_inviter_aor = '{}@{}'.format(_u, _h).lower()
                    log.info('Room %s - tagging invitee %s with inviter AoR %s for anti-fraud eviction (pattern=%s)' %
                             (self.room_uri_str.partition('@')[0], self.refer_to_uri, self.session._sylk_inviter_aor,
                              str(getattr(ConferenceConfig, 'inviter_eviction_destinations', 'pstn') or 'pstn').strip().lower() or 'pstn'))
            except Exception as e:
                log.warning('Room %s - could not derive inviter AoR for invitee %s: %s' %
                            (self.room_uri_str.partition('@')[0], self.refer_to_uri, e))
        # Publish ourselves in the pending-invites registry BEFORE
        # firing the INVITE. Doing it before .connect() means a
        # REFER ;method=BYE that races with the outgoing INVITE
        # finds us and CANCELs the leg as intended; if .connect()
        # raises we fall through to the except and deregister.
        IncomingReferralHandler._register_pending(self)
        try:
            self.session.connect(from_header, to_header, route=route, streams=self.streams, is_focus=True, extra_headers=extra_headers)
        except Exception:
            IncomingReferralHandler._unregister_pending(self)
            raise

    def _NH_DNSLookupDidFail(self, notification):
        notification.center.remove_observer(self, sender=notification.sender)

    def _NH_SIPSessionGotProvisionalResponse(self, notification):
        # Single handler for all 1xx (including 180 Ringing). Previously a
        # parallel _NH_SIPSessionGotRingIndication handler was firing for
        # 180 as well, which caused two identical NOTIFYs to be emitted on
        # the REFER subscription. The duplicates were harmless but noisy;
        # downstream PJSIP at the referrer occasionally got confused by
        # the back-to-back fragments — keep the path single-shot.
        if self._refer_request is not None:
            self._refer_request.send_notify(notification.data.code, notification.data.reason)

    def _NH_SIPSessionDidStart(self, notification):
        notification.center.remove_observer(self, sender=notification.sender)
        # The leg is now established and ownership passes to the
        # room.sessions list; drop ourselves out of the pending-invite
        # registry so a subsequent kick goes through room.terminate_sessions
        # only and we don't try to .end() a session twice.
        IncomingReferralHandler._unregister_pending(self)
        # Deliver the final sipfrag via an "active" NOTIFY first, then
        # terminate the subscription. Splitting the final code from the
        # subscription teardown avoids losing the result when the
        # referrer's PJSIP layer drops the terminating NOTIFY (e.g. when
        # several seconds elapsed since the last active NOTIFY and the
        # implicit subscription on the far end was torn down — the
        # terminated NOTIFY then comes back 481).
        if self._refer_request is not None:
            try:
                self._refer_request.send_notify(200, 'OK')
            except Exception:
                pass
            self._refer_request.end(200)
        conference_application = ConferenceApplication()
        conference_application.add_participant(self.session, self.room_uri)
        log.info('Room %s - session %s %s added %s' % (self.room_uri_str.partition('@')[0], self.session.call_id, self._refer_headers.get('From').uri, self.refer_to_uri))
        self.session = None
        self.streams = []

    def _NH_SIPSessionDidFail(self, notification):
        log.info('Room %s - session %s failed to add %s: %s' % (self.room_uri_str.partition('@')[0], notification.sender.call_id, self.refer_to_uri, notification.data.reason))
        notification.center.remove_observer(self, sender=notification.sender)
        IncomingReferralHandler._unregister_pending(self)
        if self._refer_request is not None:
            code = notification.data.code or 500
            reason = notification.data.reason or str(notification.data.code)
            # See comment in _NH_SIPSessionDidStart: send the final
            # sipfrag while the subscription is still "active" so the
            # referrer's application layer reliably sees the failure
            # code; only then collapse the subscription.
            try:
                self._refer_request.send_notify(code, reason)
            except Exception:
                pass
            self._refer_request.end(code, reason)
        self.session = None
        self.streams = []

    def _NH_SIPSessionDidEnd(self, notification):
        # If any stream fails to start we won't get SIPSessionDidFail, we'll get here instead
        log.info('Room %s - session %s failed to add %s' % (self.room_uri_str.partition('@')[0], notification.sender.call_id, self.refer_to_uri))
        notification.center.remove_observer(self, sender=notification.sender)
        IncomingReferralHandler._unregister_pending(self)
        if self._refer_request is not None:
            try:
                self._refer_request.send_notify(200, 'OK')
            except Exception:
                pass
            self._refer_request.end(200)
        self.session = None
        self.streams = []

    def _NH_SIPIncomingReferralGotUnsubscribe(self, notification):
        # The referrer terminated the implicit REFER subscription
        # (SUBSCRIBE Refer with Expires: 0 inside the REFER dialog).
        # Per RFC 3515 §2.4.4 this means the referrer no longer
        # cares about progress notifications; we additionally treat
        # it as "cancel the outgoing INVITE if it is still in
        # progress". The IncomingReferral core has already moved to
        # TERMINATED and will fire SIPIncomingReferralDidEnd right
        # after this callback returns (which clears
        # `self._refer_request`), so we must NOT call .end() or
        # .send_notify() on the refer_request here — the final
        # NOTIFY is generated by the core itself in response to the
        # Expires:0 SUBSCRIBE.
        #
        # `self.session` is set in _NH_DNSLookupDidSucceed and
        # cleared in _NH_SIPSessionDidStart / DidFail / DidEnd, so a
        # non-None value here means the INVITE leg to the bridge is
        # still being negotiated and can be CANCELled. Session.end()
        # dispatches to CANCEL when the session is in an early state
        # and to BYE once it is established; we gate on the early
        # states only so that an already-joined participant is not
        # silently kicked just because the referrer's NOTIFY plumbing
        # went away — for that, the caller must send a REFER
        # ;method=BYE.
        self._cancelled = True
        log.info('Room %s - %s cancelled REFER (subscription terminated); aborting invite to %s' %
                 (self.room_uri_str.partition('@')[0], self._refer_headers.get('From').uri, self.refer_to_uri))
        if self.session is not None and self.session.state in (None, 'outgoing', 'connecting', 'received_proposal', 'sending_proposal'):
            try:
                self.session.end()
            except Exception as e:
                log.warning('Room %s - session %s failed to cancel pending session to %s on REFER unsubscribe: %s' %
                            (self.room_uri_str.partition('@')[0], self.session.call_id, self.refer_to_uri, e))

    def _NH_SIPIncomingReferralDidEnd(self, notification):
        notification.center.remove_observer(self, sender=notification.sender)
        self._refer_request = None


