
import base64
import hashlib
import json
import urllib.parse
import re
import os
import random
import secrets
import time
import uuid
from collections import deque
from itertools import count
from shutil import copyfileobj, rmtree
from typing import (Container, Dict, Generic, Iterable, Optional, Set, Sized,
                    TypeVar, Union)

from application.notification import (IObserver, NotificationCenter,
                                      NotificationData)
from application.python import Null, limit
from application.python.weakref import defaultweakobjectmap
from application.system import makedirs, unlink
from eventlib import api, coros, proc
from eventlib.twistedutil import block_on
from sipsimple.configuration.settings import SIPSimpleSettings
from sipsimple.core import (SIPURI, ContactHeader, Credentials, Engine,
                            FromHeader, Header, Message, Referral,
                            ReferToHeader, Route, RouteHeader, SIPCoreError,
                            ToHeader, sipfrag_re)
from sipsimple.lookup import DNSLookup, DNSLookupError
from sipsimple.payloads.imdn import (DeliveryNotification, DisplayNotification,
                                     IMDNDocument)
from sipsimple.streams import MediaStreamRegistry
from sipsimple.streams.msrp.chat import (ChatIdentity, CPIMHeader,
                                         CPIMNamespace, CPIMParserError,
                                         CPIMPayload)
from sipsimple.threading import run_in_thread, run_in_twisted_thread
from sipsimple.threading.green import call_in_green_thread, run_in_green_thread
from sipsimple.util import ISOTimestamp
from twisted.internet import defer, reactor, threads
from twisted.web.client import Agent
from twisted.web.http_headers import Headers
from twisted.web.iweb import IBodyProducer
from werkzeug.exceptions import InternalServerError
from zope.interface import implementer

from sylk.accounts import DefaultAccount
from sylk.configuration import SIPConfig, ThorNodeConfig
from sylk.session import Session

from . import call_links
from .call_policy import CallPolicies, is_anonymous, is_guest
from . import push
from .addressbook import get_addressbook, update_addressbook
from .contact_avatars import apply_contact_avatar, attach_avatars, remove_contact_avatar
from .private_key import fetch_private_key, store_private_key
from . import devices
from .auth import AuthHandler
from .configuration import (CallLinksConfig, ExternalAuthConfig, GeneralConfig, JanusConfig,
                            get_room_config)
from .errors import StorageError
from .janus import (JanusBackend, JanusError, JanusSession,
                    VideoroomPluginHandle)
from .logger import ConnectionLogger, VideoroomLogger
from .metadata import metadata_cpim_header, metadata_from_cpim_headers, sanitize_metadata
from .metrics import Metrics
from .models import janus, sylkrtc
from .sip_backends import SIPBackendError, get_backend_class
from .sip_handlers import MessageHandler, log_uri
from .storage import CassandraMessageStorage, MessageStorage, TokenStorage, storage_errback
from .videoroom_home import VideoroomHomes, VideoroomRelay
from .cdr import CallLeg, CallRecords


_SIP_URI_RE = re.compile(r'^sips?:[^\s@]+@[^\s@]+$')

# (account, call id) -> time.monotonic() of when the endpoints of an incoming
# call were logged, so the summary is logged once per call, not once per
# endpoint (see ConnectionHandler._log_incoming_call_endpoints)
_incoming_call_endpoints_logged = {}


def _text(value):
    return value.decode() if isinstance(value, bytes) else value


def _aor_text(uri):
    """user@host of a URI given as text (with or without scheme and parameters)"""
    uri = str(uri)
    prefix, sep, suffix = uri.partition(':')
    if sep and prefix in ('sip', 'sips'):
        uri = suffix
    return uri.split(';', 1)[0].split('?', 1)[0]


def _is_chat_content_type(content_type):
    """Session messages of these types are chat: sent on an MSRP chat stream when the call has one (text/* journaled, IMDN relayed)"""
    content_type = (content_type or '').lower()
    if content_type == 'text/pgp-public-key':
        return False
    return content_type.startswith('text/') or content_type == 'message/imdn+xml'


def _is_bridge_uri(uri):
    """True if a SIP URI identifies the sylk-janus-audio-bridge.

    The bridge advertises itself with the app=sylk-janus-audio-bridge
    marker on its URI; this is the same test _NH_SIPSessionGotConferenceInfo
    uses to classify the bridge participant in a conference-info NOTIFY, so
    join-time and NOTIFY-time classification stay consistent.
    """
    return 'app=sylk-janus-audio-bridge' in (uri or '').lower()


def _classify_external_publisher(room, ext_uri, janus_id, log=None):
    """Classify a non-WebRTC (external) Janus publisher as 'bridge' or 'sip'.

    The audio bridge is the only non-WebRTC entity that publishes into the
    room. Its Janus 'display' URI carries neither the
    app=sylk-janus-audio-bridge marker (that lives in the bridge's SIP
    Contact) nor anything else app-specific, so the earlier approach of
    matching room.bridge_aors / the URI marker depended on a conference-info
    NOTIFY having already populated room.bridge_aors. That NOTIFY arrives on
    the SIP path AFTER Janus has announced the publisher (the join handler
    starts the chat session only after the Janus join), so the very first
    classification reliably saw an empty bridge_aors and mislabelled the
    bridge as 'sip'.

    The deterministic, NOTIFY-independent signal: the bridge joins the SIP
    conference whose URI is the videoroom URI with the 'videoconference' host
    label rewritten to 'conference' — the exact rewrite
    VideoroomChatHandler.start() uses. So for a room
    `<user>@videoconference.<domain>` the bridge's external-publisher AoR is
    `<user>@conference.<domain>`: same user part, conference host. Match that
    first; fall back to the (now redundant) bridge_aors / URI-marker tests.
    """
    aor = ext_uri or ''
    if aor.startswith('sip:'):
        aor = aor[4:]
    elif aor.startswith('sips:'):
        aor = aor[5:]
    aor = aor.split(';', 1)[0]
    # Expected bridge AoR derived from the room URI (videoconference->conference).
    room_uri = getattr(room, 'uri', '') or ''
    expected_bridge_aor = room_uri.replace('videoconference', 'conference', 1)
    bridge_aors = getattr(room, 'bridge_aors', set()) or set()
    is_bridge = (
        (bool(expected_bridge_aor) and aor.lower() == expected_bridge_aor.lower())
        or aor in bridge_aors
        or _is_bridge_uri(ext_uri)
    )
    ptype = 'bridge' if is_bridge else 'sip'
    if log is not None:
        log.info('external publisher {pid}: uri={uri} aor={aor} -> type={t}'.format(
            pid=janus_id, uri=ext_uri, aor=aor, t=ptype))
    return ptype


def _parse_external_publisher_display(display, janus_id):
    """
    Parse the Janus 'display' field of an external publisher (e.g.
    sip-janus-bridge).  The bridge encodes it as "<name>\\t<sip_uri>" so
    we can surface both pieces to WebRTC clients.

    Returns (display_name, sip_uri).  If parsing fails (display is empty
    or the URI half is not a valid SIP URI), falls back to a synthetic
    URI under the reserved 'janus.invalid' TLD so the sylkrtc
    AORValidator still accepts the entry.
    """
    placeholder_uri = 'sip:bridge-{0}@janus.invalid'.format(janus_id)
    placeholder_name = 'bridge-{0}'.format(janus_id)
    if not display:
        return placeholder_name, placeholder_uri
    if '\t' in display:
        name, _, uri = display.partition('\t')
        name = name.strip()
        uri = uri.strip()
        if uri and _SIP_URI_RE.match(uri):
            return (name or placeholder_name), uri
        # URI half malformed — fall through to other heuristics.
    # Display is itself a valid SIP URI (older bridges, or sip:user@host
    # as the literal display field).
    if _SIP_URI_RE.match(display.strip()):
        return placeholder_name, display.strip()
    # Plain display name, no URI piece.
    return display, placeholder_uri


class AccountInfo(object):
    # noinspection PyShadowingBuiltins
    def __init__(self, id, password, display_name=None, user_agent=None, incoming_header_prefixes=None):
        self.id = id
        self.password = password
        self.display_name = display_name
        self.user_agent = user_agent
        self.registration_state = None
        self.sip_backend = None  # type: Optional[SIPAccountBackend]  # registration side, see sip_backends
        self.contact_params = {}
        # Default to forwarding ALL X-* headers from incoming INVITEs into
        # the webrtcgateway incoming-session WebSocket event so any custom
        # capability advertisement (X-Sylk-ZRTP, X-Sylk-App, future X-
        # vendor headers) reaches the client by default. Clients can still
        # narrow or override the prefix list explicitly via the
        # 'incoming_header_prefixes' field on account-add.
        if incoming_header_prefixes is None:
            self.incoming_header_prefixes = ['X-']
        else:
            self.incoming_header_prefixes = incoming_header_prefixes.__data__
        self.auth_handle = None
        self.auth_state = False
        self.device_id = None           # this device (account-add deviceId/deviceName), for devices.py
        self.device_name = None
        # Contact id -> etag of the pictures this client holds, once it asked
        # for avatars on a fetch; None for clients that never did.
        self.avatar_etags = None
        # Registration retry throttling. A client that re-sends
        # 'account-register' the instant it receives a
        # AccountRegistrationFailedEvent (older Sylk/Blink builds do exactly
        # that) would otherwise hammer the SIP proxy at network RTT — during
        # a proxy restart every registered account turns into a hot loop of
        # 503s, each one costing a Janus plugin handle detach/attach plus a
        # Thor/DNS lookup here. These fields let the gateway enforce its own
        # minimum interval between REGISTER attempts per account,
        # independently of how well-behaved the client is.
        self.registration_failure_count = 0
        self.last_register_time = 0       # time.monotonic() of the last attempt actually sent to janus
        self.register_retry_timer = None  # IDelayedCall for a coalesced, deferred attempt
        self.token_renew_timer = None     # IDelayedCall renewing the API token expiry while registered

    def cancel_register_retry(self):
        if self.register_retry_timer is not None:
            if self.register_retry_timer.active():
                self.register_retry_timer.cancel()
            self.register_retry_timer = None

    def cancel_token_renew(self):
        if self.token_renew_timer is not None:
            if self.token_renew_timer.active():
                self.token_renew_timer.cancel()
            self.token_renew_timer = None

    @property
    def uri(self):
        return 'sip:' + self.id

    @property
    def user_data(self):
        return dict(username=self.uri,
                    display_name=self.display_name,
                    user_agent=self.user_agent,
                    ha1_secret=self.password,
                    contact_params=self.contact_params,
                    incoming_header_prefixes=self.incoming_header_prefixes)


class SessionPartyIdentity(object):
    def __init__(self, uri, display_name=None):
        self.uri = uri
        self.display_name = display_name


# todo: might need to replace this auto-resetting descriptor with a timer in case we need to know when the slow link state expired

class SlowLinkState(object):
    def __init__(self):
        self.slow_link = False
        self.last_reported = 0


class SlowLinkDescriptor(object):
    __timeout__ = 30  # 30 seconds

    def __init__(self):
        self.values = defaultweakobjectmap(SlowLinkState)

    def __get__(self, instance, owner):
        if instance is None:
            return self
        state = self.values[instance]
        if state.slow_link and time.time() - state.last_reported > self.__timeout__:
            state.slow_link = False
        return state.slow_link

    def __set__(self, instance, value):
        state = self.values[instance]
        if value:
            state.last_reported = time.time()
        state.slow_link = bool(value)

    def __delete__(self, instance):
        raise AttributeError('Attribute cannot be deleted')


class SIPSessionInfo(object):
    slow_download = SlowLinkDescriptor()
    slow_upload = SlowLinkDescriptor()

    # noinspection PyShadowingBuiltins
    def __init__(self, id):
        self.id = id
        self.direction = None
        self.state = None
        self.account = None            # type: Optional[AccountInfo]
        self.local_identity = None     # type: Optional[SessionPartyIdentity]
        self.remote_identity = None    # type: Optional[SessionPartyIdentity]
        self.janus_handle = None       # type: Optional[JanusPluginHandle]  # the Janus handle carrying the media
        self.backend = None            # type: Optional[SIPCallBackend]     # signalling side, see sip_backends
        self.call_id = None            # SIP Call-ID, learned from the first event that carries it
        self.created = time.time()     # wall-clock creation time (admin UI shows it as session duration)
        self.media = []                # negotiated media types ('audio', 'video'), updated from SDP
        self.media_ports = {}          # media type -> RTP endpoint 'ip:port' of the SDP relayed to the client: Janus's (the server is always in the media path)
        self.remote_user_agent = None  # the far end's User-Agent / Server header (sipsimple backend)
        self.sip_local_rtp = {}        # media type -> our RTP endpoint on the SIP side (NoSIP's)
        self.sip_remote_rtp = {}       # media type -> the far end's RTP endpoint, as its SDP has it (often a media relay)
        self.from_tag = None           # the SIP dialog's From and To tags (sipsimple backend)
        self.to_tag = None
        self.slow_download = False
        self.slow_upload = False
        self.call_link = None          # dict(account, id, name, display_name) when calling a temporary call link
        self.local_offer = None        # the client's last offer (session-create, its re-INVITE): answers to it are completed against it, see _complete_answer
        self.cdr = None                # type: Optional[CallLeg]  # its call detail record, see cdr.py
        self._message_queue = deque()

    def update_media(self, sdp, remote=False):
        """Refresh self.media from an SDP body. Counts only m-lines with a
        non-zero port (a zero port means the stream was declined), so an
        answer that rejects video downgrades the session to audio-only.
        With remote=True the SDP is the far end's; its c=/m= lines are
        recorded as the remote RTP endpoints per media type."""
        if not sdp:
            return
        media = []
        endpoints = {}
        session_address = None
        current = None
        for line in sdp.splitlines():
            line = line.strip()
            if line.startswith('c='):
                parts = line.split()
                if len(parts) >= 3:
                    if current is None:
                        session_address = parts[2]
                    elif current in endpoints:
                        endpoints[current]['address'] = parts[2]
            elif line.startswith('m='):
                parts = line[2:].split()
                if len(parts) >= 2:
                    current = parts[0]
                    if parts[1] != '0':
                        if current not in media:
                            media.append(current)
                        endpoints.setdefault(current, {'address': None, 'port': parts[1], 'candidate': None, 'host_candidate': None})
            elif line.startswith('a=candidate:') and current in endpoints:
                # ICE-style SDP (Janus JSEP): the m-line port is the
                # placeholder 9 and the real endpoint is in candidates.
                parts = line[len('a=candidate:'):].split()
                if len(parts) >= 6 and parts[1] == '1':   # component 1 = RTP
                    candidate = (parts[4], parts[5])
                    typ = parts[7] if len(parts) >= 8 and parts[6] == 'typ' else None
                    info = endpoints[current]
                    if info['candidate'] is None:
                        info['candidate'] = candidate
                    if typ == 'host' and info['host_candidate'] is None:
                        info['host_candidate'] = candidate
        previous = (set(self.media or ()), dict(getattr(self, 'media_ports', None) or {}))
        self.media = media
        if remote:
            ports = {}
            for mtype, info in endpoints.items():
                address, port = info['address'] or session_address, info['port']
                if port in ('9',) or not address or address == '0.0.0.0':
                    candidate = info['host_candidate'] or info['candidate']
                    if candidate is not None:
                        address, port = candidate
                ports[mtype] = '{}:{}'.format(address or '?', port)
            self.media_ports = ports
        # media added or removed during an answered call (video after audio): its call record
        # follows at once, once per renegotiation, not only at the end of the call
        leg = self.cdr
        if leg is not None and leg.answered_at is not None and leg.ended_at is None and \
                (set(self.media or ()), dict(self.media_ports or {})) != previous:
            ConnectionHandler._cdr_sync(self)
            CallRecords().save(leg)

    def init_outgoing(self, account, destination):
        self.account = account
        self.direction = 'outgoing'
        self.state = 'connecting'
        self.local_identity = SessionPartyIdentity(account.id)
        self.remote_identity = SessionPartyIdentity(destination)

    def init_incoming(self, account, originator, originator_display_name=''):
        self.account = account
        self.direction = 'incoming'
        self.state = 'connecting'
        self.local_identity = SessionPartyIdentity(account.id)
        self.remote_identity = SessionPartyIdentity(originator, originator_display_name)


class VideoroomSessionInfo(object):
    slow_download = SlowLinkDescriptor()
    slow_upload = SlowLinkDescriptor()

    # noinspection PyShadowingBuiltins
    def __init__(self, id, owner, janus_handle):
        self.type = None                  # publisher / subscriber
        self.id = id
        self.owner = owner                # type: ConnectionHandler
        self.janus_handle = janus_handle  # type: VideoroomPluginHandle
        self.chat_handler = None          # type: Optional[VideoroomChatHandler]
        self.sip_instance = None          # the client's own SIP stack's instance-id (videoroom-join), its focus participant_id
        self.parent_feed = None           # for an extra video of a participant: the participant's own publisher session
        self.label = None                 # and its name ("Camera 1")
        self.account = None               # type: Optional[AccountInfo]
        self.room = None                  # type: Optional[Videoroom]
        self.bitrate = None
        self.parent_session = None        # type: Optional[VideoroomSessionInfo]  # for subscribers this is their main session (the one used to join), for publishers is None
        self.publisher_id = None          # janus publisher ID for publishers / publisher session ID for subscribers
        self.slow_download = False
        self.slow_upload = False
        self.feeds = PublisherFeedContainer()  # keeps references to all the other participant's publisher feeds that we subscribed to
        self.cdr = None                   # type: Optional[CallLeg]  # a participant's call detail record (not an extra video's), see cdr.py

    def init_publisher(self, account, room):
        self.type = 'publisher'
        self.account = account
        self.room = room
        self.bitrate = room.config.max_bitrate
        self.chat_handler = VideoroomChatHandler(session=self)

    def init_subscriber(self, publisher_session, parent_session):
        assert publisher_session.type == parent_session.type == 'publisher'
        self.type = 'subscriber'
        self.publisher_id = publisher_session.id
        self.parent_session = parent_session
        self.account = parent_session.account
        self.room = parent_session.room
        self.bitrate = self.room.config.max_bitrate

    def __repr__(self):
        return '<{0.__class__.__name__}: type={0.type!r} id={0.id!r} janus_handle={0.janus_handle!r}>'.format(self)


class ExternalPublisherAccount(object):
    __slots__ = ('id', 'display_name')

    def __init__(self, id, display_name=''):
        self.id = id
        self.display_name = display_name


class ExternalPublisherSession(object):
    __slots__ = ('id', 'publisher_id', 'room', 'account')
    type = 'publisher'

    def __init__(self, id, publisher_id, room):
        self.id = id
        self.publisher_id = publisher_id
        self.room = room
        self.account = ExternalPublisherAccount('janus:{}'.format(id))

    def __repr__(self):
        return '<{0.__class__.__name__}: id={0.id!r} publisher_id={0.publisher_id!r}>'.format(self)


class PublisherFeedContainer(object):
    """A container for the other participant's publisher sessions that we have subscribed to"""

    def __init__(self):
        self._publishers = set()
        self._id_map = {}  # map publisher.id -> publisher and publisher.publisher_id -> publisher

    def add(self, session):
        assert session not in self._publishers
        assert session.id not in self._id_map and session.publisher_id not in self._id_map
        self._publishers.add(session)
        self._id_map[session.id] = self._id_map[session.publisher_id] = session

    def discard(self, item):  # item can be any of session, session.id or session.publisher_id
        session = self._id_map[item] if item in self._id_map else item if item in self._publishers else None
        if session is not None:
            self._publishers.discard(session)
            self._id_map.pop(session.id, None)
            self._id_map.pop(session.publisher_id, None)

    def remove(self, item):  # item can be any of session, session.id or session.publisher_id
        session = self._id_map[item] if item in self._id_map else item
        self._publishers.remove(session)
        self._id_map.pop(session.id)
        self._id_map.pop(session.publisher_id)

    def pop(self, item):  # item can be any of session, session.id or session.publisher_id
        session = self._id_map[item] if item in self._id_map else item
        self._publishers.remove(session)
        self._id_map.pop(session.id)
        self._id_map.pop(session.publisher_id)
        return session

    def clear(self):
        self._publishers.clear()
        self._id_map.clear()

    def __len__(self):
        return len(self._publishers)

    def __iter__(self):
        return iter(self._publishers)

    def __getitem__(self, key):
        return self._id_map[key]

    def __contains__(self, item):
        return item in self._id_map or item in self._publishers


_SDP_OPUS_RTPMAP = re.compile(r'^a=rtpmap:(\d+)\s+opus/', re.IGNORECASE | re.MULTILINE)


def _sdp_wants_stereo(sdp):
    """Whether an SDP (text) asks for stereo Opus: stereo=1 in the fmtp of an Opus payload type (RFC 7587)."""
    for payload_type in _SDP_OPUS_RTPMAP.findall(sdp or ''):
        fmtp = re.search(r'^a=fmtp:%s ([^\r\n]+)' % re.escape(payload_type), sdp, re.MULTILINE)
        if fmtp and any(parameter.strip().lower() == 'stereo=1' for parameter in fmtp.group(1).split(';')):
            return True
    return False


class Videoroom(object):
    def __init__(self, uri, audio, video, stereo=False):
        self.id = random.getrandbits(32)    # janus needs numeric room names
        self.uri = uri
        self.audio = audio
        self.video = video
        self.config = get_room_config(uri)
        # Stereo audio for the room's life: stereo = True in its section, or
        # its creator offers stereo Opus. Janus negotiates stereo per publisher
        # (its opusstereo); this tells the clients and the audio bridge, which
        # then joins the SIP conference room in stereo.
        self.stereo = bool(stereo or getattr(self.config, 'stereo', False))
        self.log = VideoroomLogger(self)
        # SIP routes to the conference focus, resolved once on the first leg
        # (when the room is created) and reused for the whole conference. Every
        # leg — the per-participant chat sessions and their conference-info
        # SUBSCRIBEs and REFERs — must reach the same conference bridge
        # instance, so the DNS result is cached here for the room's lifetime
        # rather than re-resolved (and immune to the global lookup cache's TTL
        # expiring mid-conference).
        self._conference_routes = None
        # Webrtc-side conference timer. Anchored to videoroom creation
        # (the moment the first WebRTC client opens this room here) and
        # used to compute the duration sent to clients in the
        # conference-participants event. Intentionally independent of
        # whatever start time the SIP focus may report — the webrtc
        # gateway runs its own clock so late joiners see consistent
        # "started N minutes ago" numbers regardless of upstream skew.
        self.start_time = time.time()
        self._active_participants = []
        self._sessions = set()  # type: Set[VideoroomSessionInfo]
        self._id_map = {}       # type: Dict[Union[str, int], VideoroomSessionInfo]  # map session.id -> session and session.publisher_id -> session
        self._shared_files = []
        self._raised_hands = []
        # SIP-side participant roster (uri -> display_text), populated
        # from SIPSessionGotConferenceInfo notifications on any chat
        # session attached to this room.
        self._sip_roster = {}  # type: Dict[str, str]
        # Last admin endpoint seen on the conference-info NOTIFY, keyed by
        # the user entity (the bridge's URI). Used to log the admin URL
        # only when it appears or changes, instead of on every NOTIFY.
        self._admin_endpoints = {}  # type: Dict[str, Tuple[str, str]]
        # Bridge-published conference admin URL and per-room token, cached
        # the first time we see them on a NOTIFY. Used to POST mute
        # commands to the conference focus's admin HTTP API on behalf
        # of the WebRTC client, so the conference's own web handler
        # stays the canonical place where mute is implemented.
        self.admin_endpoint_url = None    # type: Optional[str]
        self.admin_endpoint_token = None  # type: Optional[str]
        # Last-seen audio-level UDP endpoint advertised by the bridge
        # for this room. Cached so the destroy path can drop the
        # subscription immediately and stop the focus from continuing
        # to stream levels at us for the TTL.
        self.audio_levels_udp_endpoint = None  # type: Optional[str]
        # participant_id -> human label ("display <aor>" or just aor),
        # populated from every conference-info NOTIFY. Used by the
        # audio-level periodic log to translate the opaque per-session
        # token published over UDP back into a meaningful identity.
        # Trimmed in sync with the NOTIFY roster (entries for users no
        # longer present are removed below).
        self.participant_labels = {}  # type: Dict[str, str]
        # participant_id of the audio-bridge (the user element carrying
        # the agp-conf:audio_levels_udp_endpoint extension). Used to
        # filter the bridge out of the per-participant audio-level log
        # since its in/out is just plumbing, not a user-facing source.
        self.bridge_participant_id = None  # type: Optional[str]
        # AoR(s) of the audio bridge, learned from the conference-info
        # NOTIFY (the bridge is the User element carrying the agp-conf
        # admin/UDP extensions — the app=sylk-janus-audio-bridge marker
        # itself lives in the bridge's SIP Contact, not on the entity URI,
        # so it isn't visible here). Consulted by _EH_janus_videoroom_joined
        # to tag the bridge's Janus publisher as type='bridge' at join time.
        self.bridge_aors = set()  # type: Set[str]
        # participant_id → VideoroomSession for every WebRTC publisher
        # currently joined to this room. Rebuilt wholesale from each
        # conference-info NOTIFY (see _NH_SIPSessionGotConferenceInfo)
        # and consulted by _RH_videoroom_mute_participant to dispatch a
        # per-participant mute locally over WS instead of POSTing to
        # the conference focus's admin endpoint when the target is a
        # WebRTC peer we already own a session for.
        self.webrtc_participants_by_pid = {}  # type: Dict[str, object]
        # participant_id → user.entity (SIP URI string) for EVERY user
        # in the most recent conference-info NOTIFY, regardless of type.
        # Used by _RH_videoroom_mute_participant to build the Refer-To
        # URI when proxying a SIP-side mute as REFER ;method=MUTE so
        # the request can carry an honest SIP URI alongside the
        # disambiguating participant_id parameter.
        self.participant_uris_by_pid = {}  # type: Dict[str, str]
        # Pids the gateway has already auto-muted on join. Shared
        # across every chat_handler subscribing to this room's
        # conference-info, so the first handler that sees a brand
        # new SIP participant claims the auto-mute and the rest
        # short-circuit. Pids are pruned to current roster on every
        # NOTIFY so a rejoining participant (which gets a fresh pid
        # from the focus) is auto-muted again rather than remembered
        # forever.
        self.auto_muted_pids = set()  # type: Set[str]
        # Current SIP-side surrogate participants (callers behind the audio
        # bridge), as plain dicts ready to build VideoroomPublisher entries:
        # {id, uri, display_name, type[, muted]}, where id is the conference
        # focus's per-session token. Rebuilt at the end of every
        # conference-info NOTIFY and read by _EH_janus_videoroom_joined to
        # seed a freshly joined WebRTC client's initial participant list, so
        # a late joiner sees existing SIP callers without waiting for the
        # next NOTIFY. `type` is always 'sip' here — the bridge arrives as a
        # Janus publisher and WebRTC peers via the native publisher events.
        self.sip_participants = []  # type: List[dict]
        # Per-WebRTC-publisher speaker state from Janus audiolevel events,
        # keyed by Janus publisher_id (== VideoroomSessionInfo.publisher_id):
        # {'talking': bool, 'dbov': int|None, 'level': 0..255, 'ts': float}.
        # Written by ConnectionHandler._update_talking on talking /
        # stopped-talking events; read by the admin audio-levels endpoint.
        self.webrtc_talking = {}  # type: Dict[int, dict]
        # Admin-only snapshot of the audio bridge participant (dict with
        # id/uri/display_name/type), or None when no bridge is present.
        # Rebuilt from each conference-info NOTIFY; surfaced in the
        # management UI but kept out of sip_participants.
        self.bridge_info = None
        if self.config.record:
            makedirs(self.config.recording_dir, 0o755)
            self.log.info('created (recording on)')
        else:
            self.log.info('created')
        if self.config.video_disabled:
            self.video = False
        if self.config.persistent:
            self.read_files_from_disk()

    @property
    def duration(self):
        """Seconds elapsed since this videoroom was created on the
        webrtcgateway. Computed locally — independent of any duration
        reported by the SIP focus on the other side of the bridge.
        """
        elapsed = int(time.time() - self.start_time)
        return elapsed if elapsed >= 0 else 0

    def update_sip_roster(self, conference_info):
        """
        Apply a conference-info+xml snapshot from sipsimple to this
        videoroom's cached SIP roster. Logs each join / leave once
        (state diff is idempotent — every chat session in this room
        receives the same NOTIFY and calls this method; duplicates
        produce no extra log lines).
        """
        try:
            users = conference_info.users
        except AttributeError:
            return
        new_roster = {}
        new_admin_endpoints = {}
        bridge_admin_url = None
        bridge_admin_token = None
        bridge_udp_endpoint = None
        for u in users:
            entity = str(getattr(u, 'entity', '') or '')
            display = ''
            try:
                if u.display_text and u.display_text.value:
                    display = u.display_text.value
            except AttributeError:
                pass
            if entity:
                new_roster[entity] = display
            # The sylk-janus-audio-bridge participant carries the conference
            # admin endpoint URL + per-room token as agp-conf extensions on
            # its User element. Extract them whenever they are present, and
            # remember the most recent triple so we can log it whenever a
            # new participant joins.
            admin_url = self._extension_value(getattr(u, 'admin_endpoint_url', None))
            admin_token = self._extension_value(getattr(u, 'admin_endpoint_token', None))
            udp_endpoint = self._extension_value(getattr(u, 'audio_levels_udp_endpoint', None))
            if entity and admin_url:
                new_admin_endpoints[entity] = (admin_url, admin_token or '')
                bridge_admin_url = admin_url
                bridge_admin_token = admin_token or ''
                bridge_udp_endpoint = udp_endpoint or ''
        # Diff against previous.
        added = set(new_roster) - set(self._sip_roster)
        removed = set(self._sip_roster) - set(new_roster)
        for uri in sorted(added):
            display = new_roster[uri]
            label = '{} ({})'.format(display, uri) if display else uri
            self.log.info('{} has joined'.format(label))
            # Show the bridge-advertised endpoints alongside every new
            # arrival so the operator can correlate which admin/UDP
            # endpoint that participant should be addressed through.
            # Token is a secret — print only a short prefix.
            if bridge_admin_url:
                token_preview = (bridge_admin_token[:6] + '…') if bridge_admin_token else '(no token)'
                udp_text = bridge_udp_endpoint or '(no UDP)'
                self.log.info('  bridge admin: {url} token={token} udp={udp}'.format(
                    url=bridge_admin_url, token=token_preview, udp=udp_text))
        for uri in sorted(removed):
            display = self._sip_roster[uri]
            label = '{} ({})'.format(display, uri) if display else uri
            self.log.info('{} has left'.format(label))
        self._sip_roster = new_roster
        # Log every change to an admin endpoint advertised by a bridge
        # participant. We log on first appearance and again any time the
        # URL or token value changes (token rotation, server restart with
        # a new room token, IP change, etc.). When the bridge disappears
        # the endpoint vanishes from the payload — log that too.
        for entity, (url, token) in new_admin_endpoints.items():
            if self._admin_endpoints.get(entity) == (url, token):
                continue
            # Token is a secret — only print a short prefix so it doesn't
            # end up in shared log archives in full.
            token_preview = (token[:6] + '…') if token else '(no token)'
            self.log.info('bridge admin endpoint advertised by {entity}: {url} token={token}'.format(
                entity=entity, url=url, token=token_preview))
        for entity in set(self._admin_endpoints) - set(new_admin_endpoints):
            self.log.info('bridge admin endpoint withdrawn by {entity}'.format(entity=entity))
        self._admin_endpoints = new_admin_endpoints

    @staticmethod
    def _extension_value(element):
        """Unwrap a sipsimple XML extension element to its plain Python value.

        The agp-conf extensions (admin_endpoint_url, admin_endpoint_token)
        are XMLStringElement instances — calling `.value` (or str()) yields
        the underlying text. We accept either form and return None when
        the element is missing or empty.
        """
        if element is None:
            return None
        for attr in ('value',):
            v = getattr(element, attr, None)
            if v is not None and v != '':
                return v
        try:
            text = str(element).strip()
            return text or None
        except Exception:
            return None

    @property
    def active_participants(self):
        return self._active_participants

    @active_participants.setter
    def active_participants(self, participant_list):
        unknown_participants = set(participant_list).difference(self._id_map)
        if unknown_participants:
            raise ValueError('unknown participant session id: {}'.format(', '.join(unknown_participants)))
        if self._active_participants != participant_list:
            self._active_participants = participant_list
            self.log.info('active participants: {}'.format(', '.join(self._active_participants) or None))
            self._update_bitrate()

    @property
    def raised_hands(self):
        return self._raised_hands

    @raised_hands.setter
    def raised_hands(self, session_id):
        if session_id in self._raised_hands:
            self.log.info('{session} lowers hand '.format(session=session_id))
            self._raised_hands.remove(session_id)
        else:
            self.log.info('{session} raises hand '.format(session=session_id))
            self._raised_hands.append(session_id)

    def _log_participants(self):
        """Log the full current participant roster.

        Called whenever the participant list changes (join / leave /
        clear) so the server log always carries a complete snapshot of
        who is in the room, not just the incremental "X has joined / has
        left" line. Each entry is "<aor> [<session-id>]" so multiple
        devices sharing one AoR (same account.id, different session) are
        individually visible rather than collapsing into a single name.
        """
        participants = ['{session.account.id} [{session.id}]'.format(session=session)
                        for session in sorted(self._sessions, key=lambda s: (s.account.id, s.id))]
        self.log.info('participants ({count}): {roster}'.format(
            count=len(participants), roster=', '.join(participants) or '(none)'))

    def get_conference_routes(self, log):
        """Resolve the SIP routes to this room's conference focus once and cache
        them for the room's lifetime. Every leg to the focus must reach the same
        conference bridge instance, so the lookup is done on the first leg (when
        the room is created) and the result reused for the whole conference.
        Raises DNSLookupError if the initial lookup fails (it is not cached)."""
        if self._conference_routes is not None:
            return self._conference_routes
        sip_account = DefaultAccount()
        sip_settings = SIPSimpleSettings()
        if sip_account.sip.outbound_proxy is not None:
            lookup_uri = SIPURI(host=sip_account.sip.outbound_proxy.host, port=sip_account.sip.outbound_proxy.port, parameters={'transport': sip_account.sip.outbound_proxy.transport})
        else:
            lookup_uri = SIPURI.parse('sip:%s' % self.uri.replace('videoconference', 'conference', 1))
        routes = _cached_lookup_sip_proxy(lookup_uri, sip_settings.sip.transport_list, log)
        self._conference_routes = routes
        return routes

    def add(self, session):
        assert session not in self._sessions
        assert session.publisher_id is not None
        assert session.publisher_id not in self._id_map and session.id not in self._id_map
        self._sessions.add(session)
        self._id_map[session.id] = self._id_map[session.publisher_id] = session
        self.log.info('{session.account.id} has joined'.format(session=session))
        self._log_participants()
        self._update_bitrate()
        if self._active_participants:
            session.owner.send(sylkrtc.VideoroomConfigureEvent(session=session.id, active_participants=self._active_participants, originator='videoroom'))
        if self._shared_files:
            session.owner.send(sylkrtc.VideoroomFileSharingEvent(session=session.id, files=self._shared_files))
        if self._raised_hands:
            session.owner.send(sylkrtc.VideoroomRaisedHandsEvent(session=session.id, raised_hands=self._raised_hands))

        if self.config.invite_participants and len(self._sessions) == 1:
            originator = sylkrtc.SIPIdentity(uri=session.account.id, display_name=session.account.display_name)
            for participant in self.config.invite_participants:
                if session.account.id != participant:
                    push.conference_invite(originator=originator, destination=participant, room=self.uri, call_id=session.id, audio=self.audio, video=self.video)

    # noinspection DuplicatedCode
    def discard(self, session):
        if session in self._sessions:
            self._sessions.discard(session)
            self._id_map.pop(session.id, None)
            self._id_map.pop(session.publisher_id, None)
            self.log.info('{session.account.id} has left'.format(session=session))
            self._log_participants()
            if session.id in self._active_participants:
                self._active_participants.remove(session.id)
                self.log.info('active participants: {}'.format(', '.join(self._active_participants) or None))
                for session in self._sessions:
                    session.owner.send(sylkrtc.VideoroomConfigureEvent(session=session.id, active_participants=self._active_participants, originator='videoroom'))
            self._update_bitrate()

    # noinspection DuplicatedCode
    def remove(self, session):
        self._sessions.remove(session)
        self._id_map.pop(session.id)
        self._id_map.pop(session.publisher_id)
        self.log.info('{session.account.id} has left'.format(session=session))
        self._log_participants()
        if session.id in self._active_participants:
            self._active_participants.remove(session.id)
            self.log.info('active participants: {}'.format(', '.join(self._active_participants) or None))
            for session in self._sessions:
                session.owner.send(sylkrtc.VideoroomConfigureEvent(session=session.id, active_participants=self._active_participants, originator='videoroom'))
        self._update_bitrate()

    def clear(self):
        for session in self._sessions:
            self.log.info('{session.account.id} has left'.format(session=session))
        self._active_participants = []
        self._shared_files = []
        self._sessions.clear()
        self._id_map.clear()
        self._log_participants()

    def allow_uri(self, uri):
        config = self.config
        if config.access_policy == 'allow,deny':
            return config.allow.match(uri) and not config.deny.match(uri)
        else:
            return not config.deny.match(uri) or config.allow.match(uri)

    def add_file(self, upload_request):
        self._write_file(upload_request)

    def get_file(self, filename):
        path = os.path.join(self.config.filesharing_dir, filename)
        if os.path.exists(path):
            return path
        else:
            raise LookupError('file does not exist')

    @staticmethod
    def _fix_path(path):
        name, extension = os.path.splitext(path)
        for x in count(0, step=-1):
            path = '{}{}{}'.format(name, x or '', extension)
            if not os.path.exists(path) and not os.path.islink(path):
                return path

    @run_in_thread('file-io')
    def _write_file(self, upload_request):
        makedirs(self.config.filesharing_dir)
        path = self._fix_path(os.path.join(self.config.filesharing_dir, upload_request.shared_file.filename))
        upload_request.shared_file.filename = os.path.basename(path)
        meta_path = os.path.join(self.config.filesharing_dir, f'meta-{upload_request.shared_file.filename}')
        try:
            with open(path, 'wb') as output_file:
                copyfileobj(upload_request.content, output_file)
            with open(meta_path, 'w+') as output_file:
                output_file.write(json.dumps(upload_request.shared_file.__data__))
        except (OSError, IOError):
            upload_request.had_error = True
            unlink(path)
        self._write_file_done(upload_request)

    @run_in_twisted_thread
    def _write_file_done(self, upload_request):
        if upload_request.had_error:
            upload_request.deferred.errback(InternalServerError('could not save file'))
        else:
            self._shared_files.append(upload_request.shared_file)
            for session in self._sessions:
                session.owner.send(sylkrtc.VideoroomFileSharingEvent(session=session.id, files=[upload_request.shared_file]))
            upload_request.deferred.callback('OK')

    @run_in_thread('file-io')
    def read_files_from_disk(self):
        with os.scandir(self.config.filesharing_dir) as file_list:
            for entry in file_list:
                if not entry.name.startswith('.') and entry.is_file() and not entry.name.startswith('meta-'):
                    try:
                        with open(os.path.join(self.config.filesharing_dir, f'meta-{entry.name}'), 'r') as f:
                            content = f.read()
                    except (OSError, IOError):
                        continue
                    try:
                        test = json.loads(content)
                    except (json.JSONDecodeError):
                        continue
                    shared_file = sylkrtc.SharedFile(**test)
                    self._shared_files.append(shared_file)

    def cleanup(self):
        if not self.config.persistent:
            self._remove_files()

    @run_in_thread('file-io')
    def _remove_files(self):
        rmtree(self.config.filesharing_dir, ignore_errors=True)

    def _update_bitrate(self):
        if self._sessions:
            if self._active_participants:
                # todo: should we use max_bitrate / 2 or max_bitrate for each active participant if there are 2 active participants?
                active_participant_bitrate = self.config.max_bitrate // len(self._active_participants)
                other_participant_bitrate = 100000
                self.log.debug('participant bitrate is {} (active) / {} (others)'.format(active_participant_bitrate, other_participant_bitrate))
                for session in self._sessions:
                    if session.id in self._active_participants:
                        bitrate = active_participant_bitrate
                    else:
                        bitrate = other_participant_bitrate
                    if session.bitrate != bitrate:
                        session.bitrate = bitrate
                        session.janus_handle.message(janus.VideoroomUpdatePublisher(bitrate=bitrate), _async=True)
            else:
                bitrate = self.config.max_bitrate // limit(len(self._sessions) - 1, min=1)
                self.log.debug('participant bitrate is {}'.format(bitrate))
                for session in self._sessions:
                    if session.bitrate != bitrate:
                        session.bitrate = bitrate
                        session.janus_handle.message(janus.VideoroomUpdatePublisher(bitrate=bitrate), _async=True)

    # todo: make Videoroom be a context manager that is retained/released on enter/exit and implement __nonzero__ to be different from __len__
    # todo: so that a videoroom is not accidentally released by the last participant leaving while a new participant waits to join
    # todo: this needs a new model for communication with janus and the client that is pseudo-synchronous (uses green threads)

    def __len__(self):
        return len(self._sessions)

    def __iter__(self):
        return iter(self._sessions)

    def __getitem__(self, key):
        return self._id_map[key]

    def __contains__(self, item):
        return item in self._id_map or item in self._sessions


SessionT = TypeVar('SessionT', SIPSessionInfo, VideoroomSessionInfo)


class SessionContainer(Sized, Iterable[SessionT], Container[SessionT], Generic[SessionT]):
    def __init__(self):
        self._sessions = set()
        self._id_map = {}  # map session.id -> session and session.janus_handle.id -> session

    def add(self, session):
        assert session not in self._sessions
        assert session.id not in self._id_map and session.janus_handle.id not in self._id_map
        self._sessions.add(session)
        self._id_map[session.id] = self._id_map[session.janus_handle.id] = session

    def discard(self, item):  # item can be any of session, session.id or session.janus_handle.id
        session = self._id_map[item] if item in self._id_map else item if item in self._sessions else None
        if session is not None:
            self._sessions.discard(session)
            self._id_map.pop(session.id, None)
            self._id_map.pop(session.janus_handle.id, None)

    def remove(self, item):  # item can be any of session, session.id or session.janus_handle.id
        session = self._id_map[item] if item in self._id_map else item
        self._sessions.remove(session)
        self._id_map.pop(session.id)
        self._id_map.pop(session.janus_handle.id)

    def pop(self, item):  # item can be any of session, session.id or session.janus_handle.id
        session = self._id_map[item] if item in self._id_map else item
        self._sessions.remove(session)
        self._id_map.pop(session.id)
        self._id_map.pop(session.janus_handle.id)
        return session

    def clear(self):
        self._sessions.clear()
        self._id_map.clear()

    def __len__(self):
        return len(self._sessions)

    def __iter__(self):
        return iter(self._sessions)

    def __getitem__(self, key):
        return self._id_map[key]

    def __contains__(self, item):
        return item in self._id_map or item in self._sessions


class OperationName(str):
    __normalizer__ = str.maketrans('-', '_')

    @property
    def normalized(self):
        return self.translate(self.__normalizer__)


class Operation(object):
    __slots__ = 'type', 'name', 'data'
    __types__ = 'request', 'event'

    # noinspection PyShadowingBuiltins
    def __init__(self, type, name, data):
        if type not in self.__types__:
            raise ValueError("Can't instantiate class {.__class__.__name__} with unknown type: {!r}".format(self, type))
        self.type = type
        self.name = OperationName(name)
        self.data = data


class APIError(Exception):
    pass


@implementer(IBodyProducer)
class _BytesProducer(object):
    """Minimal IBodyProducer wrapping a fixed bytes payload, for use with
    twisted.web.client.Agent.request when you need to ship a JSON body
    along with a POST. Single-shot — consumer writes the whole buffer
    once and the deferred fires.
    """

    def __init__(self, body):
        self.body = body
        self.length = len(body)

    def startProducing(self, consumer):
        consumer.write(self.body)
        return defer.succeed(None)

    def pauseProducing(self):
        pass

    def stopProducing(self):
        pass


class GreenEvent(object):
    def __init__(self):
        self._event = coros.event()

    def set(self):
        if self._event.ready():
            return
        self._event.send(True)

    def is_set(self):
        return self._event.ready()

    def clear(self):
        if self._event.ready():
            self._event.reset()

    def wait(self):
        return self._event.wait()


class _SipFocusReferralFailed(Exception):
    def __init__(self, data):
        self.data = data


# Process-wide cache for SipFocusReferralHandler DNS lookups.
#
# Every REFER (invite or BYE) does a NAPTR/SRV lookup for the focus or
# outbound-proxy host, which can add 100–300 ms per kick on a slow
# resolver — and the kick path fires N REFERs in parallel when a
# WebRTC user leaves, so the lookups stack. The hostname / SRV records
# we resolve here don't change during a conference's lifetime, so a
# short-lived in-memory cache is safe and shaves the latency to ~0
# after the first lookup.
#
# Key: (lookup_uri_string, transport_list_tuple).
# Value: (routes_list, expiry_unix_ts).
# TTL: 5 minutes — long enough to cover the lifetime of any single
# conference, short enough that a real SRV change is picked up on the
# next conference.
_SIP_PROXY_LOOKUP_CACHE = {}
_SIP_PROXY_LOOKUP_TTL = 300  # seconds


def _cached_lookup_sip_proxy(lookup_uri, transport_list, log):
    """Look up SIP proxy routes for ``lookup_uri`` over ``transport_list``,
    returning a cached result when available and fresh. On a miss the
    DNS lookup is performed inline (same thread, same blocking semantics
    as the underlying ``DNSLookup().lookup_sip_proxy().wait()`` call),
    then cached. Raises ``DNSLookupError`` like the wrapped call.
    """
    key = (str(lookup_uri), tuple(transport_list))
    now = time.time()
    entry = _SIP_PROXY_LOOKUP_CACHE.get(key)
    if entry is not None:
        routes, expiry = entry
        if expiry > now:
            log.info('[conference] DNS lookup for {} (transports={}) — cache hit ({} route(s), {}s left)'.format(
                lookup_uri, list(transport_list), len(routes), int(expiry - now)))
            return routes
        # Stale; drop so a fresh miss is logged below.
        _SIP_PROXY_LOOKUP_CACHE.pop(key, None)
    log.info('[conference] DNS lookup for {} (transports={})'.format(
        lookup_uri, list(transport_list)))
    routes = DNSLookup().lookup_sip_proxy(lookup_uri, list(transport_list)).wait()
    _SIP_PROXY_LOOKUP_CACHE[key] = (routes, now + _SIP_PROXY_LOOKUP_TTL)
    return routes


GATEWAY_FEATURES = ['sip-instance', 'multiple-video-feeds']      # announced in the ready event (sylkrtc.ReadyEvent)
MAX_EXTRA_VIDEOS = 4     # extra videos (videoroom-join with parent) per participant


def _extra_video_fields(session):
    """parent and label of an extra video of a participant, for its publisher entry (none otherwise)."""
    parent = getattr(session, 'parent_feed', None)
    if parent is None:
        return {}
    return dict(parent=parent.id, label=session.label or 'Camera')


def _sip_instance_participant_id(value):
    """The focus's participant_id for a +sip.instance (conference Room._device_id_from_contact):
    the urn:uuid wrapper and quoting stripped, only token-safe characters kept; None if empty."""
    if not value:
        return None
    value = str(value).strip().strip('"').strip()
    if value.startswith('<') and value.endswith('>'):
        value = value[1:-1].strip()
    if value.lower().startswith('urn:uuid:'):
        value = value[len('urn:uuid:'):]
    value = re.sub(r'[^A-Za-z0-9._~-]', '', value)
    return value or None


# Video negotiation, for the log: why a participant sends or gets no video

_AUXILIARY_CODECS = ('RTX', 'RED', 'ULPFEC', 'FLEXFEC-03')


def _sdp_video(sdp):
    """(state, codecs) of the m=video of an SDP: state is its direction, or 'no m=video' / 'rejected (port 0)';
    codecs are 'H264/90000 (PT 96, profile-level-id=42e01f;packetization-mode=1)', RTX / RED / FEC left out."""
    sdp = sdp or ''
    match = re.search(r'^m=video (\d+) [^ ]+ ([^\r\n]*)', sdp, re.M)
    if match is None:
        return 'no m=video', []
    rest = sdp[match.end():]
    next_media = re.search(r'^m=', rest, re.M)
    section = rest[:next_media.start()] if next_media else rest
    if match.group(1) == '0' and 'a=bundle-only' not in section:
        return 'rejected (port 0)', []
    direction = re.search(r'^a=(sendrecv|sendonly|recvonly|inactive)\s*$', section, re.M)
    codecs = []
    for pt in match.group(2).split():
        rtpmap = re.search(r'^a=rtpmap:%s ([^\r\n]+)' % re.escape(pt), section, re.M)
        name = rtpmap.group(1).strip() if rtpmap else 'PT %s' % pt
        if name.partition('/')[0].upper() in _AUXILIARY_CODECS:
            continue
        fmtp = re.search(r'^a=fmtp:%s ([^\r\n]+)' % re.escape(pt), section, re.M)
        codecs.append('%s (PT %s, %s)' % (name, pt, fmtp.group(1).strip()) if fmtp else '%s (PT %s)' % (name, pt))
    return direction.group(1) if direction else 'sendrecv', codecs


def _sdp_sections(sdp):
    """(session part, [m-line sections, each from its m= line])."""
    starts = [match.start() for match in re.finditer(r'^m=', sdp, re.M)]
    if not starts:
        return sdp, []
    return sdp[:starts[0]], [sdp[start:end] for start, end in zip(starts, starts[1:] + [len(sdp)])]


def _sdp_mid(section):
    match = re.search(r'^a=mid:([^\r\n]+)', section, re.M)
    return match.group(1).strip() if match else None


def _complete_answer(offer, answer):
    """The answer with an m-line for every one of the offer, in its order. A SIP far end that does not take a medium
    may leave its m-line out of the answer (playback answers an audio+video offer with audio only), Janus passes that
    on, and an answer without every offered m-line is invalid (RFC 3264 6): browsers and GStreamer's webrtcbin
    refuse it, ICE never starts and Janus hangs up. Missing ones are added as rejected (port 0), matched by a=mid;
    the answer as it is when it already matches or has no mids."""
    if not offer or not answer:
        return answer
    offer_head, offered = _sdp_sections(offer)
    head, sections = _sdp_sections(answer)
    by_mid = {_sdp_mid(section): section for section in sections}
    if None in by_mid or [_sdp_mid(section) for section in sections] == [_sdp_mid(section) for section in offered]:
        return answer
    newline = '\r\n' if '\r\n' in answer else '\n'
    # webrtcbin wants ICE credentials (and DTLS ones) on every m-line, a rejected one too: those of the answer's
    shared = []
    for attribute in ('ice-ufrag', 'ice-pwd', 'setup', 'fingerprint'):
        if re.search(r'^a=%s:' % attribute, head, re.M):
            continue
        for section in sections:
            match = re.search(r'^a=%s:[^\r\n]+' % attribute, section, re.M)
            if match:
                shared.append(match.group(0))
                break
    completed = []
    for section in offered:
        mid = _sdp_mid(section)
        if mid in by_mid:
            completed.append(by_mid[mid])
            continue
        media, proto, payloads = re.match(r'm=(\w+) \d+ ([^ \r\n]+) ?([^\r\n]*)', section).groups()
        lines = ['m={} 0 {} {}'.format(media, proto, (payloads.split() or ['0'])[0]), 'c=IN IP4 0.0.0.0', 'a=inactive'] + shared
        if mid is not None:
            lines.append('a=mid:{}'.format(mid))
        completed.append(newline.join(lines) + newline)
    if not head.endswith(newline):
        head += newline
    return head + ''.join(section if section.endswith(newline) else section + newline for section in completed)


def _video_text(sdp):
    """'H264/90000 (PT 96, ...), sendonly', or 'none: rejected (port 0)'."""
    state, codecs = _sdp_video(sdp)
    if not codecs:
        return 'none: %s' % (state if state in ('no m=video', 'rejected (port 0)') else '%s, no codecs' % state)
    return '%s, %s' % (', '.join(codecs), state)


def _has_video(sdp):
    state, codecs = _sdp_video(sdp)
    return bool(codecs) and state != 'inactive'


def _room_video_rule(room):
    """What the room's Janus configuration asks of video."""
    if not room.video:
        return 'video is disabled in this room'
    config = room.config
    rule = 'room codec %s' % config.video_codec
    if 'h264' in str(config.video_codec).split(',') and getattr(config, 'h264_profile', None):
        rule += ' profile-level-id %s' % config.h264_profile
    return rule


def _is_phone_uri(uri):
    """Whether a SIP URI is a telephone number (+31201234567@host, 0201234567@host, user=phone)."""
    user = uri.user.decode() if isinstance(uri.user, bytes) else str(uri.user or '')
    parameters = getattr(uri, 'parameters', None) or {}
    kind = parameters.get('user', '')
    kind = kind.decode() if isinstance(kind, bytes) else str(kind or '')
    if kind.lower() == 'phone':
        return True
    digits = user.lstrip('+').replace('-', '').replace('.', '').replace(' ', '')
    return bool(digits) and digits.isdigit()


@implementer(IObserver)
class SipFocusReferralHandler(object):
    def __init__(self, focus_uri, participant_uri, account, log, status_callback=None, method='INVITE', refer_to_extra_params=None):
        self.focus_uri = focus_uri
        self.participant_uri = participant_uri
        self.account = account
        self.log = log
        self.status_callback = status_callback
        # Refer-To method parameter (RFC 4488). 'INVITE' = invite the
        # named URI into the conference; 'BYE' = ask the focus to BYE
        # the named URI out of the conference (RFC 4579); 'MUTE' /
        # 'UNMUTE' = ask the focus to mute / unmute the named participant
        # (sylk extension, handled by the conference application). Anything
        # else is rejected upstream by the focus (488). Default 'INVITE'
        # preserves the original behaviour of every existing caller.
        self.method = (method or 'INVITE').upper()
        # Optional extra Refer-To header parameters appended after the
        # standard ones. Currently used by the MUTE / UNMUTE path to
        # carry `participant_id=<token>` for disambiguating between
        # devices sharing one AoR; safe to add for any method (the
        # focus simply ignores params it doesn't know).
        self.refer_to_extra_params = dict(refer_to_extra_params or {})
        self._channel = coros.queue()
        self._referral = None
        # Set by _safe_run when the handler completes (success or
        # failure). Callers that need to serialise on REFER completion
        # — e.g. the last-publisher auto-kick path in
        # _cleanup_videoroom_session, which must hold the chat session
        # open until every REFER has been dispatched — wait() on this.
        self._done_event = GreenEvent()

    def _emit_status(self, state, code=None, reason=None):
        if self.status_callback is None:
            return
        try:
            self.status_callback(str(self.participant_uri), state, code, reason)
        except Exception as e:
            self.log.warning('REFER status callback failed: {}'.format(e))

    def start(self):
        self.log.info('[conference] SipFocusReferralHandler.start() method={} for {} -> {}'.format(
            self.method, self.participant_uri, self.focus_uri))
        proc.spawn(self._safe_run)

    def _safe_run(self):
        try:
            self._run()
        except Exception as e:
            self.log.exception('[conference] SipFocusReferralHandler crashed for {}: {}'.format(
                self.participant_uri, e))
            try:
                self._emit_status('failed', 0, 'internal error: {}'.format(e))
            except Exception:
                pass
        finally:
            # Always signal completion so waiters don't hang. Both
            # success and crash paths land here.
            try:
                self._done_event.set()
            except Exception:
                pass

    def wait(self, timeout=None):
        """
        Block the calling green thread until this REFER has finished
        (the underlying _safe_run greenlet exited). Optional timeout
        in seconds; without one the wait is unbounded but bounded in
        practice by the REFER send-timeout (30 s) plus the drain loop.
        Used by the last-WebRTC-publisher auto-kick path so the chat
        session stays alive until every kick REFER is dispatched.
        """
        if timeout is None:
            self._done_event.wait()
            return True
        try:
            with api.timeout(timeout):
                self._done_event.wait()
            return True
        except api.TimeoutError:
            return False

    def _run(self):
        #self.log.info('[conference] _run entered for {} (focus={})'.format(
        #    self.participant_uri, self.focus_uri))
        notification_center = NotificationCenter()
        settings = SIPSimpleSettings()
        try:
            sip_account = DefaultAccount()
            if sip_account.sip.outbound_proxy is not None and sip_account.sip.outbound_proxy.transport in settings.sip.transport_list:
                lookup_uri = SIPURI(host=sip_account.sip.outbound_proxy.host,
                                    port=sip_account.sip.outbound_proxy.port,
                                    parameters={'transport': sip_account.sip.outbound_proxy.transport})
            else:
                lookup_uri = self.focus_uri
            # _cached_lookup_sip_proxy logs the lookup itself, including
            # whether it was a cache hit. Don't duplicate the log line
            # here. On a hit the underlying DNSLookup() is not invoked,
            # so reuses of the same proxy/focus for follow-up REFERs
            # (auto-kick batch, repeat invites) skip the resolver hop.
            try:
                routes = _cached_lookup_sip_proxy(lookup_uri, settings.sip.transport_list, self.log)
            except DNSLookupError as e:
                self.log.warning('[conference] REFER to focus {} for {}: DNS lookup failed: {}'.format(self.focus_uri, self.participant_uri, e))
                self._emit_status('failed', 0, 'DNS lookup failed')
                return
            self.log.info('[conference] DNS lookup returned {} route(s) for {}'.format(len(routes), self.participant_uri))
            try:
                from_uri = SIPURI.parse(self.account.uri)
            except SIPCoreError:
                self.log.warning('[conference] REFER to focus {} for {}: invalid account URI'.format(self.focus_uri, self.participant_uri))
                self._emit_status('failed', 0, 'Invalid account URI')
                return
            credentials = Credentials(username=from_uri.user,
                                      password=self.account.password.encode('utf-8'),
                                      digest=True)
            deadline = time.time() + 30
            for route in routes:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                transport = route.transport
                parameters = {} if transport == 'udp' else {'transport': transport}
                contact_uri = SIPURI(user=sip_account.contact.username,
                                     host=SIPConfig.local_ip.normalized,
                                     port=getattr(Engine(), '{}_port'.format(transport)),
                                     parameters=parameters)
                refer_to_header = ReferToHeader(str(self.participant_uri))
                refer_to_header.parameters['method'] = self.method
                # `media` only makes sense for INVITE — it tells the
                # conference's IncomingReferralHandler which media to
                # invite with. A SIP address gets audio and chat (it can
                # add video itself, joining the video room); a telephone
                # number gets audio only, as PSTN gateways and phones may
                # reject a whole INVITE with an m= line they do not know
                # (MSRP). The comma needs the value quoted (RFC 3261
                # generic-param). For BYE / MUTE / UNMUTE the focus does
                # not look at media, so it is left out for those.
                if self.method == 'INVITE':
                    refer_to_header.parameters['media'] = 'audio' if _is_phone_uri(self.participant_uri) else '"audio,chat"'
                # Append any extra params the caller asked for (e.g.
                # `participant_id=<token>` on a MUTE / UNMUTE REFER).
                # Done after the standard params so the caller cannot
                # accidentally clobber `method` / `media`.
                for _k, _v in self.refer_to_extra_params.items():
                    if _k in ('method', 'media'):
                        continue
                    refer_to_header.parameters[_k] = _v
                self.log.info('[conference] sending REFER for {} via route {}:{}/{}'.format(
                    self.participant_uri, route.address, route.port, transport))
                referral = Referral(self.focus_uri,
                                    FromHeader(from_uri, self.account.display_name),
                                    ToHeader(self.focus_uri),
                                    refer_to_header,
                                    ContactHeader(contact_uri),
                                    RouteHeader(route.uri),
                                    credentials)
                notification_center.add_observer(self, sender=referral)
                try:
                    referral.send_refer(timeout=limit(remaining, min=1, max=5))
                except SIPCoreError as e:
                    notification_center.remove_observer(self, sender=referral)
                    self.log.warning('[conference] REFER to focus {} for {}: send failed: {}'.format(self.focus_uri, self.participant_uri, e))
                    continue
                self._referral = referral
                self.log.info('[conference] REFER sent for {} — entering notification drain'.format(self.participant_uri))
                break
            else:
                self.log.warning('[conference] REFER to focus {} for {}: no usable routes'.format(self.focus_uri, self.participant_uri))
                self._emit_status('failed', 0, 'No usable routes')
                return
            final_code = None
            final_reason = None
            saw_start = False
            try:
                while True:
                    notification = self._channel.wait()
                    self.log.debug('[conference] drain got notification {} for {}'.format(notification.name, self.participant_uri))
                    if notification.name == 'SIPReferralDidStart':
                        saw_start = True
                        continue
                    if notification.name == 'SIPReferralGotNotify':
                        body = getattr(notification.data, 'body', None)
                        event_name = getattr(notification.data, 'event', None)
                        self.log.debug('[conference] NOTIFY from focus {} for {}: event={!r} body={!r}'.format(self.focus_uri, self.participant_uri, event_name, body))
                        if body:
                            if isinstance(body, bytes):
                                try:
                                    body_str = body.decode('utf-8', errors='replace')
                                except Exception:
                                    body_str = ''
                            else:
                                body_str = body
                            match = None
                            try:
                                match = sipfrag_re.match(body_str)
                            except Exception as e:
                                self.log.warning('[conference] sipfrag_re match raised on {!r}: {}'.format(body_str, e))
                            if match is None:
                                self.log.info('[conference] NOTIFY body did not match sipfrag pattern: {!r}'.format(body_str))
                            else:
                                try:
                                    code = int(match.group('code'))
                                except (ValueError, IndexError):
                                    code = None
                                reason = None
                                try:
                                    reason = match.group('reason')
                                except IndexError:
                                    pass
                                if code is not None:
                                    final_code = code
                                    final_reason = reason
                                    if code >= 200:
                                        state = 'failed' if code >= 300 else 'success'
                                    else:
                                        state = 'progress'
                                    self.log.info('[conference] REFER for {} -> {} {} (state={})'.format(
                                        self.participant_uri, code, reason, state))
                                    self._emit_status(state, code, reason)
                    elif notification.name == 'SIPReferralDidEnd':
                        self.log.info('[conference] REFER subscription ended for {} (final {} {}, saw_start={})'.format(
                            self.participant_uri, final_code, final_reason, saw_start))
                        break
            except _SipFocusReferralFailed as e:
                self.log.warning('[conference] REFER to focus {} for {}: {} {}'.format(
                    self.focus_uri, self.participant_uri, e.data.code, e.data.reason))
                self._emit_status('failed', e.data.code, e.data.reason)
            else:
                if final_code is not None and final_code >= 300:
                    self.log.warning('[conference] REFER to SIP focus {} to invite {} failed: {} {}'.format(
                        self.focus_uri, self.participant_uri, final_code, final_reason))
                else:
                    self.log.info('[conference] REFER to SIP focus {} to invite {} completed (final {} {})'.format(
                        self.focus_uri, self.participant_uri, final_code, final_reason))
                    if final_code is None:
                        self._emit_status('success', 200, 'OK')
            finally:
                if self._referral is not None:
                    notification_center.remove_observer(self, sender=self._referral)
        finally:
            self._referral = None

    @run_in_twisted_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_SIPReferralDidStart(self, notification):
        self._channel.send(notification)

    def _NH_SIPReferralDidEnd(self, notification):
        self._channel.send(notification)

    def _NH_SIPReferralDidFail(self, notification):
        self._channel.send_exception(_SipFocusReferralFailed(notification.data))

    def _NH_SIPReferralGotNotify(self, notification):
        self._channel.send(notification)


# The messages a client sends that are also sent, as a replicated copy, to its
# account's own contacts: what its other devices show as sent.
REPLICATED_CONTENT_TYPES = ('text/plain', 'text/html', 'application/sylk-file-transfer', 'application/sylk-location-sharing')


# noinspection PyPep8Naming
@implementer(IObserver)
class ConnectionHandler(object):

    janus = JanusBackend()

    # Minimum seconds between REGISTER attempts for one account, indexed by
    # the number of consecutive registration failures (last entry = ceiling).
    # See _schedule_account_register.
    registration_backoff_intervals = (0, 2, 4, 8, 16, 32, 60, 120)

    def __init__(self, protocol):
        self.protocol = protocol
        self.device_id = base64.b64encode(hashlib.md5(protocol.peer.encode('utf-8')).digest()).rstrip(b'=\n').decode('utf-8')
        # Per-connection SIP instance-id (RFC 5626), advertised as the
        # +sip.instance Contact parameter on this connection's conference
        # chat sessions. Deterministically derived from device_id so it is
        # stable for the connection and reproducible. Sent as a urn:uuid so
        # the conference focus adopts it (after sanitisation) as that
        # endpoint's participant_id — giving us a reliable key to map a
        # focus conference-info endpoint back to this exact WebRTC device
        # instead of guessing by AoR. str() form is hyphen-hex, which the
        # focus's participant_id sanitiser preserves unchanged.
        self.sip_instance_id = uuid.uuid5(uuid.NAMESPACE_URL, 'sylk-webrtc-device:{}'.format(self.device_id))
        self.janus_session = None      # type: Optional[JanusSession]
        self.accounts_map = {}         # account ID -> account
        # The message events sent to the client, so a forked SIP copy of one (see
        # WebRTCGatewayApplication._forked_to_contact) is not sent again:
        self._outgoing_sent = deque(maxlen=256)    # message IDs of its account's own messages
        self._incoming_sent = deque(maxlen=256)    # ('message', ID) and ('imdn', ID, state) of those it got
        self._replicated_sent = deque(maxlen=256)  # message IDs sent from this connection and shown on the other devices
        self.devices_map = {}          # device ID -> account
        self.connections_map = {}      # peer connection -> account
        self.sip_backends = {}         # SIP backend name -> SIPBackend (created on demand)
        self.sip_sessions = SessionContainer()        # type: SessionContainer[SIPSessionInfo]        # incoming and outgoing SIP sessions
        self.videoroom_sessions = SessionContainer()  # type: SessionContainer[VideoroomSessionInfo]  # publisher and subscriber sessions in video rooms
        self.videoroom_relay = VideoroomRelay(self)   # requests for rooms living on another node, see videoroom_home.py
        self.relayed_by = VideoroomHomes().relaying_node(protocol.peer)  # the node relaying this connection's video rooms, if another node does
        self.ready_event = GreenEvent()
        self.resolver = DNSLookup()
        self.proc = proc.spawn(self._operations_handler)
        self.operations_queue = coros.queue()
        self.log = ConnectionLogger(self)
        self.state = None
        self._stop_pending = False
        self.decline_code = JanusConfig.decline_code or 486

    @run_in_green_thread
    def start(self):
        self.state = 'starting'
        try:
            self.janus_session = JanusSession()
        except Exception as e:
            self.state = 'failed'
            self.log.warning('could not create session, disconnecting: %s' % e)
            if self._stop_pending:  # if stop was already called it means we were already disconnected
                self.stop()
            else:
                self.protocol.disconnect(3000, str(e))
        else:
            self.state = 'started'
            self.ready_event.set()
            if self._stop_pending:
                self.stop()
            else:
                self.send(sylkrtc.ReadyEvent(features=GATEWAY_FEATURES))

    def stop(self):
        self.videoroom_relay.close()
        if self.state in (None, 'starting'):
            self._stop_pending = True
            return
        self.state = 'stopping'
        self._stop_pending = False
        if self.proc is not None:  # Kill the operation's handler proc first, in order to not have any operations active while we cleanup.
            self.proc.kill()        # Also proc.kill() will switch to another green thread, which is another reason to do it first so that
            self.proc = None        # we do not switch to another green thread in the middle of the cleanup with a partially deleted handler
        if self.ready_event.is_set():
            # Do not explicitly detach the janus plugin handles before destroying the janus session. Janus runs each request in a different
            # thread, so making detach and destroy request without waiting for the detach to finish can result in errors from race conditions.
            # Because we do not want to wait for them, we will rely instead on the fact that janus automatically detaches the plugin handles
            # when it destroys a session, so we only remove our event handlers and issue a destroy request for the session.
            for account_info in list(self.accounts_map.values()):
                account_info.cancel_register_retry()
                account_info.cancel_token_renew()
                if account_info.sip_backend is not None:
                    account_info.sip_backend.connection_lost()

                notification_center = NotificationCenter()
                notification_center.remove_observer(self, sender=account_info.id)
            for session in self.sip_sessions:
                self._cdr_ended(session, 'client disconnected')
                if session.backend is not None:
                    session.backend.connection_lost()
            for backend in self.sip_backends.values():
                backend.connection_lost()
            for session in self.videoroom_sessions:
                if session.cdr is not None:
                    CallRecords().ended(session.cdr, 'client disconnected')
                if session.janus_handle is not None:
                    self.janus.set_event_handler(session.janus_handle.id, None)
                if session.chat_handler is not None:
                    notification_center = NotificationCenter()
                    notification_center.remove_observer(self, sender=session.chat_handler)
                    session.chat_handler.end()
                    session.chat_handler = None
                if session in session.room:
                    # We need to check if the room can be destroyed, else this will never happen
                    reactor.callLater(2, call_in_green_thread, self._maybe_destroy_videoroom_after_disconnect, session.room)
                session.room.discard(session)
                session.feeds.clear()
            self.janus_session.destroy()  # this automatically detaches all plugin handles associated with it, no need to manually do it
        # cleanup
        self.ready_event.clear()
        self.accounts_map.clear()
        self.devices_map.clear()
        self.connections_map.clear()
        self.sip_backends.clear()
        self.sip_sessions.clear()
        self.videoroom_sessions.clear()
        self.janus_session = None
        self.protocol = None
        self.state = 'stopped'

    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def handle_message(self, message):
        if self.videoroom_relay.handle(message):
            return  # a room on another node: answered from there
        try:
            request = sylkrtc.SylkRTCRequest.from_message(message)
        except sylkrtc.ProtocolError as e:
            self.log.error(str(e))
        except Exception as e:
            self.log.error('{request_type}: {exception!s}'.format(request_type=message['sylkrtc'], exception=e))
            if 'transaction' in message:
                self.send(sylkrtc.ErrorResponse(transaction=message['transaction'], error=str(e)))
        else:
            operation = Operation(type='request', name=request.sylkrtc, data=request)
            self.operations_queue.send(operation)

    def send(self, message):
        if self.protocol is not None:
            self.protocol.sendMessage(json.dumps(message.__data__))

    # internal methods (not overriding / implementing the protocol API)

    def _cleanup_session(self, session):
        # should only be called from a green thread.

        if self.janus_session is None:  # The connection was closed, there is noting to do
            return

        if session in self.sip_sessions:
            self._cdr_ended(session, 'ended')   # when it ended without a termination (no-op after one)
            self.sip_sessions.remove(session)
            session.backend.cleanup()

    def _cleanup_videoroom_session(self, session):
        # should only be called from a green thread.

        if self.janus_session is None:  # The connection was closed, there is noting to do
            return

        if session in self.videoroom_sessions:
            self.videoroom_sessions.remove(session)
            if session.type == 'publisher':
                # its extra videos go with it
                for child in [other for other in self.videoroom_sessions if other.parent_feed is session]:
                    try:
                        child.janus_handle.leave()
                    except Exception:
                        pass
                    self.send(sylkrtc.VideoroomSessionTerminatedEvent(session=child.id, reason='its participant left'))
                    self._cleanup_videoroom_session(child)
                if session.parent_feed is None:
                    notification_center = NotificationCenter()
                    notification_center.remove_observer(self, sender=session.chat_handler)
                if session.cdr is not None:
                    CallRecords().ended(session.cdr, 'left')    # no-op when it already ended otherwise
                session.room.discard(session)
                session.feeds.clear()
                session.janus_handle.detach()
                session.chat_handler.end()
                self._maybe_destroy_videoroom(session.room)
            else:
                session.parent_session.feeds.discard(session.publisher_id)
                session.janus_handle.detach()

    def _kick_all_sip_participants_fire_and_forget(self, session):
        """
        Walk the room's SIP roster and spawn REFER ;method=BYE for each
        entry except the gateway's own chat-session URI. Does NOT wait
        on completion — REFER greenlets run independently of the
        caller's teardown path. Used on videoroom destroy where we
        don't want to hold the destroy behind a stuck focus's REFER
        response. No-op if the chat session never reached a SIP focus.
        """
        spawned = self._spawn_kick_refers(session)
        if spawned:
            room = session.room
            room.log.info('auto-kick: spawned {} REFER ;method=BYE (fire-and-forget)'.format(spawned))

    def _kick_all_sip_participants_blocking(self, session):
        """
        Walk the room's SIP roster and send REFER ;method=BYE for each
        entry except the gateway's own chat-session URI. Blocks until
        every REFER completes (per-handler timeout) so the caller can
        rely on the auto-kick being done before tearing the chat
        session down. No-op if the chat session never reached a SIP
        focus.
        """
        handlers = self._spawn_kick_refers(session, return_handlers=True)
        if not handlers:
            return
        room = session.room
        room.log.info('auto-kick: waiting for {} REFER(s) to complete'.format(len(handlers)))
        # Bound each wait so a stuck focus can't hold the chat session
        # open indefinitely. 15 s is generous — a healthy REFER usually
        # completes in well under a second.
        for handler in handlers:
            try:
                handler.wait(timeout=15)
            except Exception as e:
                room.log.warning('auto-kick: wait raised for {}: {}'.format(handler.participant_uri, e))
        room.log.info('auto-kick: all REFERs done; closing chat session')

    def _spawn_kick_refers(self, session, return_handlers=False):
        """Spawn REFER ;method=BYE for every SIP-side roster entry except
        the gateway's own chat-session URI. Returns the number of handlers
        spawned (or the list when ``return_handlers`` is True, used by
        the blocking variant which waits on each). Pure greenlet
        spawn — does not block.
        """
        room = session.room
        chat_handler = session.chat_handler
        if chat_handler is None or chat_handler.sip_session is None:
            room.log.info('auto-kick: skipped (chat_handler={} sip_session={})'.format(
                chat_handler is not None,
                chat_handler is not None and chat_handler.sip_session is not None,
            ))
            return [] if return_handlers else 0
        if not chat_handler.sip_session.remote_focus:
            room.log.info('auto-kick: skipped (remote_focus=False on chat session — focus didn\'t advertise isfocus parameter)')
            return [] if return_handlers else 0
        try:
            focus_uri = SIPURI.new(chat_handler.sip_session.remote_identity.uri)
        except SIPCoreError as e:
            room.log.warning('auto-kick: focus URI unresolved: {}'.format(e))
            return [] if return_handlers else 0

        # Exclude the gateway's own SIP chat session URI — that leg is
        # about to be BYE'd by chat_handler.end() in the caller. Compare
        # by AoR (sip:user@host with params stripped) since the entity
        # URI in the roster may carry differing display name / params
        # from the local_identity.uri.
        def _aor(u):
            s = str(u)
            if s.startswith('sip:'):
                s = s[4:]
            elif s.startswith('sips:'):
                s = s[5:]
            return s.split(';', 1)[0].lower()
        self_aor = _aor(chat_handler.sip_session.local_identity.uri)

        handlers = []
        roster = list(room._sip_roster)
        room.log.info('auto-kick: walking roster of {} entries (self_aor={})'.format(
            len(roster), self_aor))
        for participant_uri in roster:
            if _aor(participant_uri) == self_aor:
                room.log.info('auto-kick: skipping {} (self)'.format(participant_uri))
                continue
            # The audio-bridge participant terminates itself when the
            # videoroom on the gateway side empties out (it watches the
            # publisher count via the bridge's own conference-info
            # subscription). REFER ;method=BYE'ing it would race with
            # the bridge's own shutdown and is not needed.
            if 'app=sylk-janus-audio-bridge' in participant_uri.lower():
                room.log.info('auto-kick: skipping {} (audio-bridge — self-terminates)'.format(participant_uri))
                continue
            try:
                participant_sip_uri = SIPURI.parse(participant_uri)
            except SIPCoreError:
                room.log.warning('auto-kick: skipping {} (invalid URI)'.format(participant_uri))
                continue
            room.log.info('auto-kick: REFER ;method=BYE for {}'.format(participant_uri))
            handler = SipFocusReferralHandler(
                focus_uri, participant_sip_uri, session.account, room.log, method='BYE')
            handler.start()
            handlers.append(handler)
        if not handlers:
            room.log.info('auto-kick: no eligible participants to kick after walking roster')
        return handlers if return_handlers else len(handlers)

    def _maybe_destroy_videoroom(self, videoroom):
        # should only be called from a green thread.

        if self.protocol is None or self.janus_session is None:  # The connection was closed, there is nothing to do
            return

        if videoroom in self.protocol.factory.videorooms and not videoroom:
            # Drop the audio-level UDP subscription for this room first.
            # Otherwise the focus keeps streaming levels at us for the
            # full TTL after the last publisher leaves, and the periodic
            # log printer prints "?" entries for participant_ids the
            # gateway can no longer resolve (the Videoroom is gone, so
            # the participant_labels map is unreachable). Unsubscribing
            # also lets the focus drop its end of the registration
            # immediately instead of waiting for the TTL to expire.
            try:
                from sylk.applications.webrtcgateway.audio_level_udp import AudioLevelUDPClient
                udp_endpoint = getattr(videoroom, 'audio_levels_udp_endpoint', None)
                if udp_endpoint:
                    conf_uri = videoroom.uri.replace('videoconference', 'conference', 1)
                    AudioLevelUDPClient().drop_subscription(udp_endpoint, conf_uri)
                # Drop any stale accumulator entries keyed by this room
                # so the next 5 s log tick doesn't print "?" lines for
                # already-orphaned datagrams in flight.
                try:
                    AudioLevelUDPClient()._log_accumulator.pop(
                        videoroom.uri.replace('videoconference', 'conference', 1).lower(), None)
                except Exception:
                    pass
            except Exception as e:
                videoroom.log.debug('audio-level UDP cleanup on destroy failed: {}'.format(e))

            self.protocol.factory.videorooms.remove(videoroom)
            videoroom.cleanup()

            with VideoroomPluginHandle(self.janus_session, event_handler=self._handle_janus_videoroom_event) as videoroom_handle:
                videoroom_handle.destroy(room=videoroom.id)

            videoroom.log.info('destroyed')

    def _maybe_destroy_videoroom_after_disconnect(self, videoroom):
        # should only be called from a green thread.

        if self.protocol is None and not videoroom:
            videoroom.cleanup()

            videoroom.log.info('destroyed')

    def _lookup_sip_proxy(self, uri, sender=None):
        # The proxy dance: Sofia-SIP seems to do a DNS lookup per SIP message when a domain is passed
        # as the proxy, so do the resolution ourselves and give it pre-resolver proxy URL. Since we use
        # caching to avoid long delays, we randomize the results matching the highest priority route's
        # transport.

        if ThorNodeConfig.outbound_proxy_enabled:
            # route through the Thor node responsible for the sender (caller/registering account)
            key = sender or uri
            thor_proxy = self._thor_lookup_sip_proxy(key)
            if thor_proxy is not None:
                return thor_proxy
            self.log.warning('SIP Thor lookup for {} yielded no node, falling back to DNS'.format(key))

        proxy = GeneralConfig.outbound_sip_proxy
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

        self.log.debug('DNS lookup for SIP proxy for {} yielded {}'.format(uri, route))

        # Build a proxy URI Sofia-SIP likes
        return 'sips:{route.address}:{route.port}'.format(route=route) if route.transport == 'tls' else str(route.uri)

    def _thor_lookup_sip_proxy(self, uri):
        # Find the sip_proxy node responsible for the SIP address using the
        # SIP Thor consistent hash network instead of DNS. The lookup key is
        # the address of record (user@domain), same as thor-lookup uses.
        node = self._thor_lookup_sip_proxy_node(uri)
        if node is None:
            return None
        port = ThorNodeConfig.outbound_proxy_port
        transport = str(ThorNodeConfig.outbound_proxy_transport)
        return 'sip:{}:{};transport={}'.format(node, port, transport)

    def _thor_lookup_sip_proxy_node(self, uri):
        # Return the IP of the sip_proxy Thor node responsible for uri, or None
        if not ThorNodeConfig.enabled:
            self.log.warning('[ThorNetwork] outbound_proxy_enabled is set, but the Thor network is not enabled')
            return None
        from sylk.interfaces.sipthor import ConferenceNode
        sip_uri = SIPURI.parse('sip:%s' % uri)
        key = '{}@{}'.format(sip_uri.user.decode('utf-8'), sip_uri.host.decode('utf-8'))
        node = ConferenceNode().lookup_sip_proxy(key)
        if node is not None:
            self.log.debug('SIP Thor lookup for {} yielded {}'.format(key, node))
        return node

    def _callid_to_uuid(self, callid):
        hexa = hashlib.md5(callid.encode()).hexdigest()
        uuidv4 = '%s-%s-%s-%s-%s' % (hexa[:8], hexa[8:12], hexa[12:16], hexa[16:20], hexa[20:])
        return uuidv4

    def _lookup_sip_target_route(self, uri, sender=None, local=True):
        # local=False ignores local_sip_messages (for requests that must reach the SIP proxy, e.g. REGISTER)
        if local and GeneralConfig.local_sip_messages:
            return Route(address=SIPConfig.local_ip, port=SIPConfig.local_tcp_port, transport='tcp')
        if ThorNodeConfig.outbound_proxy_enabled:
            # route outgoing messages through the Thor node responsible for the sender
            key = sender or uri
            node = self._thor_lookup_sip_proxy_node(key)
            if node is not None:
                return Route(address=node, port=ThorNodeConfig.outbound_proxy_port, transport=str(ThorNodeConfig.outbound_proxy_transport))
            self.log.warning('SIP Thor lookup for {} yielded no node, falling back to DNS'.format(key))

        proxy = GeneralConfig.outbound_sip_proxy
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
        self.log.messaging.debug('DNS lookup for SIP message proxy for {} yielded {}'.format(uri, route))
        return route

    def _send_sip_message(self, account, uri, message_id, content, content_type='text/plain', timestamp=None, add_disposition=True, skip_journal=False, metadata=None, replicate=False):
        route = self._lookup_sip_target_route(uri, sender=account.id)
        sip_uri = SIPURI.parse('sip:%s' % uri)
        if route:
            identity = str(account.uri)
            if account.display_name:
                identity = '"%s" <%s>' % (account.display_name, identity)
            self.log.messaging.debug("sending %s message %s from %s to %s via %s" % (content_type, message_id, log_uri(identity), log_uri(uri), log_uri(route)))

            from_uri = SIPURI.parse(account.uri)
            content = content if isinstance(content, bytes) else content.encode()
            ns = CPIMNamespace('urn:ietf:params:imdn', 'imdn')
            additional_headers = [CPIMHeader('Message-ID', ns, message_id)]
            additional_sip_headers = []
            if add_disposition:
                additional_headers.append(CPIMHeader('Disposition-Notification', ns, 'positive-delivery, display'))
            # Relay the application metadata end-to-end inside the CPIM
            # envelope so the receiving SylkServer can journal it and hand it
            # to the recipient's clients. Oversized/unusable values are dropped
            # by metadata_cpim_header -- the message itself still goes out.
            metadata_header = metadata_cpim_header(metadata)
            if metadata_header is not None:
                additional_headers.append(metadata_header)
            elif metadata:
                self.log.messaging.warning('dropping unusable metadata on message {message_id} to {uri}'.format(message_id=message_id, uri=uri))
            if GeneralConfig.local_sip_messages:
                additional_sip_headers.append(Header('X-Sylk-App', 'webrtcgateway'))
            if skip_journal:
                additional_sip_headers.append(Header('X-Sylk-Skip-Journal', 'yes'))
            # The SIP User-Agent of what we send is ours; say which client of the
            # account sent it (and its receipts), for the other side to show.
            user_agent = ' '.join(str(getattr(account, 'user_agent', None) or '').split())[:200]
            if user_agent:
                additional_sip_headers.append(Header('X-Sylk-User-Agent', user_agent))
            payload = CPIMPayload(content,
                                  content_type,
                                  charset='utf-8',
                                  sender=ChatIdentity(from_uri, account.display_name),
                                  recipients=[ChatIdentity(sip_uri, None)],
                                  timestamp=timestamp if timestamp is not None else str(ISOTimestamp.now()),
                                  additional_headers=additional_headers)
            payload, content_type = payload.encode()

            credentials = Credentials(username=from_uri.user, password=account.password.encode('utf-8'), digest=True)
            message_request = Message(FromHeader(from_uri, account.display_name),
                                      ToHeader(sip_uri),
                                      RouteHeader(route.uri),
                                      content_type,
                                      payload,
                                      credentials=credentials,
                                      extra_headers=additional_sip_headers)
            notification_center = NotificationCenter()
            notification_center.add_observer(self, sender=message_request)
            #self._message_queue.append((message_id, content, content_type))
            message_request.send()
            if replicate:
                # the same CPIM to the account's own contacts, through the proxy: its
                # devices on other nodes (and its SIP devices) see what it sent
                MessageHandler().outgoing_replicated_message(str(sip_uri), payload, content_type=content_type, identity=str(from_uri))

    def _send_simple_sip_message(self, account, uri, content, content_type='text/plain', message_id=None):
        route = self._lookup_sip_target_route(uri, sender=str(account))
        sip_uri = SIPURI.parse('sip:%s' % uri)
        if route:
            identity = str(account)
            from_uri = SIPURI.parse(f'sip:{identity}')
            content = content if isinstance(content, bytes) else content.encode()
            if content_type not in ('application/sylk-conversation-read'):
                self.log.messaging.debug("sending %s%s message from %s to %s via %s" % (content_type, f' for message {message_id}' if message_id else '',
                                                                            log_uri(identity), log_uri(uri), log_uri(route)))

            message_request = Message(FromHeader(from_uri),
                                      ToHeader(sip_uri),
                                      RouteHeader(route.uri),
                                      content_type,
                                      content,
                                      extra_headers=[Header('X-Sylk-To-Sip', 'yes')])

            message_request.send()

    def _fork_event_to_online_accounts(self, account_info, event):
        for protocol in self.protocol.factory.connections.difference([self.protocol]):
            connection_handler = protocol.connection_handler
            try:
                connection_handler.accounts_map[account_info.id]
            except KeyError:
                pass
            else:
                if getattr(event, 'type', None) == 'message' and getattr(event, 'action', None) == 'add':
                    connection_handler._outgoing_sent.append(event.content.message_id)
                elif getattr(event, 'state', None) == 'failed' and getattr(event, 'event', None) == 'disposition-notification':
                    connection_handler._incoming_sent.append(('imdn', event.message_id, event.state))     # see _send_failed_receipt
                connection_handler.send(event)

    def _send_in_dialog_sip_message(self, session, message_id, content, content_type='text/plain', timestamp=None, add_disposition=True, metadata=None):
        identity = str(session.account.uri)
        if session.account.display_name:
            identity = '"%s" <%s>' % (session.account.display_name, identity)
        self.log.messaging.info("sending in dialog message (%s) to %s" % (content_type, log_uri(session.remote_identity.uri)))

        from_uri = SIPURI.parse(session.account.uri)
        sip_uri = SIPURI.parse('sip:%s' % session.remote_identity.uri)
        content = content if isinstance(content, bytes) else content.encode()
        # NOTE: additional_headers used to be bound only inside the
        # add_disposition branch, so a message sent with add_disposition=False
        # raised UnboundLocalError. Always start from an empty list.
        additional_headers = []
        if add_disposition:
            ns = CPIMNamespace('urn:ietf:params:imdn', 'imdn')
            additional_headers.append(CPIMHeader('Message-ID', ns, message_id))
        metadata_header = metadata_cpim_header(metadata)
        if metadata_header is not None:
            additional_headers.append(metadata_header)
        payload = CPIMPayload(content,
                              content_type,
                              charset='utf-8',
                              sender=ChatIdentity(from_uri, session.account.display_name),
                              recipients=[ChatIdentity(sip_uri, None)],
                              timestamp=timestamp if timestamp is not None else str(ISOTimestamp.now()),
                              additional_headers=additional_headers)
        payload, content_type = payload.encode()

        session.backend.send_message(content_type=content_type, content=payload)
        session._message_queue.append((message_id, payload, content_type))

    def _get_sip_backend(self, name):
        try:
            return self.sip_backends[name]
        except KeyError:
            backend = self.sip_backends[name] = get_backend_class(name)(self)
            return backend

    def post_backend_event(self, function, *args, **kw):
        # SIP backends deliver their events through here, so they get processed
        # in order with the client requests, from the operations queue.
        operation = Operation(type='event', name='sip-backend', data=(function, args, kw))
        self.operations_queue.send(operation)

    def _handle_janus_videoroom_event(self, event):
        operation = Operation(type='event', name='janus-videoroom', data=event)
        self.operations_queue.send(operation)

    def _operations_handler(self):
        self.ready_event.wait()
        while True:
            operation = self.operations_queue.wait()
            handler = getattr(self, '_OH_' + operation.type)
            handler(operation)
            del operation, handler

    def _OH_request(self, operation):
        handler = getattr(self, '_RH_' + operation.name.normalized)
        request = operation.data
        try:
            handler(request)
        except (APIError, DNSLookupError, JanusError, SIPBackendError, StorageError) as e:
            self.log.error('{operation.name}: {exception!s}'.format(operation=operation, exception=e))
            self.send(sylkrtc.ErrorResponse(transaction=request.transaction, error=str(e)))
        except Exception as e:
            self.log.exception('{operation.type} {operation.name}: {exception!s}'.format(operation=operation, exception=e))
            self.send(sylkrtc.ErrorResponse(transaction=request.transaction, error='Internal error'))
        else:
            self.send(sylkrtc.AckResponse(transaction=request.transaction))

    def _OH_event(self, operation):
        handler = getattr(self, '_EH_' + operation.name.normalized)
        try:
            handler(operation.data)
        except Exception as e:
            self.log.exception('{operation.type} {operation.name}: {exception!s}'.format(operation=operation, exception=e))

    # Request handlers

    def _RH_ping(self, request):
        pass

    def _RH_lookup_public_key(self, request):
        storage = MessageStorage()
        public_key = storage.get_public_key(account=request.uri)
        if isinstance(public_key, defer.Deferred):
            public_key.addCallback(lambda result: self.send(sylkrtc.LookupPublicKeyEvent(uri=request.uri, public_key=result)))
            # no event on a failed query: an event without a key means "none kept"
            public_key.addErrback(lambda failure: self.log.messaging.warning(f'Public key lookup for {request.uri} failed: {failure.getErrorMessage()}'))
        else:
            self.send(sylkrtc.LookupPublicKeyEvent(uri=request.uri, public_key=public_key))

    def _RH_account_add(self, request):
        if request.account in self.accounts_map:
            raise APIError('Account {request.account} already added'.format(request=request))

        # check if domain is acceptable
        domain = request.account.partition('@')[2]
        if not {'*', domain}.intersection(GeneralConfig.sip_domains):
            raise APIError('SIP domain not allowed: %s' % domain)

        # Create and store our mapping
        account_info = AccountInfo(request.account, request.password, request.display_name, request.user_agent, request.incoming_header_prefixes)
        account_info.device_id = request.deviceId
        account_info.device_name = request.deviceName
        # get the auth config for domain
        account_info.auth_handle = AuthHandler(account_info, self)
        backend_name, backend_source = self._select_sip_backend(request)
        account_info.sip_backend = self._get_sip_backend(backend_name).create_account(account_info)
        self.accounts_map[account_info.id] = account_info
        self.devices_map[self.device_id] = account_info.id
        self.connections_map[self.protocol.peer] = account_info.id
        notification_center = NotificationCenter()
        notification_center.add_observer(self, sender=account_info.id)
        self.log.debug(f'Incoming header prefixes: {request.incoming_header_prefixes}')
        backend_note = ' (SIP backend {}, {})'.format(backend_name, backend_source) if backend_name != GeneralConfig.sip_backend else ''
        self.log.connections.info('added using {request.user_agent}{backend_note}'.format(request=request, backend_note=backend_note))

    @staticmethod
    def _sip_backend_note(account_info):
        # only name the SIP backend in the logs when it is not the default one
        name = account_info.sip_backend.backend.name
        return ' using SIP backend {}'.format(name) if name != GeneralConfig.sip_backend else ''

    def _select_sip_backend(self, request):
        # Returns (backend name, why it was chosen). Precedence: the client
        # request (only with sip_backend_override), the sip_backend_accounts
        # entry for the account or its domain, the sip_backend default.
        configured = GeneralConfig.sip_backend_accounts.lookup(request.account)
        if configured is not None:
            backend_name, source = configured, 'from sip_backend_accounts'
        else:
            backend_name, source = GeneralConfig.sip_backend, 'default'
        if request.sip_backend is not None and request.sip_backend != backend_name:
            if GeneralConfig.sip_backend_override:
                backend_name, source = request.sip_backend, 'requested by the client'
            else:
                self.log.connections.warning('ignoring SIP backend {request.sip_backend} requested for {request.account}, sip_backend_override is disabled'.format(request=request))
        return backend_name, source

    def _RH_account_remove(self, request):
        try:
            account_info = self.accounts_map.pop(request.account)
        except KeyError:
            raise APIError('Unknown account specified for remove: {request.account}'.format(request=request))

        account_info.cancel_register_retry()
        account_info.cancel_token_renew()

        # cleanup in case the client didn't unregister before removing the account
        account_info.sip_backend.release()
        notification_center = NotificationCenter()
        notification_center.discard_observer(self, sender=account_info.id)
        self.log.connections.info('removed')

        try:
            del(self.devices_map[request.account])
        except KeyError:
            pass

        try:
            del(self.connections_map[request.account])
        except KeyError:
            pass

    def _RH_account_register(self, request):
        try:
            account_info = self.accounts_map[request.account]
        except KeyError:
            raise APIError('Unknown account specified for register: {request.account}'.format(request=request))

        self._schedule_account_register(account_info)

    def _registration_retry_delay(self, account_info):
        # Minimum interval before the next REGISTER attempt for this account,
        # derived from the number of consecutive registration failures. The
        # last entry is the ceiling. +/-25% of jitter is applied so a fleet of
        # clients that all lost their registration at the same instant (a SIP
        # proxy restart) does not come back in lockstep and re-create the
        # very stampede the proxy just recovered from.
        intervals = self.registration_backoff_intervals
        interval = intervals[min(account_info.registration_failure_count, len(intervals) - 1)]
        if interval == 0:
            return 0
        return interval * random.uniform(0.75, 1.25)

    def _schedule_account_register(self, account_info):
        # Enforce the backoff window before touching janus or the SIP proxy.
        # Clients are expected to back off themselves, but the gateway cannot
        # rely on that: older builds re-send 'account-register' the moment
        # they see a AccountRegistrationFailedEvent, which during a proxy
        # outage becomes a hot loop at network RTT, each iteration costing a
        # Janus plugin handle detach+attach and a Thor/DNS lookup. Requests
        # arriving inside the window are coalesced into the single pending
        # attempt rather than executed or queued individually.
        if account_info.register_retry_timer is not None and account_info.register_retry_timer.active():
            self.log.debug('register request coalesced, an attempt is already scheduled in {delay:.1f}s'.format(
                delay=account_info.register_retry_timer.getTime() - reactor.seconds()))
            return

        account_info.cancel_register_retry()

        remaining = self._registration_retry_delay(account_info) - (time.monotonic() - account_info.last_register_time)
        if remaining <= 0:
            self._register_account(account_info)
            return

        self.log.connections.info('registration retry throttled after {count} failures, next attempt in {delay:.1f}s'.format(
            count=account_info.registration_failure_count, delay=remaining))
        account_info.register_retry_timer = reactor.callLater(remaining, call_in_green_thread,
                                                              self._deferred_account_register, account_info)

    def _deferred_account_register(self, account_info):
        account_info.register_retry_timer = None
        if self.state != 'started':
            return
        if self.accounts_map.get(account_info.id) is not account_info:
            return  # the account was removed (or replaced) while we were waiting
        try:
            self._register_account(account_info)
        except (APIError, DNSLookupError, JanusError, SIPBackendError) as e:
            account_info.registration_failure_count += 1
            self.log.connections.warning('deferred registration attempt failed: {exception!s}'.format(exception=e))
        except Exception as e:
            account_info.registration_failure_count += 1
            self.log.exception('deferred registration attempt failed: {exception!s}'.format(exception=e))

    def _register_account(self, account_info):
        # should only be called from a green thread (the proxy lookup blocks)
        proxy = account_info.sip_backend.lookup_proxy()
        account_info.sip_backend.proxy = proxy

        account_info.last_register_time = time.monotonic()

        account_info.sip_backend.reset()

        if ExternalAuthConfig.enable:
            account_info.auth_handle.authenticate(proxy)
        else:
            account_info.sip_backend.register(proxy)
            proxy_type = 'SIP Thor node' if ThorNodeConfig.outbound_proxy_enabled else 'SIP Proxy'
            self.log.connections.debug('registering to {proxy_type} {proxy}{backend_note}...'.format(proxy_type=proxy_type, proxy=proxy, backend_note=self._sip_backend_note(account_info)))

    def _RH_account_unregister(self, request):
        try:
            account_info = self.accounts_map[request.account]
        except KeyError:
            raise APIError('Unknown account specified for unregister: {request.account}'.format(request=request))

        # An explicit unregister ends any pending retry and clears the backoff
        # history, so a subsequent user-driven register is attempted at once.
        account_info.cancel_register_retry()
        account_info.cancel_token_renew()
        account_info.registration_failure_count = 0
        account_info.last_register_time = 0

        account_info.sip_backend.release()

        if 'pn_app' in account_info.contact_params:
            storage = TokenStorage()
            storage.remove(request.account, account_info.contact_params['pn_app'], account_info.contact_params['pn_device'])

        self.log.connections.info('unregistered')

    def _RH_account_devicetoken(self, request):
        if request.account not in self.accounts_map:
            raise APIError('Unknown account specified for token: {request.account}'.format(request=request))

        if request.token is not None:
            account_info = self.accounts_map[request.account]
            account_info.contact_params = {
                'pn_app': request.app,
                'pn_tok': request.token,
                'pn_type': request.platform,
                'pn_device': request.device,
                'pn_silent': str(int(request.silent is True))  # janus expects a string
            }
            if account_info.auth_state:
                storage = TokenStorage()
                storage.add(request.account, account_info.contact_params, account_info.user_agent)

            self.log.connections.info('added token on {request.platform} device {request.device})'.format(request=request))

    def _RH_account_message(self, request):
        try:
            account_info = self.accounts_map[request.account]
        except KeyError:
            raise APIError('Unknown account specified: {request.account}'.format(request=request))

        if not account_info.auth_state:
            raise APIError("Account not authenticated")

        uri = request.uri
        content_type = request.content_type

        if content_type in MessageHandler.OWN_DEVICE_REQUESTS:
            # a bulk delete or a files purge: from the account to itself, relayed to all its devices
            label = MessageHandler.OWN_DEVICE_REQUESTS[content_type][0]
            if uri != account_info.id:
                raise APIError(f'A {label.lower()} is sent by an account to itself')
            try:
                payload = json.loads(request.content)
            except (TypeError, ValueError):
                raise APIError(f'Invalid {label.lower()}')
            MessageHandler().relay_own_device_request(account_info.id, content_type, payload)
            return

        content = request.content if content_type.startswith('text') else request.content.encode('latin1')
        message_id = request.message_id
        timestamp = request.timestamp

        skip_journal = bool(getattr(request, 'skipJournal', None))
        skip_disposition = bool(getattr(request, 'skipDisposition', None))
        # Opaque application metadata. Journaled with the message and relayed
        # to the peer inside the CPIM envelope; never interpreted here.
        metadata = sanitize_metadata(getattr(request, 'metadata', None))

        storage = MessageStorage()
        if skip_journal:
            self.log.messaging.info('skipping journal for message {message_id} to {uri} (skipJournal set)'.format(message_id=message_id, uri=uri))
        else:
            storage.add(account=account_info.id,
                        contact=uri,
                        direction="outgoing",
                        content=content if isinstance(content, str) else content.decode('latin1'),
                        content_type=content_type,
                        timestamp=timestamp,
                        disposition_notification=[] if skip_disposition else ['positive-delivery', 'display'],
                        message_id=message_id,
                        state='pending',
                        metadata=metadata)

        self.log.messaging.info('sending {content_type} message {message_id} to {uri}'.format(message_id=message_id, content_type=content_type, uri=uri))
        self._outgoing_sent.append(message_id)     # its replicated copy comes back to this connection's contact too
        replicate = not skip_journal and content_type in REPLICATED_CONTENT_TYPES
        if replicate:
            self._replicated_sent.append(message_id)
        self._send_sip_message(account_info, uri, message_id, content, content_type, timestamp=timestamp, skip_journal=skip_journal, add_disposition=not skip_disposition, metadata=metadata, replicate=replicate)

        event = sylkrtc.AccountSyncEvent(account=account_info.id, type='message', action='add', content=request)
        self._fork_event_to_online_accounts(account_info, event)

    def _RH_account_disposition_notification(self, request):
        try:
            account_info = self.accounts_map[request.account]
        except KeyError:
            raise APIError('Unknown account specified: {request.account}'.format(request=request))

        if not account_info.auth_state:
            raise APIError("Account not authenticated")

        uri = request.uri
        message_id = request.message_id
        state = request.state
        if state == 'delivered':
            notification = DeliveryNotification(state)
        elif state == 'displayed':
            notification = DisplayNotification(state)
        elif state == 'error':
            notification = DisplayNotification(state)

        content = IMDNDocument.create(message_id=message_id, datetime=request.timestamp, recipient_uri=uri, notification=notification)
        storage = MessageStorage()
        storage.update(account=account_info.id,
                       state=state,
                       message_id=message_id)
        self.log.messaging.debug('sending IMDN {status} message {message_id} to {uri}'.format(status=state, message_id=message_id, uri=uri))
        self._send_sip_message(account_info, uri, str(uuid.uuid4()), content, IMDNDocument.content_type, add_disposition=False)

    def _RH_account_sync_conversations(self, request):
        try:
            account_info = self.accounts_map[request.account]
        except KeyError:
            raise APIError('Unknown account specified: {request.account}'.format(request=request))

        if not account_info.auth_state:
            raise APIError("Account not authenticated")

        storage = MessageStorage()
        try:
            since = request.since
        except AttributeError:
            since = None
        if request.message_id:
            start = 'after message {}'.format(request.message_id) + (' (else since {})'.format(since) if since else '')
        elif since:
            start = 'from the start (no cursor, since {})'.format(since)
        else:
            # what the storage returns without either, see MessageStorage.__getitem__
            start = 'from the start (no cursor, no since: {})'.format('last 3 days' if isinstance(storage, CassandraMessageStorage) else 'whole journal')
        self.log.messaging.info('syncConversations for {account} {start} using {device!r}'.format(
                          account=account_info.id,
                          start=start,
                          device=account_info.user_agent))
        messages = storage[[account_info.id, request.message_id, since]]

        if isinstance(messages, defer.Deferred):
            # wait for it, so a failed storage is answered with an error response instead of the ack
            messages = block_on(messages)
            self.send(sylkrtc.AccountSyncConversationsEvent(account=account_info.id, messages=messages[:request.limit]))

    def _RH_account_mark_conversation_read(self, request):
        try:
            account_info = self.accounts_map[request.account]
        except KeyError:
            raise APIError('Unknown account specified: {request.account}'.format(request=request))

        if not account_info.auth_state:
            raise APIError("Account not authenticated")

        contact = request.contact
        content = sylkrtc.AccountMarkConversationReadEventData(contact=request.contact)

        storage = MessageStorage()
        storage.mark_conversation_read(account_info.id, contact)
        storage.add(account=account_info.id,
                    contact=request.contact,
                    direction='',
                    content=request.contact,
                    content_type='application/sylk-conversation-read',
                    timestamp=str(ISOTimestamp.now()),
                    disposition_notification='',
                    message_id=str(uuid.uuid4()))

        event = sylkrtc.AccountSyncEvent(account=account_info.id, type='conversation', action='read', content=content)
        self._fork_event_to_online_accounts(account_info, event)

        self._send_simple_sip_message(contact, account_info.id, json.dumps(content.__data__), 'application/sylk-conversation-read')

    def _RH_account_remove_message(self, request):
        try:
            account_info = self.accounts_map[request.account]
        except KeyError:
            raise APIError('Unknown account specified: {request.account}'.format(request=request))

        if not account_info.auth_state:
            raise APIError("Account not authenticated")

        contact = request.contact
        message_id = request.message_id

        storage = MessageStorage()
        removed = defer.maybeDeferred(storage.removeMessage, account=account_info.id, message_id=message_id)
        removed.addErrback(storage_errback(self.log.messaging, f'Message {message_id} not removed from the journal of {account_info.id}'))

        content = sylkrtc.AccountMessageRemoveEventData(contact=contact, message_id=message_id)
        storage.add(account=account_info.id,
                    contact=contact,
                    direction='outgoing',
                    content=json.dumps(content.__data__),
                    content_type='application/sylk-message-remove',
                    timestamp=str(ISOTimestamp.now()),
                    disposition_notification='',
                    message_id=str(uuid.uuid4()))

        event = sylkrtc.AccountSyncEvent(account=account_info.id, type='message', action='remove', content=content)
        self._fork_event_to_online_accounts(account_info, event)

        self._send_simple_sip_message(contact, account_info.id, json.dumps(content.__data__), 'application/sylk-message-remove',
                                      message_id=getattr(content, 'message_id', None))

        # Delete from receiver
        def receiver_remove_message(msg_id, messages):
            for message in reversed(messages):
                is_dict = isinstance(message, dict)

                message_id = message["message_id"] if is_dict else message.message_id
                direction = message["direction"] if is_dict else message.direction
                account = message["account"] if is_dict else message.account
                contact = message["contact"] if is_dict else message.contact
                # only one the recipient got from this account
                if message_id == msg_id and direction == 'incoming' and (contact or '').lower() == account_info.id.lower():
                    storage = MessageStorage()
                    removed = defer.maybeDeferred(storage.removeMessage, account=account, message_id=message_id)
                    removed.addErrback(storage_errback(self.log.messaging, f'Message {message_id} not removed from the journal of {account}'))

                    content = sylkrtc.AccountMessageRemoveEventData(contact=contact, message_id=message_id, direction="incoming")
                    storage.add(account=account,
                                contact=contact,
                                direction='incoming',
                                content=json.dumps(content.__data__),
                                content_type='application/sylk-message-remove',
                                timestamp=str(ISOTimestamp.now()),
                                disposition_notification='',
                                message_id=str(uuid.uuid4()))

                    event = sylkrtc.AccountSyncEvent(account=account, type='message', action='remove', content=content)
                    account_object = type('account_object', (object,), {'id': account})
                    self._fork_event_to_online_accounts(account_object, event)
                    self.log.messaging.debug(f"Removed message {message_id} from the journal of its receiver {account}")
                    break
        messages = storage[[contact, '']]
        if isinstance(messages, defer.Deferred):
            messages.addCallback(lambda result: receiver_remove_message(msg_id=request.message_id, messages=result))
            messages.addErrback(storage_errback(self.log.messaging, f'Message {request.message_id} not removed from the journal of {contact}'))

    def _RH_account_remove_conversation(self, request):
        try:
            account_info = self.accounts_map[request.account]
        except KeyError:
            raise APIError('Unknown account specified: {request.account}'.format(request=request))

        if not account_info.auth_state:
            raise APIError("Account not authenticated")

        contact = request.contact

        # Trace who issued the conversation-remove: which account requested it,
        # over which websocket session (peer), and from which device. self.log
        # already prefixes [account <id>/<device_id>]; we add the session peer
        # and the client user-agent so a stray/looping remove can be traced back
        # to the exact client that sent it.
        self.log.messaging.info('removeConversation: contact={contact} requested by account={account} '
                      'session={session} device={device!r} (device_id={device_id})'.format(
                          contact=contact,
                          account=account_info.id,
                          session=self.protocol.peer,
                          device=account_info.user_agent,
                          device_id=self.device_id))

        storage = MessageStorage()
        storage.removeChat(account=account_info.id, contact=contact)

        # Prefer the action time the client performed the remove at; fall back to
        # now for older clients. This timestamp is recorded and relayed so a
        # replayed or late-delivered remove never deletes data created after it.
        timestamp = getattr(request, 'timestamp', None) or str(ISOTimestamp.now())
        storage.add(account=account_info.id,
                    contact=contact,
                    direction='',
                    content=contact,
                    content_type='application/sylk-conversation-remove',
                    timestamp=timestamp,
                    disposition_notification='',
                    message_id=str(uuid.uuid4()))

        content = sylkrtc.AccountConversationRemoveEventData(contact=contact, timestamp=timestamp)
        event = sylkrtc.AccountSyncEvent(account=account_info.id, type='conversation', action='remove', content=content)
        self._fork_event_to_online_accounts(account_info, event)

        self._send_simple_sip_message(contact, account_info.id, json.dumps(content.__data__), 'application/sylk-conversation-remove')

    def _RH_account_fetch_addressbook(self, request):
        try:
            account_info = self.accounts_map[request.account]
        except KeyError:
            raise APIError('Unknown account specified: {request.account}'.format(request=request))

        if not account_info.auth_state:
            raise APIError("Account not authenticated")

        addressbook = defer.maybeDeferred(get_addressbook, account_info)
        addressbook.addCallback(self._learn_call_policy, account_info)
        if request.avatars is not None:
            # The client told us which pictures it has: from now on its
            # addressbooks carry avatars, with data only where they changed.
            account_info.avatar_etags = {item.id: item.etag for item in request.avatars}
            addressbook.addCallback(lambda result: attach_avatars(account_info, result, account_info.avatar_etags))
        addressbook.addCallback(lambda result: self.send(sylkrtc.AccountAddressBookFetchedEvent(addressbook=result, account=account_info.id)))
        return addressbook

    def _learn_call_policy(self, addressbook, account_info):
        try:
            CallPolicies().learn_from_addressbook(account_info.id, addressbook)
        except Exception as e:
            self.log.warning('cannot learn the call policy: {}'.format(e))
        return addressbook

    def _RH_account_call_links(self, request):
        try:
            account_info = self.accounts_map[request.account]
        except KeyError:
            raise APIError('Unknown account specified: {request.account}'.format(request=request))

        if not account_info.auth_state:
            raise APIError("Account not authenticated")

        account, action = account_info.id, request.action
        links = call_links.CallLinks()
        errors = ((call_links.InvalidRequest, 400), (call_links.NotFound, 404), (call_links.LimitExceeded, 409))

        def work():
            if not CallLinksConfig.enabled:
                raise call_links.NotFound('call links are disabled')
            link = None
            if action == 'create':
                link = links.create(account, request.name, request.expires, request.deviceId, request.deviceName)
            elif action == 'update':
                link = links.update(account, request.id, name=request.name, expires=request.expires)
            elif action == 'remove':
                link = links.delete(account, request.id)
            return link, links.list(account)

        def done(result):
            link, all_links = result
            if link is not None:
                op = {'create': 'created', 'update': 'updated', 'remove': 'removed'}[action]
                self.log.info('call links: {} {} link {} ({}) by {}'.format(account, op, link['id'], link['name'], request.deviceName or account_info.user_agent or 'unknown client'))
            extra = {'link': link} if link is not None else {}
            self.send(sylkrtc.AccountCallLinksEvent(account=account, action=action, code=200, links=all_links, **extra))

        def failed(failure):
            code = next((code for error, code in errors if failure.check(error)), 500)
            if code == 500:
                self.log.error('call links {} failed: {}'.format(action, failure.getErrorMessage()))
            error = str(failure.value) or ('not found' if code == 404 else 'internal error')
            self.send(sylkrtc.AccountCallLinksEvent(account=account, action=action, code=code, error=error))

        if not hasattr(self, '_call_links_lock'):
            self._call_links_lock = defer.DeferredLock()     # answered in the order asked
        deferred = self._call_links_lock.run(threads.deferToThread, work)
        deferred.addCallbacks(done, failed)
        return deferred

    def _RH_account_fetch_private_key(self, request):
        try:
            account_info = self.accounts_map[request.account]
        except KeyError:
            raise APIError('Unknown account specified: {request.account}'.format(request=request))

        if not account_info.auth_state:
            raise APIError("Account not authenticated")

        fetched = fetch_private_key(account_info, request.etag)
        fetched.addCallback(lambda key: self.send(sylkrtc.AccountPrivateKeyEvent(account=account_info.id, action='fetched', privateKey=key)))
        return fetched

    def _RH_account_store_private_key(self, request):
        try:
            account_info = self.accounts_map[request.account]
        except KeyError:
            raise APIError('Unknown account specified: {request.account}'.format(request=request))

        if not account_info.auth_state:
            raise APIError("Account not authenticated")

        # The other devices learn of it from the storage change notification
        stored = store_private_key(account_info, request)
        stored.addCallback(lambda key: self.send(sylkrtc.AccountPrivateKeyEvent(account=account_info.id, action='stored', privateKey=key)))
        return stored

    def _RH_account_update_addressbook(self, request):
        try:
            account_info = self.accounts_map[request.account]
        except KeyError:
            raise APIError('Unknown account specified: {request.account}'.format(request=request))

        if not account_info.auth_state:
            raise APIError("Account not authenticated")

        # A contact update may carry its picture (contact_avatars.py). It is
        # kept out of XCAP and stored after the contact write succeeded.
        avatar = getattr(request.data, 'avatar', None) if request.type == 'contact' else None

        def send_updated(result):
            event = sylkrtc.AccountAddressBookUpdatedEvent(data=result,
                                                           action=request.action,
                                                           type=request.type,
                                                           account=account_info.id)
            self.send(event)
            self._fork_event_to_online_accounts(account_info, event)

        def addressbook_updated(result):
            if request.type == 'contact' and request.action in ('add', 'update'):
                try:
                    CallPolicies().learn_from_contact(account_info.id, request.data)
                except Exception as e:
                    self.log.warning('cannot learn the call policy: {}'.format(e))
            if request.type == 'contact' and request.action == 'delete':
                remove_contact_avatar(account_info, request.data.id)
            elif avatar is not None and (avatar.remove or avatar.data):
                # the file backend returns nothing: echo the request's contact
                contact = result if result is not None else request.data
                stored = apply_contact_avatar(account_info, contact, avatar)

                def attach(value):
                    contact.avatar = value
                    send_updated(contact)
                stored.addCallback(attach)
                return stored
            send_updated(result)

        def addressbook_update_failed(failure):
            # retryable defaults to True for unknown errors (safer to let the
            # client retry than to silently drop a write); permanent 4xx
            # rejections set it False via AddressbookUpdateError.
            retryable = getattr(failure.value, 'retryable', True)
            self.send(sylkrtc.AccountAddressBookUpdateFailedEvent(error=str(failure.value),
                                                                  type=request.type,
                                                                  action=request.action,
                                                                  account=account_info.id,
                                                                  id=request.data.id,
                                                                  retryable=retryable))

        update = defer.maybeDeferred(update_addressbook, account_info, request)
        update.addCallback(addressbook_updated)
        update.addErrback(addressbook_update_failed)

        return update

    def _client_addr(self):
        # (ip, port) of the WebRTC endpoint on the signalling socket.
        # autobahn's protocol.peer is a string like 'tcp4:1.2.3.4:54321'
        # or 'tcp6:2001:db8::1:54321'; strip the transport prefix and the
        # trailing :port (host is everything in between, so IPv6 with
        # embedded colons survives). Returns (peer, None) if the peer
        # string doesn't match the expected format.
        peer = getattr(self.protocol, 'peer', None) or ''
        match = re.match(r'^tcp[46]?:(?P<host>.+):(?P<port>\d+)$', peer)
        if match:
            return match.group('host'), match.group('port')
        return peer, None

    def _client_ip(self):
        return self._client_addr()[0]

    def _send_registered(self, account_info):
        """Tell the client its account registered, with the account's API token (message
        history, account storage): the registration proved the device the account's. One
        token per account, kept as issued (sip_handlers._handle_generate_token); each
        registration refreshes its expiry. Sent without the token if it cannot be had."""
        storage = MessageStorage()
        account = account_info.id

        def send(token):
            if account_info.registration_state != 'registered' or self.accounts_map.get(account) is not account_info:
                return      # unregistered, failed or removed while the token was looked up
            if not token:
                token = secrets.token_urlsafe()
                self.log.messaging.info('generating new API token for {}'.format(account))
            storage.add_account_token(account=account, token=token)
            self.send(sylkrtc.AccountRegisteredEvent(account=account, api_token=token))
            self._schedule_token_renew(account_info, token)

        def failed(failure):
            self.log.messaging.warning('API token of {} not available: {}'.format(account, failure.getErrorMessage()))
            if account_info.registration_state == 'registered' and self.accounts_map.get(account) is account_info:
                self.send(sylkrtc.AccountRegisteredEvent(account=account))

        defer.maybeDeferred(storage.get_account_token, account).addCallbacks(send, failed)

    # The token expiry is renewed when a registration starts (_send_registered),
    # but a SIP re-REGISTER does not get there: a client that stays registered
    # longer than the token lifetime (storage.API_TOKEN_TTL) would be left with
    # an expired token. Renew it once a day for as long as the account stays
    # registered on this connection.
    TOKEN_RENEW_INTERVAL = 24 * 3600

    def _schedule_token_renew(self, account_info, token):
        account_info.cancel_token_renew()
        account_info.token_renew_timer = reactor.callLater(self.TOKEN_RENEW_INTERVAL, self._renew_token, account_info, token)

    def _renew_token(self, account_info, token):
        account_info.token_renew_timer = None
        account = account_info.id

        def current():
            return account_info.registration_state == 'registered' and self.accounts_map.get(account) is account_info

        if not current():
            return
        storage = MessageStorage()

        def renew(stored):
            if not current():
                return
            if stored == token:
                storage.add_account_token(account=account, token=token)
                self._schedule_token_renew(account_info, token)
            else:
                # expired after all, or replaced: give the client the current one
                self.log.messaging.info('API token of {} changed, sending the current one'.format(account))
                self._send_registered(account_info)

        def failed(failure):
            self.log.messaging.warning('API token of {} not renewed: {}'.format(account, failure.getErrorMessage()))
            if current():
                self._schedule_token_renew(account_info, token)

        defer.maybeDeferred(storage.get_account_token, account).addCallbacks(renew, failed)

    def _RH_session_create(self, request):
        if request.session in self.sip_sessions:
            raise APIError('Session ID {request.session} already in use'.format(request=request))

        try:
            account_info = self.accounts_map[request.account]
        except KeyError:
            raise APIError('Unknown account specified: {request.account}'.format(request=request))

        # Inject the client's session id (the value sylkrtc uses as
        # call.id) as a custom SIP header on the outgoing INVITE. It
        # then appears in the server-side SIP trace, so a call can be
        # correlated back to the client even when it's cancelled /
        # unanswered before the proxy surfaces a Call-ID (Janus only
        # gives us the Call-ID at 183 progress / 200, never on
        # calling/ringing/proceeding — see _EH_janus_sip_event_*).
        extra_headers = list(request.headers.__data__) if request.headers is not None else []
        extra_headers.append({'name': 'X-Sylk-Session-Id', 'value': request.session})
        # Source IP and port of the WebRTC endpoint placing the call
        # (its signalling socket), so it surfaces in the server-side
        # SIP trace / CDR.
        client_ip, client_port = self._client_addr()
        extra_headers.append({'name': 'X-Sylk-Client-Ip', 'value': client_ip})
        if client_port is not None:
            extra_headers.append({'name': 'X-Sylk-Client-Port', 'value': client_port})

        session_info = SIPSessionInfo(request.session)
        target = request.uri
        resolved = self._resolve_call_link(request.uri)
        if resolved is not None:
            owner, link = resolved
            target = owner
            caller = account_info.display_name or ''
            session_info.call_link = {'account': owner, 'id': link['id'], 'name': link['name'],
                                      'display_name': f'{caller} (via {link["name"]})' if caller else f'{link["name"]} (call link)'}
            extra_headers.append({'name': call_links.CALL_LINK_HEADER,
                                  'value': '{}; name="{}"'.format(link['id'], urllib.parse.quote(link['name'], safe=" '()"))})
            self.log.info('outgoing session {} to call link {} of {} ({})'.format(request.session, link['id'], owner, link['name']))
            threads.deferToThread(call_links.CallLinks().count_call, owner, link).addErrback(
                lambda failure: self.log.warning('call link {}: cannot count the call: {}'.format(link['id'], failure.getErrorMessage())))
        elif is_anonymous(account_info.id) and block_on(CallPolicies().rejects_anonymous(_aor_text(request.uri))):
            self.log.info('outgoing session {} from {} to {} refused: anonymous calls are not accepted'.format(request.session, account_info.id, _aor_text(request.uri)))
            raise APIError('Anonymous calls are not accepted')
        session_info.local_offer = request.sdp
        session_info.backend = account_info.sip_backend.backend.create_outgoing_session(account_info, session_info, target, request.sdp, extra_headers)
        session_info.init_outgoing(account_info, request.uri)
        session_info.update_media(request.sdp)
        session_info.cdr = self._call_leg(session_info, account_info)
        session_info.cdr.media_owner = session_info
        self._cdr_save(session_info)   # with its Call-ID already when the backend chose it (Janus)
        Metrics().increment('sessions')
        Metrics().increment('sessions_video' if 'video' in session_info.media else 'sessions_audio')
        self.sip_sessions.add(session_info)

        self.log.info('outgoing session {request.session} to {request.uri}'.format(request=request))

    def _resolve_call_link(self, uri):
        """(account, link) when uri is the token of a temporary call link: <token>@anonymous.invalid, alone or with another domain."""
        if not CallLinksConfig.enabled:
            return None
        user, sep, domain = _aor_text(uri).partition('@')
        token = user.lower()
        if not call_links.is_token(token):
            return None
        resolved = block_on(threads.deferToThread(call_links.CallLinks().resolve, token))
        if resolved is None and (not sep or domain.lower() == call_links.LINK_DOMAIN):
            raise APIError('Unknown or expired call link')
        return resolved

    def _RH_session_answer(self, request):
        try:
            session_info = self.sip_sessions[request.session]
        except KeyError:
            raise APIError('Unknown session {request.session}'.format(request=request))

        if session_info.direction != 'incoming':
            raise APIError('Cannot answer outgoing session {request.session}'.format(request=request))
        if session_info.state != 'connecting':
            raise APIError('Invalid state for answering session {session.id}: {session.state}'.format(session=session_info))

        # Add extra headers to the 200 OK answering the incoming call,
        # mirroring the outgoing INVITE: the WebRTC endpoint IP and port
        # (here, the answering party) surface in the server-side SIP trace.
        extra_headers = list(request.headers.__data__) if request.headers is not None else []
        client_ip, client_port = self._client_addr()
        extra_headers.append({'name': 'X-Sylk-Client-Ip', 'value': client_ip})
        if client_port is not None:
            extra_headers.append({'name': 'X-Sylk-Client-Port', 'value': client_port})
        session_info.backend.answer(sdp=request.sdp, headers=extra_headers)
        session_info.update_media(request.sdp)  # the answer is what got negotiated
        self.log.info('incoming session {session.id} answered'.format(session=session_info))

    def _RH_session_trickle(self, request):
        try:
            session_info = self.sip_sessions[request.session]
        except KeyError:
            raise APIError('Unknown session {request.session}'.format(request=request))

        if session_info.state == 'terminated':
            raise APIError('Session {request.session} is terminated'.format(request=request))

        session_info.backend.trickle(request.candidates)

        if not request.candidates:
            self.log.debug('session {session.id} negotiated ICE'.format(session=session_info))

    def _RH_session_terminate(self, request):
        try:
            session_info = self.sip_sessions[request.session]
        except KeyError:
            raise APIError('Unknown session {request.session}'.format(request=request))

        if session_info.state not in ('connecting', 'progress', 'early_media', 'accepted', 'established', 'ringing', 'local-updating', 'remote-updating'):
            raise APIError('Invalid state for terminating session {session.id}: {session.state}'.format(session=session_info))

        if session_info.direction == 'incoming' and session_info.state == 'connecting':
            session_info.backend.decline(self.decline_code)
        else:
            session_info.backend.hangup()
        self.log.info('{session.direction} session {session.id} will terminate'.format(session=session_info))

    def _RH_session_update(self, request):
        try:
            session_info = self.sip_sessions[request.session]
        except KeyError:
            raise APIError('Unknown session {request.session}'.format(request=request))

        if session_info.state == 'established':
            jsep_type = 'offer'
            session_info.state = 'local-updating'
        elif session_info.state == 'remote-updating':
            jsep_type = 'answer'
        else:
            raise APIError(
                'Invalid state for updating session {session.id}: {session.state}'.format(
                    session=session_info))

        headers = request.headers.__data__ if request.headers is not None else None
        try:
            session_info.backend.update(sdp=request.sdp, jsep_type=jsep_type, headers=headers)
        except Exception:
            if jsep_type == 'offer':
                session_info.state = 'established'
            raise
        if jsep_type == 'answer':
            session_info.update_media(request.sdp)  # local answer = what got negotiated
        else:
            session_info.local_offer = request.sdp

        self.log.info('{direction} session {id} sent {jsep} update'.format(
            direction=session_info.direction, id=session_info.id, jsep=jsep_type))

    def _RH_session_message(self, request):
        try:
            session_info = self.sip_sessions[request.session]
        except KeyError:
            raise APIError('Unknown session {request.session}'.format(request=request))

        if session_info.state not in ('established', 'accepted'):
            raise APIError('Invalid state session {session.id}: {session.state} for sending messages'.format(session=session_info))
        if session_info.call_link is not None:
            raise APIError('Messages are not available in a call to a call link')

        metadata = sanitize_metadata(getattr(request, 'metadata', None))
        if session_info.backend.chat_active and _is_chat_content_type(request.content_type):
            # the call has an MSRP chat stream (sipsimple backend): chat goes there
            self._send_session_chat_message(session_info, request, metadata)
            return

        self._send_in_dialog_sip_message(session_info, message_id=request.message_id, content=request.content, content_type=request.content_type, timestamp=request.timestamp,
                                         metadata=metadata)

    def _send_session_chat_message(self, session_info, request, metadata):
        # A session message sent on the MSRP chat stream of a call. This is chat,
        # so it is journaled as an outgoing message of the account and copied to
        # the account's other devices, as for account-message. Disposition
        # notifications are only relayed.
        account_info = session_info.account
        contact = _aor_text(session_info.remote_identity.uri)
        message_id = request.message_id
        content_type = request.content_type
        timestamp = request.timestamp or str(ISOTimestamp.now())
        journaled = content_type != IMDNDocument.content_type

        ns = CPIMNamespace('urn:ietf:params:imdn', 'imdn')
        additional_headers = [CPIMHeader('Message-ID', ns, message_id)]
        if journaled:
            additional_headers.append(CPIMHeader('Disposition-Notification', ns, 'positive-delivery, display'))
        metadata_header = metadata_cpim_header(metadata)
        if metadata_header is not None:
            additional_headers.append(metadata_header)

        self.log.info('sending {content_type} chat message {message_id} to {uri} in session {session}'.format(content_type=content_type, message_id=message_id, uri=contact, session=session_info.id))
        session_info.backend.send_chat_message(request.content, content_type, message_id, timestamp=timestamp, additional_headers=additional_headers)

        if not journaled:
            return
        MessageStorage().add(account=account_info.id,
                             contact=contact,
                             direction='outgoing',
                             content=request.content,
                             content_type=content_type,
                             timestamp=timestamp,
                             disposition_notification=['positive-delivery', 'display'],
                             message_id=message_id,
                             state='pending',
                             metadata=metadata)
        content = sylkrtc.AccountMessageRequest(transaction=str(uuid.uuid4()),
                                                account=account_info.id,
                                                uri=contact,
                                                message_id=message_id,
                                                content=request.content,
                                                content_type=content_type,
                                                timestamp=timestamp,
                                                metadata=metadata)
        self._fork_event_to_online_accounts(account_info, sylkrtc.AccountSyncEvent(account=account_info.id, type='message', action='add', content=content))

    def _RH_session_dtmf_info(self, request):
        try:
            session_info = self.sip_sessions[request.session]
        except KeyError:
            raise APIError('Unknown session {request.session}'.format(request=request))

        if session_info.state not in ('established', 'accepted', 'early_media', 'local-updating', 'remote-updating'):
            raise APIError(
                'Invalid state session {session.id}: {session.state} for DTMF info'.format(
                    session=session_info))

        duration = request.duration if request.duration else None
        session_info.backend.send_dtmf_info(digit=request.digit, duration=duration)
        self.log.debug('{session.direction} session {session.id} send DTMF INFO {digit} {duration}'.format(session=session_info, digit=request.digit, duration=duration))

    def _RH_videoroom_join(self, request):
        if request.session in self.videoroom_sessions:
            raise APIError('Session ID {request.session} already in use'.format(request=request))

        try:
            account_info = self.accounts_map[request.account]
        except KeyError:
            raise APIError('Unknown account specified: {request.account}'.format(request=request))

        parent_feed = None
        if getattr(request, 'parent', None):
            # an extra video of a participant: its own publisher must be in the room, from this connection
            try:
                parent_feed = self.videoroom_sessions[request.parent]
            except KeyError:
                raise APIError('Unknown parent session: {request.parent}'.format(request=request))
            if parent_feed.type != 'publisher' or parent_feed.parent_feed is not None or parent_feed.room.uri != request.uri:
                raise APIError('Session {request.parent} is not a publisher in room {request.uri}'.format(request=request))
            if sum(1 for session in self.videoroom_sessions if session.parent_feed is parent_feed) >= MAX_EXTRA_VIDEOS:
                raise APIError('At most {} extra videos per participant'.format(MAX_EXTRA_VIDEOS))

        try:
            videoroom = self.protocol.factory.videorooms[request.uri]
        except KeyError:
            videoroom = Videoroom(request.uri, request.audio, request.video, stereo=_sdp_wants_stereo(request.sdp))
            if videoroom.stereo:
                self.log.info('room {room} has stereo audio'.format(room=request.uri))
            self.protocol.factory.videorooms.add(videoroom)

        # request.account is whatever the client typed in account-add; it is
        # only an identity once a REGISTER succeeded. Guests (<id>@guest.<host>)
        # are unauthenticated by design and can only match guest.* entries;
        # any other unauthenticated account is checked as anonymous, so a
        # room restricted to some URIs or domains does not let it in.
        if account_info.auth_state or is_guest(account_info.id):
            acl_identity = request.account
        else:
            acl_identity = 'anonymous@anonymous.invalid'
        if not videoroom.allow_uri(acl_identity):
            self._maybe_destroy_videoroom(videoroom)
            raise APIError('is not allowed to join room {request.uri}'.format(request=request))

        if ('m=video' in request.sdp and 'm=audio' in request.sdp):
            media = 'audio/video'
        elif ('m=video' in request.sdp):
            media = 'video only'
        elif ('m=audio' in request.sdp):
            media = 'audio only'
        else:
            media = 'unknown'

        try:
            videoroom_handle = VideoroomPluginHandle(self.janus_session, event_handler=self._handle_janus_videoroom_event)

            try:
                try:
                    videoroom_handle.create(room=videoroom.id, config=videoroom.config, publishers=10)
                except JanusError as e:
                    if e.code != 427:  # 427 means room already exists
                        self.log.error('Janus could not create room {room} ({rule}): {error}'.format(room=request.uri, rule=_room_video_rule(videoroom), error=e))
                        raise
                else:
                    self.log.info('created room {room} ({rule}, max bitrate {bitrate})'.format(room=request.uri, rule=_room_video_rule(videoroom), bitrate=videoroom.config.max_bitrate))
                if parent_feed is not None:
                    label = (getattr(request, 'label', None) or 'Camera').strip()
                    owner_name = account_info.display_name or request.account.partition('@')[0]
                    display_name = '{} {}'.format(owner_name, label)
                else:
                    display_name = account_info.display_name
                videoroom_handle.join(room=videoroom.id, sdp=request.sdp, display_name=display_name, audio=videoroom.audio, video=videoroom.video)
            except Exception:
                videoroom_handle.detach()
                raise
        except Exception:
            self._maybe_destroy_videoroom(videoroom)
            raise

        videoroom_session = VideoroomSessionInfo(request.session, owner=self, janus_handle=videoroom_handle)
        videoroom_session.init_publisher(account=account_info, room=videoroom)
        videoroom_session.offered_video = _video_text(request.sdp)
        self.log.info('room {room}: {account} offers video {video}'.format(room=request.uri, account=request.account, video=videoroom_session.offered_video))
        videoroom_session.sip_instance = _sip_instance_participant_id(getattr(request, 'sip_instance', None))
        if videoroom_session.sip_instance:
            self.log.info('room {room}: its SIP leg with instance {instance} is this device'.format(room=request.uri, instance=videoroom_session.sip_instance))
        self.videoroom_sessions.add(videoroom_session)

        if parent_feed is not None:
            videoroom_session.parent_feed = parent_feed
            videoroom_session.label = (getattr(request, 'label', None) or 'Camera').strip()
            self.log.info('publish {media} to room {room}: {label}, an extra video of session {parent}'.format(
                room=request.uri, media=media, label=videoroom_session.label, parent=parent_feed.id))
        else:
            relayed = ', relayed by SIP Thor node {}'.format(self.relayed_by) if self.relayed_by else ''
            self.log.info('publish {media} to room {room}{relayed}'.format(room=request.uri, media=media, relayed=relayed))
            # the participant's chat leg to the room's focus; an extra video has none of its own
            notification_center = NotificationCenter()
            notification_center.add_observer(self, sender=videoroom_session.chat_handler)
            videoroom_session.chat_handler.start()
            # its call detail record, keyed by the Call-ID of that chat leg once it is known
            leg = CallLeg('videoroom', videoroom_session.id, 'outgoing', account_info.id, request.uri, room=request.uri)
            leg.client_ip, leg.client_port = self._client_addr()
            leg.client_ip = leg.client_ip or None
            leg.user_agent = account_info.user_agent
            leg.relayed_by = self.relayed_by
            leg.media = {media for media in ('audio', 'video') if 'm={}'.format(media) in (request.sdp or '')}
            leg.encryption = {medium: 'DTLS' for medium in leg.media}    # WebRTC: DTLS-SRTP to Janus
            leg.media_owner = videoroom_session     # its publisher handle: what the participant sends
            videoroom_session.cdr = leg
            CallRecords().save(leg)

        self.send(sylkrtc.VideoroomSessionProgressEvent(session=videoroom_session.id))

    def evict_videoroom_session(self, session, reason):
        """End a video room session on the server's initiative (the room moved to another node); the client is told it ended."""
        self.operations_queue.send(Operation(type='event', name='videoroom-evict', data=(session, reason)))

    def _EH_videoroom_evict(self, data):
        session, reason = data
        if session not in self.videoroom_sessions:
            return
        if session.cdr is not None:
            CallRecords().ended(session.cdr, reason)
        try:
            session.janus_handle.leave()    # Janus answers 'leaving ok', which cleans up the session and its feeds
        except Exception as e:
            self.log.warning('room {}: could not leave session {}: {}'.format(session.room.uri, session.id, e))
        self.send(sylkrtc.VideoroomSessionTerminatedEvent(session=session.id, reason=reason))

    def _RH_videoroom_leave(self, request):
        try:
            videoroom_session = self.videoroom_sessions[request.session]
        except KeyError:
            raise APIError('Unknown room session: {request.session}'.format(request=request))

        videoroom_session.janus_handle.leave()

        self.send(sylkrtc.VideoroomSessionTerminatedEvent(session=videoroom_session.id))

        # safety net in case we do not get any answer for the leave request
        # todo: to be adjusted later after pseudo-synchronous communication with janus is implemented
        reactor.callLater(2, call_in_green_thread, self._cleanup_videoroom_session, videoroom_session)

        self.log.debug('leaving room {session.room.uri}'.format(session=videoroom_session))

    def _RH_videoroom_configure(self, request):
        try:
            videoroom_session = self.videoroom_sessions[request.session]
        except KeyError:
            raise APIError('Unknown room session: {request.session}'.format(request=request))
        videoroom = videoroom_session.room
        # todo: should we send out events if the active participant list did not change?
        try:
            videoroom.active_participants = request.active_participants
        except ValueError as e:
            raise APIError(str(e))
        for session in videoroom:
            session.owner.send(sylkrtc.VideoroomConfigureEvent(session=session.id, active_participants=videoroom.active_participants, originator=request.session))

    def _RH_videoroom_feed_attach(self, request):
        # sent when a feed is subscribed for a given publisher
        if request.feed in self.videoroom_sessions:
            raise APIError('Video room session ID {request.feed} already in use'.format(request=request))

        try:
            base_session = self.videoroom_sessions[request.session]  # our 'base' session (the one used to join and publish)
        except KeyError:
            raise APIError('Unknown room session: {request.session}'.format(request=request))

        try:
            publisher_session = base_session.room[request.publisher]
        except KeyError:
            try:
                janus_publisher_id = int(request.publisher)
            except (TypeError, ValueError):
                raise APIError('Unknown publisher room session to attach to: {request.publisher}'.format(request=request))
            publisher_session = ExternalPublisherSession(
                id=request.publisher,
                publisher_id=janus_publisher_id,
                room=base_session.room,
            )
            self.log.info('attaching to external publisher {publisher.id} (janus_id={publisher.publisher_id})'.format(publisher=publisher_session))
        if publisher_session.publisher_id is None:
            raise APIError('Video room session {session.id} does not have a publisher ID'.format(session=publisher_session))

        videoroom_handle = VideoroomPluginHandle(self.janus_session, event_handler=self._handle_janus_videoroom_event)

        try:
            videoroom_handle.feed_attach(room=base_session.room.id, feed=publisher_session.publisher_id, offer_audio=base_session.room.audio, offer_video=base_session.room.video)
        except Exception:
            videoroom_handle.detach()
            raise

        videoroom_session = VideoroomSessionInfo(request.feed, owner=self, janus_handle=videoroom_handle)
        videoroom_session.init_subscriber(publisher_session, parent_session=base_session)
        self.videoroom_sessions.add(videoroom_session)
        # Discard a previous feed entry for the same publisher (id or
        # janus publisher_id) so a re-subscribe doesn't trip the assert
        # in PublisherFeedContainer.add. Happens when a client re-attaches
        # to the same publisher after a transient client-side event.
        try:
            base_session.feeds.discard(publisher_session.id)
        except Exception:
            pass
        try:
            base_session.feeds.discard(publisher_session.publisher_id)
        except Exception:
            pass
        base_session.feeds.add(publisher_session)
        self.log.debug('subscribe to {account} in room {session.room.uri} {feeds}'.format(account=publisher_session.account.id, session=videoroom_session, feeds=len(base_session.feeds)))

    def _RH_videoroom_feed_answer(self, request):
        try:
            videoroom_session = self.videoroom_sessions[request.feed]
        except KeyError:
            raise APIError('Unknown room session: {request.feed}'.format(request=request))
        if videoroom_session.parent_session.id != request.session:
            raise APIError('{request.feed} is not an attached feed of {request.session}'.format(request=request))

        if ('m=video' in request.sdp and 'm=audio' in request.sdp):
            media = 'audio/video'
        elif ('m=video' in request.sdp):
            media = 'video only'
        elif ('m=audio' in request.sdp):
            media = 'audio only'
        else:
            media = 'unknown'

        self.log.debug('{media} media accepted by room {session.room.uri}'.format(media=media, session=videoroom_session))
        offered = getattr(videoroom_session, 'offered_video', '')
        if not offered.startswith('none'):
            publisher_name = self._feed_publisher_name(videoroom_session)
            account = videoroom_session.parent_session.account.id
            if _has_video(request.sdp):
                self.log.info('room {session.room.uri}: {account} takes the video of {publisher}: {video}'.format(
                    session=videoroom_session, account=account, publisher=publisher_name, video=_video_text(request.sdp)))
            else:
                self.log.warning('room {session.room.uri}: {account} REFUSES the video of {publisher}: answer {answer}; the room offered {offered} (a codec or profile it cannot decode?)'.format(
                    session=videoroom_session, account=account, publisher=publisher_name, answer=_video_text(request.sdp), offered=offered))
        videoroom_session.janus_handle.feed_start(sdp=request.sdp)

    def _RH_videoroom_feed_detach(self, request):
        try:
            videoroom_session = self.videoroom_sessions[request.feed]
        except KeyError:
            raise APIError('Unknown room session to detach: {request.feed}'.format(request=request))
        if videoroom_session.parent_session.id != request.session:
            raise APIError('{request.feed} is not an attached feed of {request.session}'.format(request=request))
        videoroom_session.janus_handle.feed_detach()
        # safety net in case we do not get any answer for the feed_detach request
        # todo: to be adjusted later after pseudo-synchronous communication with janus is implemented
        try:
            publisher_account = videoroom_session.room[videoroom_session.publisher_id].account.id
        except KeyError:
            publisher_account = 'janus:{}'.format(videoroom_session.publisher_id)
        self.log.debug('unsubscribe from {account} in room {session.room.uri}'.format(account=publisher_account, session=videoroom_session))
        reactor.callLater(2, call_in_green_thread, self._cleanup_videoroom_session, videoroom_session)

    def _RH_videoroom_invite(self, request):
        try:
            base_session = self.videoroom_sessions[request.session]
        except KeyError:
            raise APIError('Unknown room session: {request.session}'.format(request=request))
        room = base_session.room
        participants = set(request.participants)
        originator = sylkrtc.SIPIdentity(uri=base_session.account.id, display_name=base_session.account.display_name)
        session_id = str(random.getrandbits(32))
        event = sylkrtc.AccountConferenceInviteEvent(account='placeholder', room=room.uri, originator=originator, session_id=self._callid_to_uuid(session_id))
        for protocol in self.protocol.factory.connections.difference([self.protocol]):
            connection_handler = protocol.connection_handler
            for account in participants.intersection(connection_handler.accounts_map):
                event.account = account
                connection_handler.send(event)
                room.log.info('invitation from %s for %s', originator.uri, account)
                room.log.debug('invitation from %s for %s with session-id %s', originator.uri, account, session_id)
                connection_handler.log.info('received an invitation from %s for %s to join room %s', originator.uri, account, room.uri)
        for participant in participants.difference([base_session.account.id]):
            if not any(session.account.id == participant for session in base_session.room):
                push.conference_invite(originator=originator, destination=participant, room=room.uri, call_id=session_id, audio=room.audio, video=room.video)

        chat_handler = base_session.chat_handler
        if chat_handler is None or chat_handler.sip_session is None:
            room.log.debug('skipping SIP REFER for invitees: chat session not yet established')
        elif not chat_handler.sip_session.remote_focus:
            room.log.debug('skipping SIP REFER for invitees: remote party is not a SIP focus')
        else:
            try:
                focus_uri = SIPURI.new(chat_handler.sip_session.remote_identity.uri)
            except SIPCoreError as e:
                room.log.warning('skipping SIP REFER for invitees: focus URI unresolved: {}'.format(e))
                focus_uri = None
            if focus_uri is not None:
                base_session_id = base_session.id
                base_session_owner = base_session.owner
                for participant in participants.difference([base_session.account.id]):
                    participant_str = participant if participant.startswith(('sip:', 'sips:')) else 'sip:{}'.format(participant)
                    try:
                        participant_uri = SIPURI.parse(participant_str)
                    except SIPCoreError:
                        room.log.warning('skipping SIP REFER for invitee {}: invalid URI'.format(participant))
                        continue
                    room.log.info('referring {} to SIP focus {} for room {}'.format(participant_uri, focus_uri, room.uri))

                    def _status_cb(p_uri, state, code, reason, _sid=base_session_id, _owner=base_session_owner, _room=room):
                        try:
                            _owner.send(sylkrtc.VideoroomInviteStatusEvent(
                                session=_sid,
                                participant=p_uri,
                                state=state,
                                code=code if code is not None else 0,
                                reason=reason or '',
                            ))
                        except Exception as e:
                            _room.log.warning('failed to forward invite-status event for {}: {}'.format(p_uri, e))

                    # Hint for the invitee: the room it is invited to through
                    # the focus (audio and chat) also has video, over sylkrtc
                    # (WebRTC, at the same room address).
                    # The focus copies it into its INVITE as X-Video-Room; a
                    # client that speaks sylkrtc offers to switch to it. Not
                    # for telephone numbers.
                    extra_params = {}
                    if room.video and not _is_phone_uri(participant_uri):
                        extra_params['video-room'] = 'sylkrtc'
                    SipFocusReferralHandler(focus_uri, participant_uri, base_session.account, room.log, status_callback=_status_cb,
                                            refer_to_extra_params=extra_params).start()

    def _RH_videoroom_remove(self, request):
        # Per-URI routing: send REFER ;method=BYE (RFC 4579) for SIP
        # participants — the conference focus BYEs them out of the
        # room — and a Janus videoroom kick request for WebRTC
        # participants (no SIP signalling for them; the kick goes
        # plugin-to-plugin). The client sends a single
        # videoroom-remove regardless of participant type; the gateway
        # picks the right primitive per URI by looking the URI up in
        #   - room publishers      → WebRTC, Janus kick
        #   - everything else      → SIP, REFER ;method=BYE
        # Used for client-driven kicks (per-tile hangup button); the
        # last-WebRTC-publisher cleanup in _kick_all_sip_participants_blocking
        # is a separate SIP-only path that doesn't need this routing.
        try:
            base_session = self.videoroom_sessions[request.session]
        except KeyError:
            raise APIError('Unknown room session: {request.session}'.format(request=request))
        room = base_session.room
        participants = set(request.participants)

        # Build the WebRTC publisher lookup table once. Keys are the
        # AoR-stripped lower-cased account.id (so URIs sent by the
        # client with sip:/sips: prefix or ;params still match).
        def _aor(u):
            s = str(u)
            if s.startswith('sip:'):
                s = s[4:]
            elif s.startswith('sips:'):
                s = s[5:]
            return s.split(';', 1)[0].lower()
        webrtc_publishers = {}
        for session in room:
            if session.type != 'publisher' or session.account is None or getattr(session, 'parent_feed', None) is not None:
                continue
            webrtc_publishers[_aor(session.account.id)] = session

        base_session_id = base_session.id
        base_session_owner = base_session.owner

        def _status_cb_factory(p_uri):
            def _status_cb(p_uri_inner, state, code, reason, _sid=base_session_id, _owner=base_session_owner, _room=room):
                try:
                    _owner.send(sylkrtc.VideoroomInviteStatusEvent(
                        session=_sid,
                        participant=p_uri_inner,
                        state=state,
                        code=code if code is not None else 0,
                        reason=reason or '',
                    ))
                except Exception as e:
                    _room.log.warning('failed to forward remove-status event for {}: {}'.format(p_uri_inner, e))
            return _status_cb

        def _kick_webrtc_publisher(target, label):
            # Janus kick + full teardown for ONE WebRTC publisher session.
            # `label` is used only for logging / the status event; the
            # session object itself is what's acted on, so this works
            # whether the target was resolved by session id (per-device)
            # or by AoR (legacy).
            publisher_id = getattr(target, 'publisher_id', None)
            if publisher_id is None:
                room.log.warning('skipping Janus kick for {}: no publisher_id'.format(label))
                return
            room.log.info('kicking WebRTC publisher {} (pid={}) from room {}'.format(label, publisher_id, room.uri))
            try:
                base_session.janus_handle.kick_publisher(room.id, publisher_id)
            except Exception as e:
                room.log.warning('Janus kick threw for {}: {}'.format(label, e))
                return

            # Janus only sends the 'kicked' event back to US (the
            # moderator) as an ack — it does NOT notify the kicked
            # publisher on their own handle. So Janus stops their media
            # but their gateway-side videoroom session AND the
            # client-side Conference object stay alive, leaving the
            # kicked user's phone silently connected. Drive the teardown
            # from this side: send the terminated event to the target's
            # WebSocket client and clean up the target's gateway state.
            # `target.owner` is the target's ConnectionHandler.
            target_owner = getattr(target, 'owner', None)
            if target_owner is not None:
                try:
                    target_owner.send(sylkrtc.VideoroomSessionTerminatedEvent(
                        session=target.id, reason='kicked'))
                except Exception as e:
                    room.log.warning('failed to forward kicked event to {}: {}'.format(label, e))
                try:
                    target_owner._cleanup_videoroom_session(target)
                except Exception as e:
                    room.log.warning('cross-connection cleanup of kicked session for {} failed: {}'.format(label, e))

            # Update the moderator's own roster. Janus sends the 'kicked'
            # event as an ack to the moderator INSTEAD of the 'leaving'
            # event other publishers receive when a peer drops, so the
            # normal _EH_janus_videoroom_event_leaving path that emits
            # VideoroomPublishersLeftEvent doesn't fire on this side.
            # Walk our own feeds (subscriptions to the kicked publisher)
            # to clean them up, then send the publishers-left event so
            # the moderator's client removes the tile from its grid.
            try:
                departed_subscriber = base_session.feeds.pop(publisher_id)
                departed_id = departed_subscriber.id
            except KeyError:
                departed_id = str(publisher_id)
            try:
                self.send(sylkrtc.VideoroomPublishersLeftEvent(
                    session=base_session.id, publishers=[departed_id]))
            except Exception as e:
                room.log.warning('failed to push publishers-left to moderator for {}: {}'.format(label, e))

            # Surface "200 OK" on the issuer's UI so the tile reconciles
            # to "removed" right away.
            try:
                _status_cb_factory(label)(label, 'success', 200, 'OK')
            except Exception:
                pass

        def _refer_bye_sip(target_uri_str, label, participant_id=None):
            # Remove a SIP participant by asking the conference focus to
            # REFER ;method=BYE its leg. When `participant_id` is given it
            # rides as a Refer-To ;participant_id=<token> parameter so the
            # focus drops exactly that endpoint even when several SIP
            # devices share one AoR (mirrors the SIP mute path). Without it
            # the focus falls back to AoR matching (legacy single-device).
            chat_handler = base_session.chat_handler
            if chat_handler is None or chat_handler.sip_session is None:
                room.log.debug('skipping SIP REFER ;method=BYE for {}: chat session not yet established'.format(label))
                return
            if not chat_handler.sip_session.remote_focus:
                room.log.debug('skipping SIP REFER ;method=BYE for {}: remote party is not a SIP focus'.format(label))
                return
            try:
                focus_uri = SIPURI.new(chat_handler.sip_session.remote_identity.uri)
            except SIPCoreError as e:
                room.log.warning('skipping SIP REFER ;method=BYE for {}: focus URI unresolved: {}'.format(label, e))
                return
            participant_str = target_uri_str if target_uri_str.startswith(('sip:', 'sips:')) else 'sip:{}'.format(target_uri_str)
            try:
                participant_uri = SIPURI.parse(participant_str)
            except SIPCoreError:
                room.log.warning('skipping SIP REFER ;method=BYE for {}: invalid URI {!r}'.format(label, participant_str))
                return
            room.log.info('removing SIP participant {} (pid={}) via REFER ;method=BYE from focus {} for room {}'.format(
                participant_uri, participant_id or '-', focus_uri, room.uri))
            SipFocusReferralHandler(focus_uri, participant_uri, base_session.account, room.log,
                                    status_callback=_status_cb_factory(label), method='BYE',
                                    refer_to_extra_params={'participant_id': participant_id} if participant_id else None).start()

        for participant in participants:
            # Path A — per-session removal (the multi-device fix). The
            # client sends the target's publisher id, which is exactly the
            # gateway's VideoroomSessionInfo.id (see the publishers roster:
            # dict(id=publisher_session.id, ...)), so room[participant]
            # resolves to ONE specific device even when several share a
            # single AoR. That's what makes "kick my other device" work:
            # same account, different session id. Only the requester's OWN
            # session is refused — leaving yourself is the hangup button's
            # job, not a kick.
            try:
                target_session = room[participant]
            except (KeyError, TypeError):
                target_session = None
            if target_session is not None and getattr(target_session, 'type', None) == 'publisher':
                if target_session.id == base_session.id:
                    room.log.info('skipping self-kick of own session {}'.format(target_session.id))
                    continue
                _kick_webrtc_publisher(target_session, participant)
                continue

            # Path A2 — SIP participant addressed by its focus
            # participant_id. A SIP caller behind the bridge has no gateway
            # videoroom session (so Path A's room[...] lookup misses), but
            # the focus assigns it a stable participant_id that the client
            # sends here (the same token the SIP mute uses). Map it to the
            # caller's URI from the NOTIFY-derived table and BYE that exact
            # leg, carrying the pid so the focus can disambiguate devices
            # sharing one AoR. WebRTC participants also have a focus pid but
            # are already handled above by session id, so exclude them here.
            try:
                _sip_pid_uri = room.participant_uris_by_pid.get(participant)
                _is_webrtc_pid = participant in room.webrtc_participants_by_pid
            except AttributeError:
                _sip_pid_uri = None
                _is_webrtc_pid = False
            if _sip_pid_uri is not None and not _is_webrtc_pid:
                _refer_bye_sip(_sip_pid_uri, participant, participant_id=participant)
                continue

            # Path B — legacy AoR routing for entries that aren't a session
            # id: SIP callers and not-yet-joined invitees. A bare AoR can't
            # tell two devices apart, so removal by the requester's own AoR
            # stays excluded here (use the per-session id path above to drop
            # a sibling device).
            if _aor(participant) == _aor(base_session.account.id):
                room.log.info('skipping AoR-based self removal for {}'.format(participant))
                continue
            participant_aor = _aor(participant)

            # WebRTC publisher reachable only by AoR (e.g. an older client
            # that sent a URI rather than a session id): same Janus kick.
            if participant_aor in webrtc_publishers:
                _kick_webrtc_publisher(webrtc_publishers[participant_aor], participant)
                continue

            # SIP branch — REFER ;method=BYE by AoR. Reached for plain URI
            # entries (a not-yet-joined invitee being cancelled, or an
            # older client that sent a URI). No participant_id to
            # disambiguate, so the focus matches by AoR (legacy behaviour).
            _refer_bye_sip(participant, participant)

    def _RH_videoroom_mute_participant(self, request):
        """Dispatch a per-participant mute request to the right backend.

        Two paths, picked from the room's `webrtc_participants_by_pid`
        map (rebuilt from every conference-info NOTIFY):

        1. WebRTC peer — `participant_id` resolves to a publisher session
           we own a WS connection to. Send a `mute-request` event over
           that connection so the recipient mutes its mic at the source
           and updates its local UI. Nothing is forwarded to the focus
           in this path: source-level mute IS the authoritative state
           for a WebRTC peer, and the recipient stays in control.

        2. SIP / bridge participant — no local WS session exists for the
           target. Send a SIP REFER ;method=MUTE / UNMUTE to the
           conference focus we already have a chat session with. The
           focus's conference application (see
           IncomingReferralHandler in conference/__init__.py) handles
           the method, identifies the target by Refer-To AoR with the
           optional ;participant_id=<token> override for multi-device
           disambiguation, and applies set_participant_muted() on the
           room. This replaces the earlier admin-HTTP-POST path that
           failed in deployments where the focus's admin endpoint is
           bound to a private IP unreachable from the webrtcgateway.
        """
        try:
            base_session = self.videoroom_sessions[request.session]
        except KeyError:
            raise APIError('Unknown room session: {request.session}'.format(request=request))
        room = base_session.room
        # Path 1: local WebRTC peer. The request carries the participant's
        # unified `id`. For a WebRTC publisher that id IS its videoroom
        # session id, so resolve it against the room directly; for a SIP
        # participant the same field is the focus's per-session token, which
        # won't resolve to a publisher session and so falls through to the
        # REFER path below. (The pid -> session map is kept as a fallback.)
        pid = str(getattr(request, 'participant_id', '') or '')
        target_session = None
        if pid:
            try:
                sess = room[pid]
            except (KeyError, TypeError):
                sess = None
            if sess is not None and getattr(sess, 'type', None) == 'publisher':
                target_session = sess
            else:
                try:
                    target_session = room.webrtc_participants_by_pid.get(pid)
                except AttributeError:
                    target_session = None
        if target_session is not None:
            try:
                target_session.owner.send(sylkrtc.VideoroomMuteRequestEvent(
                    session=target_session.id,
                    muted=bool(request.muted),
                    originator=request.session,
                ))
                room.log.info('mute dispatch (webrtc): {} muted={} via session {}'.format(
                    pid, bool(request.muted), target_session.id))
            except Exception as e:
                room.log.warning('mute dispatch (webrtc): {} muted={} failed: {}'.format(
                    pid, bool(request.muted), e))
            return
        # Path 2: SIP / bridge participant — REFER to the focus.
        chat_handler = base_session.chat_handler
        if chat_handler is None or chat_handler.sip_session is None:
            raise APIError('Conference chat session not yet established')
        if not chat_handler.sip_session.remote_focus:
            raise APIError('Remote party is not a SIP focus')
        try:
            focus_uri = SIPURI.new(chat_handler.sip_session.remote_identity.uri)
        except SIPCoreError as e:
            raise APIError('Focus URI unresolved: {}'.format(e))
        # Resolve a participant SIP URI from the NOTIFY-derived map so
        # the Refer-To carries something honest. With multiple devices
        # behind one AoR `participant_id` is still the authoritative
        # disambiguator (carried as a Refer-To parameter below), so a
        # missing entry is not fatal — we fall back to the focus's own
        # AoR and let the conference handler key off participant_id.
        participant_uri_str = None
        try:
            participant_uri_str = room.participant_uris_by_pid.get(pid)
        except AttributeError:
            participant_uri_str = None
        if not participant_uri_str:
            # Synthesise a Refer-To target that's at least syntactically
            # valid. The participant_id parameter is what the focus will
            # use for the actual lookup.
            participant_uri_str = str(focus_uri)
        if not participant_uri_str.lower().startswith(('sip:', 'sips:')):
            participant_uri_str = 'sip:{}'.format(participant_uri_str)
        try:
            participant_uri = SIPURI.parse(participant_uri_str)
        except SIPCoreError:
            raise APIError('Invalid participant URI: {!r}'.format(participant_uri_str))
        refer_method = 'MUTE' if bool(request.muted) else 'UNMUTE'
        room.log.info('referring {} ;method={} (pid={}) to SIP focus {} for room {}'.format(
            participant_uri, refer_method, pid, focus_uri, room.uri))

        def _status_cb(target, state, code, reason):
            if state == 'failed':
                room.log.warning('mute REFER for {} pid={} failed: {} {}'.format(
                    target, pid, code or '', reason or ''))
            else:
                room.log.info('mute REFER for {} pid={} state={} code={} reason={}'.format(
                    target, pid, state, code, reason))

        SipFocusReferralHandler(
            focus_uri,
            participant_uri,
            base_session.account,
            room.log,
            status_callback=_status_cb,
            method=refer_method,
            refer_to_extra_params={'participant_id': pid} if pid else None,
        ).start()

    def _RH_videoroom_session_trickle(self, request):
        try:
            videoroom_session = self.videoroom_sessions[request.session]
        except KeyError:
            raise APIError('Unknown room session: {request.session}'.format(request=request))
        videoroom_session.janus_handle.trickle(request.candidates)
        if not request.candidates and videoroom_session.type == 'publisher':
            self.log.debug('ICE negotiation to room {session.room.uri} completed'.format(session=videoroom_session))

    def _RH_videoroom_session_update(self, request):
        try:
            videoroom_session = self.videoroom_sessions[request.session]
        except KeyError:
            raise APIError('Unknown room session: {request.session}'.format(request=request))
        options = request.options.__data__
        if options:
            videoroom_session.janus_handle.update_publisher(options)
            modified = ', '.join('{}={}'.format(key, options[key]) for key in options)
            media = 'video'

            try:
                has_video = options['video']
            except KeyError:
                pass
            else:
                if not has_video:
                    media = 'audio only'

            try:
                publisher_account = videoroom_session.room[videoroom_session.publisher_id].account.id
            except KeyError:
                publisher_account = 'janus:{}'.format(videoroom_session.publisher_id)
            self.log.info('switched to {media} media to {account} in room {session.room.uri}'.format(account=publisher_account, session=videoroom_session, media=media))

    def _RH_videoroom_message(self, request):
        try:
            videoroom_session = self.videoroom_sessions[request.session]
        except KeyError:
            raise APIError('Unknown room session: {request.session}'.format(request=request))
        content_type = request.content_type
        content = request.content if content_type.startswith('text') else request.content.encode('latin1')
        message_id = request.message_id
        videoroom_session.chat_handler.send_message(message_id, content, content_type)

    def _RH_videoroom_composing_indication(self, request):
        try:
            videoroom_session = self.videoroom_sessions[request.session]
        except KeyError:
            raise APIError('Unknown room session: {request.session}'.format(request=request))
        videoroom_session.chat_handler.send_composing_indication(request.state, request.refresh)

    def _RH_videoroom_mute_audio_participants(self, request):
        try:
            videoroom_session = self.videoroom_sessions[request.session]
        except KeyError:
            raise APIError('Unknown room session: {request.session}'.format(request=request))
        videoroom = videoroom_session.room
        # Step 1: tell every WebRTC publisher in the room to mute its
        # own microphone (existing behaviour — the recipient client's
        # mute-audio handler will toggle the local mic at the source).
        for session in videoroom:
            session.owner.send(sylkrtc.VideoroomMuteAudioEvent(session=session.id, originator=request.session))
        # Step 2: for SIP-side participants (anyone in the room who
        # is not a WebRTC publisher and not the audio bridge itself),
        # send REFER ;method=MUTE to the conference focus through the
        # existing SipFocusReferralHandler path. The bridge advertises
        # its own pid on the room (`bridge_participant_id`); WebRTC
        # publishers were already addressed in step 1 above and live
        # in `room.webrtc_participants_by_pid`. Anything else in
        # `room.participant_uris_by_pid` is a real SIP caller behind
        # the bridge that won't get muted by the WebRTC mute-audio
        # broadcast. We need the focus URI from the chat handler's
        # SIP session for the referrer side of the REFER; bail out
        # quietly when the chat session isn't established yet (the
        # WebRTC mute portion has already done its work in that case).
        chat_handler = videoroom_session.chat_handler
        if chat_handler is None or chat_handler.sip_session is None:
            videoroom.log.debug('mute-all: chat session not ready; SIP-side REFERs skipped')
            return
        if not chat_handler.sip_session.remote_focus:
            videoroom.log.debug('mute-all: remote party is not a SIP focus; SIP-side REFERs skipped')
            return
        try:
            focus_uri = SIPURI.new(chat_handler.sip_session.remote_identity.uri)
        except SIPCoreError as e:
            videoroom.log.warning('mute-all: focus URI unresolved: {}'.format(e))
            return
        webrtc_pids = set()
        try:
            webrtc_pids = set(videoroom.webrtc_participants_by_pid.keys())
        except AttributeError:
            webrtc_pids = set()
        bridge_pid = getattr(videoroom, 'bridge_participant_id', None)
        pid_to_uri = {}
        try:
            pid_to_uri = dict(videoroom.participant_uris_by_pid)
        except AttributeError:
            pid_to_uri = {}
        referred = 0
        for pid, uri_str in pid_to_uri.items():
            if not pid or not uri_str:
                continue
            if pid in webrtc_pids:
                continue  # already covered by mute-audio broadcast
            if bridge_pid and pid == bridge_pid:
                continue  # the bridge itself isn't a participant
            if not uri_str.lower().startswith(('sip:', 'sips:')):
                uri_str = 'sip:{}'.format(uri_str)
            try:
                participant_uri = SIPURI.parse(uri_str)
            except SIPCoreError:
                videoroom.log.warning('mute-all: skipping SIP pid={} (invalid URI {!r})'.format(pid, uri_str))
                continue
            videoroom.log.info('mute-all: referring {} ;method=MUTE (pid={}) to focus {}'.format(
                participant_uri, pid, focus_uri))
            try:
                SipFocusReferralHandler(
                    focus_uri,
                    participant_uri,
                    videoroom_session.account,
                    videoroom.log,
                    method='MUTE',
                    refer_to_extra_params={'participant_id': pid},
                ).start()
                referred += 1
            except Exception as e:
                videoroom.log.warning('mute-all: REFER MUTE for pid={} failed: {}'.format(pid, e))
        if referred:
            videoroom.log.info('mute-all: dispatched {} SIP-side REFER MUTE(s)'.format(referred))

    def _RH_videoroom_toggle_hand(self, request):
        try:
            videoroom_session = self.videoroom_sessions[request.session]
        except KeyError:
            raise APIError('Unknown room session: {request.session}'.format(request=request))
        videoroom = videoroom_session.room
        if request.session_id:
            request_session = request.session_id
        else:
            request_session = request.session
        videoroom.raised_hands = request_session
        for session in videoroom:
            session.owner.send(sylkrtc.VideoroomRaisedHandsEvent(session=session.id, raised_hands=videoroom.raised_hands))

    # Event handlers

    def _EH_sip_backend(self, data):
        function, args, kw = data
        function(*args, **kw)

    # SIP backend events (see sip_backends.base.SIPBackendListener). They
    # are called from the operations queue by the SIP backends and contain
    # the backend independent part: the session/account state and the
    # events sent to the client.

    def sip_account_registering(self, account_info):
        if account_info.registration_state != 'registering':
            account_info.registration_state = 'registering'
            self.send(sylkrtc.AccountRegisteringEvent(account=account_info.id))

    def sip_account_registered(self, account_info):
        if account_info.registration_state != 'registered':
            account_info.registration_state = 'registered'
            account_info.auth_state = True
            # Registration recovered — forget the backoff history so the next
            # failure starts from the short end of the schedule again.
            account_info.registration_failure_count = 0
            account_info.cancel_register_retry()
            Metrics().increment('registrations')
            Metrics().mark('accounts', account_info.id)

            # the device proved it is the account's: record it (devices.py)
            devices.seen(account_info.id, account_info.device_id, account_info.device_name, account_info.user_agent,
                         self._client_ip(), 'websocket')
            contact = account_info.sip_backend.contact
            if contact:
                self.log.connections.info('registered contact {}{}'.format(contact, self._sip_backend_note(account_info)))
            else:
                self.log.connections.info('registered{}'.format(self._sip_backend_note(account_info)))
            storage = MessageStorage()
            storage.add_account(account=account_info.id)
            self._send_registered(account_info)
            if 'pn_app' in account_info.contact_params:
                token_storage = TokenStorage()
                token_storage.add(account_info.id, account_info.contact_params, account_info.user_agent)

    def sip_account_registration_failed(self, account_info, reason):
        if account_info.registration_state != 'failed':
            account_info.registration_state = 'failed'
            # Grows the backoff window applied to the next attempt, whether
            # that attempt comes from the client re-registering or from a
            # retry we scheduled ourselves.
            account_info.registration_failure_count += 1
            self.send(sylkrtc.AccountRegistrationFailedEvent(account=account_info.id, reason=reason))
            self.log.connections.info('registration failed via {proxy}{backend_note}: {reason} (attempt {count})'.format(
                proxy=account_info.sip_backend.proxy, backend_note=self._sip_backend_note(account_info), reason=reason, count=account_info.registration_failure_count))

    def sip_account_incoming_session(self, account_info, session_info, originator, sdp, call_id, headers=None):
        # session_info was created by the backend, with janus_handle, backend
        # and the init_incoming() data already set
        headers = {'headers': headers} if headers else {}
        self.sip_sessions.add(session_info)
        session_info.call_id = session_info.call_id or call_id
        session_info.cdr = self._call_leg(session_info, account_info)
        session_info.cdr.media_owner = session_info
        self._cdr_save(session_info)
        Metrics().increment('sessions')
        Metrics().increment('sessions_video' if 'video' in session_info.media else 'sessions_audio')
        self.send(sylkrtc.AccountIncomingSessionEvent(account=account_info.id, session=session_info.id, originator=originator, sdp=sdp, call_id=call_id, **headers))
        self.log.info('incoming session {session.id} from {session.remote_identity.uri!s} sent over WebSocket to {endpoint}'.format(
            session=session_info, endpoint=self._endpoint_description(account_info)))
        self._log_incoming_call_endpoints(account_info, session_info)

    def _endpoint_description(self, account_info):
        host, port = self._client_addr()
        address = '{}:{}'.format(host, port) if port is not None else host
        return '{} at {}'.format(account_info.user_agent or 'unknown client', address)

    def _log_incoming_call_endpoints(self, account_info, session_info):
        # The proxy forks the INVITE to every registered contact, and each
        # WebSocket connection gets its own copy, so every endpoint that
        # receives the call logs the line above. Once per call, also log
        # all endpoints of the account connected to this server and their
        # registration state, so an endpoint that is online but did not get
        # the call (not registered) stands out.
        if self.protocol is None:
            return
        now = time.monotonic()
        for key, logged_at in list(_incoming_call_endpoints_logged.items()):
            if now - logged_at > 60:
                del _incoming_call_endpoints_logged[key]
        key = (account_info.id, session_info.call_id or session_info.id)
        if key in _incoming_call_endpoints_logged:
            return
        _incoming_call_endpoints_logged[key] = now
        endpoints = []
        for protocol in list(self.protocol.factory.connections):
            handler = getattr(protocol, 'connection_handler', None)
            account = handler.accounts_map.get(account_info.id) if handler is not None else None
            if account is None:
                continue
            endpoints.append('{} [{}]'.format(handler._endpoint_description(account), account.registration_state or 'not registered'))
        self.log.info('incoming session {session.id} for {account}: {count} WebRTC endpoint(s) connected to this server: {endpoints}'.format(
            session=session_info, account=account_info.id, count=len(endpoints), endpoints=', '.join(endpoints) or 'none'))

    def sip_account_missed_session(self, account_info, originator):
        self.send(sylkrtc.AccountMissedSessionEvent(account=account_info.id, originator=originator))
        self.log.info('missed incoming call from {originator.uri}'.format(originator=originator))

    def _call_leg(self, session_info, account_info):
        remote = session_info.remote_identity
        leg = CallLeg('call', session_info.id, session_info.direction, account_info.id,
                      _aor_text(remote.uri) if remote is not None else None, remote.display_name if remote is not None else None)
        leg.client_ip, leg.client_port = self._client_addr()
        leg.client_ip = leg.client_ip or None
        leg.user_agent = account_info.user_agent
        try:
            leg.sip_backend = account_info.sip_backend.backend.name
        except AttributeError:
            pass
        if session_info.call_link:
            leg.call_link = '{id} ({name}) of {account}'.format(**session_info.call_link)
        return leg

    @staticmethod
    def _cdr_sync(session_info):
        leg = session_info.cdr
        if leg is None:
            return None
        leg.call_id = leg.call_id or session_info.call_id
        leg.media = set(session_info.media or ())
        leg.remote_rtp = dict(session_info.media_ports or {})
        leg.encryption = {medium: 'DTLS' for medium in leg.media if medium in ('audio', 'video')}   # WebRTC: DTLS-SRTP to Janus
        leg.remote_user_agent = getattr(session_info, 'remote_user_agent', None) or leg.remote_user_agent
        leg.sip_local_rtp = dict(getattr(session_info, 'sip_local_rtp', None) or {}) or leg.sip_local_rtp
        leg.sip_remote_rtp = dict(getattr(session_info, 'sip_remote_rtp', None) or {}) or leg.sip_remote_rtp
        leg.from_tag = getattr(session_info, 'from_tag', None) or leg.from_tag
        leg.to_tag = getattr(session_info, 'to_tag', None) or leg.to_tag
        return leg

    def _cdr_save(self, session_info):
        leg = self._cdr_sync(session_info)
        if leg is not None:
            CallRecords().save(leg)

    def _cdr_answered(self, session_info):
        leg = self._cdr_sync(session_info)
        if leg is not None:
            CallRecords().answered(leg)

    def _cdr_ended(self, session_info, reason=None, status=None):
        leg = self._cdr_sync(session_info)
        if leg is not None:
            CallRecords().ended(leg, reason, status)

    def sip_session_calling(self, session_info):
        session_info.state = 'progress'
        self.send(sylkrtc.SessionProgressEvent(session=session_info.id))
        self.log.debug('{session.direction} session {session.id} state: {session.state}'.format(session=session_info))

    def sip_session_proceeding(self, session_info, code):
        self.send(sylkrtc.ProceedingEvent(session=session_info.id, code=code))

    def sip_session_ringing(self, session_info):
        self.send(sylkrtc.RingingEvent(session=session_info.id))

    def _answer_for_client(self, session_info, sdp):
        """A far end's answer to the client's offer, completed with the m-lines it left out (see _complete_answer)."""
        if sdp is None or session_info.local_offer is None or session_info.state == 'remote-updating':
            return sdp      # (remote-updating: not an answer to the client's offer)
        completed = _complete_answer(session_info.local_offer, sdp)
        if completed != sdp:
            self.log.info('{session.direction} session {session.id}: the answer leaves out media of the offer, added as rejected'.format(session=session_info))
        return completed

    def sip_session_early_media(self, session_info, sdp, call_id=None):
        sdp = self._answer_for_client(session_info, sdp)
        session_info.state = 'early_media'
        session_info.call_id = session_info.call_id or call_id
        self._cdr_save(session_info)
        self.log.info('{session.direction} session {session.id} has early media'.format(session=session_info))
        self.send(sylkrtc.SessionEarlyMediaEvent(session=session_info.id, sdp=sdp, call_id=call_id))
        self.log.debug('{session.direction} session {session.id} state: {session.state}'.format(session=session_info))

    def sip_session_accepted(self, session_info, sdp=None, call_id=None, headers=None):
        if session_info.call_link is not None:
            headers = None
        sdp = self._answer_for_client(session_info, sdp)
        # sdp is the remote answer (outgoing sessions) or the remote answer to
        # a local re-INVITE (local-updating), already converted to WebRTC.
        if session_info.state in ('local-updating', 'remote-updating'):
            previous_state = session_info.state
            session_info.state = 'established'
            if sdp is not None:
                session_info.update_media(sdp, remote=True)
                self.send(sylkrtc.SessionUpdateEvent(session=session_info.id, state='accepted', sdp=sdp))
                self.log.info('{session.direction} session {session.id} update accepted ({prev}→established)'.format(
                    session=session_info, prev=previous_state))
            else:
                self.log.info('{session.direction} session {session.id} update completed without JSEP (was {prev})'.format(
                    session=session_info, prev=previous_state))
            return

        session_info.call_id = session_info.call_id or call_id
        if session_info.direction == 'outgoing' and sdp is not None:
            session_info.update_media(sdp, remote=True)
        self._cdr_answered(session_info)

        if session_info.state == 'established':
            # 'established' is the winning state and must not regress.
            #
            # These two events come from unrelated sources: established
            # means the ICE/DTLS media path is up (sip_session_established),
            # while accepted means the 200 OK arrived. On a call with early
            # media the answer SDP rides the 183, so media comes up during
            # the ringback and the media path is up BEFORE the 200 OK. This
            # branch used to overwrite 'established' with 'accepted',
            # and since nothing ever set it back, such sessions spent
            # their entire talking life in 'accepted' — silently
            # failing every request whose guard tested for
            # 'established' (in-dialog MESSAGE, and on the client side
            # the DTMF keypad and Call.sendDtmfInfo).
            #
            # The 200 OK is still real information, so the event is
            # still emitted: clients use it to start the call timer at
            # the true answer moment, stop ringback and report the
            # call connected. It is a notification, not a transition —
            # the session state stays 'established'.
            self.send(sylkrtc.SessionAcceptedEvent(session=session_info.id))
            self.log.info('{session.direction} session {session.id} answered (200 OK) while already established; '
                          'state stays {session.state}'.format(session=session_info))
            return

        if session_info.state == 'early_media':  # We had early media
            session_info.state = 'accepted'
            self.send(sylkrtc.SessionAcceptedEvent(session=session_info.id))
            self.log.debug('{session.direction} session {session.id} state: {session.state}'.format(session=session_info))
            return

        session_info.state = 'accepted'
        if session_info.direction == 'outgoing':
            assert sdp is not None
            headers = {'headers': headers} if headers else {}
            session_info.update_media(sdp, remote=True)  # the answer is what got negotiated
            self.send(sylkrtc.SessionAcceptedEvent(session=session_info.id, sdp=sdp, call_id=call_id, **headers))
        else:
            self.send(sylkrtc.SessionAcceptedEvent(session=session_info.id))
        self.log.debug('{session.direction} session {session.id} state: {session.state}'.format(session=session_info))

    def sip_session_established(self, session_info):
        session_info.state = 'established'
        self.send(sylkrtc.SessionEstablishedEvent(session=session_info.id))
        self.log.info('{session.direction} session {session.id} established'.format(session=session_info))

    def sip_session_update_received(self, session_info, sdp):
        # The remote party sent a re-INVITE; sdp is its offer converted to WebRTC
        session_info.state = 'remote-updating'
        session_info.update_media(sdp, remote=True)
        self.send(sylkrtc.SessionUpdateEvent(session=session_info.id, state='received', sdp=sdp))
        self.log.info('{session.direction} session {session.id} got remote re-INVITE'.format(session=session_info))

    def sip_session_updated(self, session_info, sdp=None):
        # A re-INVITE completed; sdp is the remote answer if we were the offerer
        previous_state = session_info.state
        session_info.state = 'established'
        if sdp is not None:
            session_info.update_media(sdp, remote=True)
            self.send(sylkrtc.SessionUpdateEvent(session=session_info.id, state='accepted', sdp=sdp))
            self.log.info('{session.direction} session {session.id} update accepted'.format(session=session_info))
        else:
            self.log.info('{session.direction} session {session.id} update completed (was {state})'.format(session=session_info, state=previous_state))

    def sip_session_update_failed(self, session_info, reason, sdp=None):
        # A local re-INVITE (session-update offer from the client) was
        # rejected or failed; the session goes on with the media it had. sdp,
        # when given, is the answer that closes the client's pending
        # renegotiation while keeping the previous media.
        previous_state = session_info.state
        session_info.state = 'established'
        if sdp is not None:
            self.send(sylkrtc.SessionUpdateEvent(session=session_info.id, state='failed', reason=reason, sdp=sdp))
        else:
            self.send(sylkrtc.SessionUpdateEvent(session=session_info.id, state='failed', reason=reason))
        self.log.info('{session.direction} session {session.id} update failed: {reason} (was {state})'.format(session=session_info, reason=reason, state=previous_state))

    def sip_session_terminated(self, session_info, reason, code=None):
        # code is the SIP status code when the termination came from the SIP
        # side, None when it came from the media side (e.g. the
        # PeerConnection went away).
        if session_info.state == 'terminated':
            return
        session_info.state = 'terminated'
        self._cdr_ended(session_info, reason, code)
        self.send(sylkrtc.SessionTerminatedEvent(session=session_info.id, reason=reason, call_id=session_info.call_id))
        if code is None:
            self.log.info('{session.direction} session {session.id} terminated ({reason})'.format(session=session_info, reason=reason))
        else:
            if session_info.direction == 'incoming' and code == 487:  # incoming call was cancelled -> missed
                self.send(sylkrtc.AccountMissedSessionEvent(account=session_info.account.id, originator=session_info.remote_identity.__dict__))
            if code >= 300:
                self.log.info('{session.direction} session {session.id} terminated ({reason})'.format(session=session_info, reason=reason))
            else:
                self.log.info('{session.direction} session {session.id} terminated'.format(session=session_info))
        self._cleanup_session(session_info)

    def sip_session_slow_link(self, session_info, uplink):
        if uplink:  # uplink is from janus' point of view
            if not session_info.slow_download:
                self.log.debug('poor download connectivity for session {session.id}'.format(session=session_info))
            session_info.slow_download = True
        else:
            if not session_info.slow_upload:
                self.log.debug('poor upload connectivity for session {session.id}'.format(session=session_info))
            session_info.slow_upload = True

    def sip_session_media(self, session_info, medium, receiving):
        # Janus (re)started or stopped receiving RTP from the WebRTC peer for one medium.
        self.log.debug('{session.direction} session {session.id} media {medium} receiving={receiving}'.format(
            session=session_info, medium=medium, receiving=receiving))

    @staticmethod
    def _in_call_sender(session_info, claimed, display_name=None):
        """Who sent a message received in a call: the other party of the call.

        The From inside a CPIM message (claimed) is written by the other party, who could put
        anyone there. It is taken only in a call the account placed to one of our own conferences:
        the room relays what the participants write, and checks their From. In an incoming call
        it is not, as the proxy does not authenticate a caller that says it is a conference."""
        remote = session_info.remote_identity
        uri = _aor_text(remote.uri)
        if claimed is not None:
            if session_info.direction == 'outgoing':
                host = uri.rpartition('@')[2].partition(':')[0].lower()
                own_hosts = {'conference.' + session_info.account.id.rpartition('@')[2].lower()}
                if GeneralConfig.videoconference_domain:
                    own_hosts.add(GeneralConfig.videoconference_domain.lower())
                if host in own_hosts:
                    uri = '{}@{}'.format(_text(claimed.uri.user), _text(claimed.uri.host))
                    return sylkrtc.SIPIdentity(uri=uri, display_name=_text(claimed.display_name) or None)
            display_name = claimed.display_name
        return sylkrtc.SIPIdentity(uri=uri, display_name=_text(remote.display_name or display_name) or None)

    def sip_session_message(self, session_info, content, content_type, sender_uri, sender_display_name=None):
        # An in-dialog SIP MESSAGE
        if session_info.call_link is not None:
            return
        cpim_message = None
        if content_type in ("application/im-iscomposing+xml", "text/pgp-public-key"):
            return
        elif content_type == "message/cpim":
            try:
                content = content if isinstance(content, str) else content.decode('latin1')
                cpim_message = CPIMPayload.decode(content.encode('utf-8'))
            except CPIMParserError:
                self.log.messaging.info('message rejected: CPIM parse error')
                return
            else:
                body = cpim_message.content if isinstance(cpim_message.content, str) else cpim_message.content.decode()
                content_type = cpim_message.content_type
                disposition = next(([item.strip() for item in header.value.split(',')] for header in cpim_message.additional_headers if header.name == 'Disposition-Notification'), None)
                message_id = next((header.value for header in cpim_message.additional_headers if header.name == 'Message-ID'), None)
                metadata = metadata_from_cpim_headers(cpim_message.additional_headers)
        else:
            body = content
            disposition = None
            metadata = None
            message_id = str(uuid.uuid4())

        timestamp = str(cpim_message.timestamp) if cpim_message is not None and cpim_message.timestamp is not None else str(ISOTimestamp.now())
        sender = self._in_call_sender(session_info, cpim_message.sender if cpim_message is not None else None, sender_display_name)

        if content_type in ("application/im-iscomposing+xml", "text/pgp-public-key"):
            return

        if content_type == IMDNDocument.content_type:
            document = IMDNDocument.parse(body)
            imdn_message_id = document.message_id.value
            imdn_status = document.notification.status.__str__()
            imdn_datetime = document.datetime.__str__()
            self.log.messaging.info('received in dialog IMDN message ({status}) from: {originator.uri}'.format(status=imdn_status, originator=sender))

            self.send(sylkrtc.SessionMessageDispositionNotificationEvent(session=session_info.id,
                                                                         state=imdn_status,
                                                                         message_id=imdn_message_id,
                                                                         message_timestamp=imdn_datetime,
                                                                         timestamp=timestamp,
                                                                         code=200,
                                                                         reason=''))
        else:
            self.log.messaging.info('received in dialog message ({content_type}) from: {originator.uri}'.format(content_type=content_type, originator=sender))

            self.send(sylkrtc.SessionMessageEvent(session=session_info.id,
                                                  sender=sender,
                                                  content=body,
                                                  content_type=content_type,
                                                  timestamp=timestamp,
                                                  disposition_notification=disposition,
                                                  message_id=message_id,
                                                  metadata=metadata))

    def sip_session_chat_message(self, session_info, message, msrp_message_id):
        # A message received on the MSRP chat stream of a call (sipsimple
        # backend). Unlike the in-dialog SIP MESSAGEs (metadata and control),
        # this is chat: the device in the call gets it as a session message, and
        # it is journaled as an incoming message of the account, with a live
        # copy to the account's other devices (not to this one, which has it).
        if session_info.call_link is not None:
            return
        account_info = session_info.account
        content_type = str(message.content_type)
        content = message.content
        if isinstance(content, bytes):
            content = content.decode('utf-8', 'replace')
        headers = message.additional_headers or []
        message_id = next((header.value for header in headers if header.name == 'Message-ID'), None) or msrp_message_id
        disposition = next(([item.strip() for item in header.value.split(',')] for header in headers if header.name == 'Disposition-Notification'), None)
        metadata = metadata_from_cpim_headers(headers)
        timestamp = str(message.timestamp) if message.timestamp is not None else str(ISOTimestamp.now())
        sender = self._in_call_sender(session_info, message.sender)
        storage = MessageStorage()

        if content_type == IMDNDocument.content_type:
            try:
                document = IMDNDocument.parse(content)
            except Exception as e:
                self.log.messaging.warning('invalid IMDN chat message from {}: {}'.format(sender.uri, e))
                return
            imdn_message_id = document.message_id.value
            imdn_status = str(document.notification.status)
            imdn_datetime = str(document.datetime)
            self.log.messaging.info('received chat IMDN ({status}) for message {message_id} from {sender} in session {session}'.format(status=imdn_status, message_id=imdn_message_id, sender=sender.uri, session=session_info.id))
            storage.update(account=account_info.id, state=imdn_status, message_id=imdn_message_id)
            self.send(sylkrtc.SessionMessageDispositionNotificationEvent(session=session_info.id,
                                                                         state=imdn_status,
                                                                         message_id=imdn_message_id,
                                                                         message_timestamp=imdn_datetime,
                                                                         timestamp=timestamp,
                                                                         code=200,
                                                                         reason=''))
            self._fork_event_to_online_accounts(account_info, sylkrtc.AccountDispositionNotificationEvent(account=account_info.id,
                                                                                                         state=imdn_status,
                                                                                                         message_id=imdn_message_id,
                                                                                                         message_timestamp=imdn_datetime,
                                                                                                         timestamp=timestamp,
                                                                                                         code=200,
                                                                                                         reason=''))
            return

        self.log.messaging.info('received {content_type} chat message {message_id} from {sender} in session {session}'.format(content_type=content_type, message_id=message_id, sender=sender.uri, session=session_info.id))
        self.send(sylkrtc.SessionMessageEvent(session=session_info.id,
                                              sender=sender,
                                              content=content,
                                              content_type=content_type,
                                              timestamp=timestamp,
                                              disposition_notification=disposition,
                                              message_id=message_id,
                                              metadata=metadata))
        if not _is_chat_content_type(content_type):
            return
        storage.add(account=account_info.id,
                    contact=sender.uri,
                    direction='incoming',
                    content=content,
                    content_type=content_type,
                    timestamp=timestamp,
                    disposition_notification=disposition,
                    message_id=message_id,
                    state='received',
                    metadata=metadata)
        self._fork_event_to_online_accounts(account_info, sylkrtc.AccountMessageEvent(account=account_info.id,
                                                                                     sender=sender,
                                                                                     content=content,
                                                                                     content_type=content_type,
                                                                                     timestamp=timestamp,
                                                                                     disposition_notification=disposition,
                                                                                     message_id=message_id,
                                                                                     metadata=metadata))

    def sip_session_chat_message_delivery(self, session_info, message_id, code, reason):
        # MSRP report (or failure) for a message we sent on the chat stream of a call
        account_info = session_info.account
        if code == 200:
            state = 'delivered'
            self.log.messaging.info('chat message {} was delivered in session {}'.format(message_id, session_info.id))
        else:
            state = 'failed'
            self.log.messaging.info('chat message {} was not delivered in session {}: {} {}'.format(message_id, session_info.id, code, reason))
        now = str(ISOTimestamp.now())
        MessageStorage().update(account=account_info.id, state=state, message_id=message_id)
        self.send(sylkrtc.SessionMessageDispositionNotificationEvent(session=session_info.id,
                                                                     code=code,
                                                                     reason=reason or '',
                                                                     state=state,
                                                                     message_id=message_id,
                                                                     message_timestamp=now,
                                                                     timestamp=now))
        self._fork_event_to_online_accounts(account_info, sylkrtc.AccountDispositionNotificationEvent(account=account_info.id,
                                                                                                     state=state,
                                                                                                     message_id=message_id,
                                                                                                     message_timestamp=now,
                                                                                                     timestamp=now,
                                                                                                     code=code,
                                                                                                     reason=reason or ''))

    def sip_session_message_delivery(self, session_info, code, reason):
        # Final response to an in-dialog MESSAGE we sent (see _send_in_dialog_sip_message)
        message_id, content, content_type = session_info._message_queue.popleft()
        body = CPIMPayload.decode(content)
        timestamp = body.timestamp

        if code < 300:
            self.log.messaging.info('in dialog message was delivered to remote party: %s', reason)
            state = 'accepted'
        else:
            self.log.messaging.info('message was not delivered to remote party %s: %s', code, reason)
            state = 'failed'
        self.send(sylkrtc.SessionMessageDispositionNotificationEvent(session=session_info.id,
                                                                     code=code,
                                                                     reason=reason,
                                                                     state=state,
                                                                     message_id=message_id,
                                                                     message_timestamp=str(timestamp),
                                                                     timestamp=str(ISOTimestamp.now())))

    def _EH_janus_videoroom(self, event):
        if isinstance(event, janus.PluginEvent):
            event_id = event.plugindata.data.__id__
            # Normalise hyphens in event names to underscores so they map to
            # valid handler method names (e.g. the 'stopped-talking'
            # audio-level event -> _EH_janus_videoroom_stopped_talking).
            try:
                handler = getattr(self, '_EH_janus_' + '_'.join(event_id).replace('-', '_'))
            except AttributeError:
                self.log.warning('unhandled Janus videoroom event: {event_name}'.format(event_name=event_id[-1]))
            else:
                self.log.debug('janus videoroom event: {event_name} (handle_id={event.sender})'.format(event=event, event_name=event_id[-1]))
                handler(event)
        else:  # janus.CoreEvent
            try:
                handler = getattr(self, '_EH_janus_videoroom_' + event.janus)
            except AttributeError:
                self.log.warning('unhandled Janus videoroom event: {event.janus}'.format(event=event))
            else:
                self.log.debug('janus videoroom event: {event.janus} (handle_id={event.sender})'.format(event=event))
                handler(event)

    def _EH_janus_videoroom_error(self, event):
        # fixme: implement error handling
        try:
            videoroom_session = self.videoroom_sessions[event.sender]
        except KeyError:
            self.log.error('got videoroom error event: {}'.format(event.__data__))
            self.log.warning('could not find room session with handle ID {event.sender} for error event'.format(event=event))
            return
        self.log.error('room {session.room.uri}: Janus error on the {session.type} session {session.id}: {data}'.format(session=videoroom_session, data=event.__data__))
        if videoroom_session.type == 'publisher':
            pass
        else:
            pass

    def _EH_janus_videoroom_webrtcup(self, event):
        try:
            videoroom_session = self.videoroom_sessions[event.sender]
        except KeyError:
            self.log.warning('could not find room session with handle ID {event.sender} for webrtcup event'.format(event=event))
            return
        if videoroom_session.type == 'publisher':
            self.log.debug('media published to room {session.room.uri}'.format(session=videoroom_session))
            self.send(sylkrtc.VideoroomSessionEstablishedEvent(session=videoroom_session.id))
        else:
            self.send(sylkrtc.VideoroomFeedEstablishedEvent(session=videoroom_session.parent_session.id, feed=videoroom_session.id))

    def _EH_janus_videoroom_hangup(self, event):
        try:
            videoroom_session = self.videoroom_sessions[event.sender]
        except KeyError:
            return
        reactor.callLater(2, call_in_green_thread, self._cleanup_videoroom_session, videoroom_session)
        self.log.debug('session with room {session.room.uri} ended'.format(session=videoroom_session))

    def _EH_janus_videoroom_slowlink(self, event):
        try:
            videoroom_session = self.videoroom_sessions[event.sender]
        except KeyError:
            self.log.warning('could not find room session with handle ID {event.sender} for slowlink event'.format(event=event))
            return
        if event.uplink:  # uplink is from janus' point of view
            if not videoroom_session.slow_download:
                self.log.debug('poor download connectivity to room {session.room.uri} with session {session.id}'.format(session=videoroom_session))
            videoroom_session.slow_download = True
        else:
            if not videoroom_session.slow_upload:
                self.log.debug('poor upload connectivity to room {session.room.uri} with session {session.id}'.format(session=videoroom_session))
            videoroom_session.slow_upload = True

    def _EH_janus_videoroom_media(self, event):
        # Janus starts / stops getting media on a handle (no_media_timer): for a publisher, whether its
        # audio and video really arrive, the first thing to know when nobody sees someone
        try:
            videoroom_session = self.videoroom_sessions[event.sender]
        except KeyError:
            return
        if videoroom_session.type != 'publisher':
            self.log.debug('room {session.room.uri}: Janus {state} {event.type} on feed {session.id}'.format(
                session=videoroom_session, event=event, state='receiving' if event.receiving else 'stopped receiving'))
            return
        account = videoroom_session.account.id if videoroom_session.account is not None else videoroom_session.id
        if event.receiving:
            self.log.info('room {session.room.uri}: Janus is receiving {event.type} from {account}'.format(session=videoroom_session, event=event, account=account))
        else:
            self.log.warning('room {session.room.uri}: Janus stopped receiving {event.type} from {account}{after}'.format(
                session=videoroom_session, event=event, account=account, after=' (nothing for %s s)' % event.seconds if event.seconds else ''))

    def _feed_publisher_name(self, videoroom_session):
        """The account of the publisher a feed (subscriber session) is of, or its Janus id (an external publisher)."""
        try:
            return videoroom_session.room[videoroom_session.publisher_id].account.id
        except (KeyError, AttributeError):
            return 'janus:{}'.format(videoroom_session.publisher_id)

    def _EH_janus_videoroom_detached(self, event):
        pass

    def _EH_janus_videoroom_talking(self, event):
        self._update_talking(event, talking=True)

    def _EH_janus_videoroom_stopped_talking(self, event):
        self._update_talking(event, talking=False)

    def _update_talking(self, event, talking):
        # Janus audiolevel events (talking / stopped-talking) are broadcast
        # to every participant handle in the room, so this may fire once per
        # connection — the write is idempotent (keyed by publisher id) so
        # duplicates are harmless. `data.id` is the talking publisher's feed
        # id, which matches a VideoroomSessionInfo.publisher_id via the
        # room's id map. We stash per-publisher speaker state on the shared
        # Videoroom for the admin UI's audio-levels endpoint to read.
        try:
            receiver = self.videoroom_sessions[event.sender]
        except KeyError:
            return
        room = getattr(receiver, 'room', None)
        if room is None:
            return
        data = event.plugindata.data
        publisher_id = getattr(data, 'id', None)
        if publisher_id is None:
            return
        dbov = getattr(data, 'audio_level_dbov_avg', None)
        # dBov-avg: 0 = loudest, 127 = silence. Map a talking sample to a
        # 0..255 level for the UI meter; a stopped sample reports zero.
        if talking and isinstance(dbov, (int, float)):
            level = int(round((1.0 - (max(0, min(127, dbov)) / 127.0)) * 255))
            level = max(0, min(255, level))
        else:
            level = 0
        # One-time positive confirmation that Janus audiolevel events are
        # actually arriving for this room — mirrors the UDP path's "first
        # audio-levels datagram" log so an operator can tell at a glance
        # whether the feature is live (vs. Janus not emitting events
        # because the audio-level RTP extension wasn't negotiated).
        if not room.webrtc_talking:
            room.log.info('Janus audio-level events active (first talking event received, publisher={})'.format(publisher_id))
        room.webrtc_talking[publisher_id] = {
            'talking': bool(talking),
            'dbov': dbov,
            'level': level,
            'ts': time.time(),
        }

    def _EH_janus_videoroom_joined(self, event):
        # send when a publisher successfully joined a room
        try:
            videoroom_session = self.videoroom_sessions[event.sender]
        except KeyError:
            self.log.warning('could not find room session with handle ID {event.sender} for joined event'.format(event=event))
            return

        if ('m=video' in event.jsep.sdp and 'm=audio' in event.jsep.sdp):
            media = 'audio/video'
        elif ('m=video' in event.jsep.sdp):
            media = 'video only'
        elif ('m=audio' in event.jsep.sdp):
            media = 'audio only'
        else:
            media = 'unknown'

        user_agent = getattr(videoroom_session.account, 'user_agent', None) or 'unknown'
        self.log.info('{session.account.id} joined room {session.room.uri} with {media} (user agent: {ua})'.format(session=videoroom_session, media=media, ua=user_agent))
        self.log.debug('joined room {session.room.uri} with session {session.id}'.format(session=videoroom_session))
        if _has_video(event.jsep.sdp):
            self.log.info('room {session.room.uri} takes video from {session.account.id}: {video}'.format(session=videoroom_session, video=_video_text(event.jsep.sdp)))
        elif getattr(videoroom_session, 'offered_video', '').startswith('none'):
            self.log.info('room {session.room.uri}: {session.account.id} publishes no video'.format(session=videoroom_session))
        else:
            self.log.warning('room {session.room.uri} takes NO video from {session.account.id}: answer {answer}; offered {offered}; {rule}'.format(
                session=videoroom_session, answer=_video_text(event.jsep.sdp), offered=getattr(videoroom_session, 'offered_video', '?'), rule=_room_video_rule(videoroom_session.room)))
        data = event.plugindata.data  # type: janus.VideoroomJoined
        videoroom_session.publisher_id = data.id
        room = videoroom_session.room
        assert event.jsep is not None
        self.send(sylkrtc.VideoroomSessionAcceptedEvent(session=videoroom_session.id, sdp=event.jsep.sdp, audio=room.audio, video=room.video, duration=room.duration, stereo=room.stereo))
        if videoroom_session.cdr is not None:
            CallRecords().answered(videoroom_session.cdr)
        # send information about existing publishers
        publishers = []
        for publisher in data.publishers:  # type: janus.VideoroomPublisher
            try:
                publisher_session = room[publisher.id]
            except KeyError:
                # External publisher (e.g. sip-janus-bridge connected
                # directly to Janus). The bridge packs its display name
                # and SIP URI into the Janus 'display' field with a TAB
                # separator; split them back out so clients see a real
                # user@domain entity with its own name. The individual SIP
                # callers behind the bridge are NOT Janus publishers — they
                # are appended below as surrogate participants from the
                # conference-info cache.
                ext_name, ext_uri = _parse_external_publisher_display(
                    publisher.display, publisher.id,
                )
                publishers.append(dict(
                    id=str(publisher.id),
                    uri=ext_uri,
                    display_name=ext_name,
                    type=_classify_external_publisher(room, ext_uri, publisher.id, self.log),
                ))
            else:
                # Native WebRTC publisher. Its id comes from the underlying
                # Janus publisher (carried as the videoroom session id). We
                # tag only its type — a WebRTC peer's mute is handled through
                # the mute-request / local-mic flow, so the focus's muted flag
                # is not surfaced for it.
                publishers.append(dict(
                    id=publisher_session.id,
                    uri=publisher_session.account.id,
                    display_name=publisher.display or '',
                    type='webrtc',
                    **_extra_video_fields(publisher_session)
                ))
        # Append SIP callers behind the bridge as surrogate participants so a
        # late joiner's initial list is complete in this one event. They have
        # no Janus feed (their audio reaches everyone through the bridge mix),
        # so the client renders them as audio-only tiles and never attaches a
        # subscription. Copy each cached dict so the model can't mutate the
        # room's shared cache.
        for sp in room.sip_participants:
            publishers.append(dict(sp))
        self.send(sylkrtc.VideoroomInitialPublishersEvent(session=videoroom_session.id, publishers=publishers))
        room.add(videoroom_session)  # adding the session to the room might also trigger sending an event with the active participants which must be sent last

    def _EH_janus_videoroom_attached(self, event):
        try:
            videoroom_session = self.videoroom_sessions[event.sender]
        except KeyError:
            self.log.warning('could not find room session with handle ID {event.sender} for attached event'.format(event=event))
            return

        # get the session which originated the subscription
        base_session = videoroom_session.parent_session
        assert base_session is not None
        assert event.jsep is not None and event.jsep.type == 'offer'

        if ('m=video' in event.jsep.sdp and 'm=audio' in event.jsep.sdp):
            media = 'audio/video'
        elif ('m=video' in event.jsep.sdp):
            media = 'video only'
        elif ('m=audio' in event.jsep.sdp):
            media = 'audio only'
        else:
            media = 'unknown'

        self.log.debug('{media} media proposed to room {session.room.uri}'.format(session=videoroom_session, media=media))
        videoroom_session.offered_video = _video_text(event.jsep.sdp)
        publisher_name = self._feed_publisher_name(videoroom_session)
        if _has_video(event.jsep.sdp):
            self.log.info('room {session.room.uri}: feed of {publisher} to {account}, the room offers video {video}'.format(
                session=videoroom_session, publisher=publisher_name, account=base_session.account.id, video=videoroom_session.offered_video))
        else:
            self.log.info('room {session.room.uri}: feed of {publisher} to {account} has no video ({video})'.format(
                session=videoroom_session, publisher=publisher_name, account=base_session.account.id, video=videoroom_session.offered_video))
        self.send(sylkrtc.VideoroomFeedAttachedEvent(session=base_session.id, feed=videoroom_session.id, sdp=event.jsep.sdp))

    def _EH_janus_videoroom_slow_link(self, event):
        pass

    def _EH_janus_videoroom_updated(self, event):
        pass

    def _EH_janus_videoroom_event_publishers(self, event):
        try:
            videoroom_session = self.videoroom_sessions[event.sender]
        except KeyError:
            self.log.warning('could not find room session with handle ID {event.sender} for publishers event'.format(event=event))
            return
        room = videoroom_session.room
        # send information about new publishers
        publishers = []
        for publisher in event.plugindata.data.publishers:  # type: janus.VideoroomPublisher
            try:
                publisher_session = room[publisher.id]
            except KeyError:
                # External publisher (e.g. sip-janus-bridge connected
                # directly to Janus). The bridge packs its display name
                # and SIP URI into the Janus 'display' field with the
                # form "<name>|<uri>"; split them back out so clients
                # see a real user@domain entity with its own name.
                ext_name, ext_uri = _parse_external_publisher_display(
                    publisher.display, publisher.id,
                )
                publishers.append(dict(
                    id=str(publisher.id),
                    uri=ext_uri,
                    display_name=ext_name,
                    type=_classify_external_publisher(room, ext_uri, publisher.id, self.log),
                ))
                continue
            publishers.append(dict(id=publisher_session.id, uri=publisher_session.account.id, display_name=publisher.display or '',
                                   **_extra_video_fields(publisher_session)))
        self.send(sylkrtc.VideoroomPublishersJoinedEvent(session=videoroom_session.id, publishers=publishers))

    def _EH_janus_videoroom_event_leaving(self, event):
        # this is a publisher
        publisher_id = event.plugindata.data.leaving  # publisher_id == 'ok' when the event is about ourselves leaving the room, else the publisher's janus ID
        try:
            base_session = self.videoroom_sessions[event.sender]
        except KeyError:
            if publisher_id != 'ok':
                self.log.warning('could not find room session with handle ID {event.sender} for leaving event'.format(event=event))
            return
        if publisher_id == 'ok':
            self.log.info('left room {session.room.uri}'.format(session=base_session))
            self.log.debug('left room {session.room.uri} with session {session.id}'.format(session=base_session))
            self._cleanup_videoroom_session(base_session)
            return
        try:
            publisher_session = base_session.feeds.pop(publisher_id)
            departed_id = publisher_session.id
        except KeyError:
            # The leaving publisher wasn't in our feeds — either we never
            # subscribed (e.g. an external bridge whose audio we don't
            # consume) or the publisher is unknown. Either way the client
            # may still have it in its participants list (we relayed the
            # publishers event earlier), so notify with the raw Janus id
            # so the UI removes the entry.
            departed_id = str(publisher_id)
        self.send(sylkrtc.VideoroomPublishersLeftEvent(session=base_session.id, publishers=[departed_id]))

    def _EH_janus_videoroom_event_left(self, event):
        # this is a subscriber
        try:
            videoroom_session = self.videoroom_sessions[event.sender]
        except KeyError:
            pass
        else:
            self._cleanup_videoroom_session(videoroom_session)

    def _EH_janus_videoroom_event_configured(self, event):
        pass

    def _EH_janus_videoroom_event_started(self, event):
        pass

    def _EH_janus_videoroom_event_unpublished(self, event):
        pass

    def _EH_janus_videoroom_event_kicked(self, event):
        # Janus videoroom plugin sends the "kicked" event in two
        # situations:
        #   (a) on the KICKED publisher's handle, telling them they
        #       were removed from the room — this is the one we have
        #       to act on (terminate the client's session so their
        #       phone drops the conference instead of sitting silently
        #       connected),
        #   (b) on the MODERATOR's handle as the synchronous ack of
        #       the kick request they just issued — same event shape
        #       but it just means "your kick worked".
        # We tell the two apart by checking the `kicked` field
        # (the kicked publisher's id) against our own publisher id:
        # equal → (a), we were kicked; not equal → (b), ignore.
        try:
            base_session = self.videoroom_sessions[event.sender]
        except KeyError:
            self.log.warning('kicked event for unknown handle {event.sender}'.format(event=event))
            return
        kicked_pid = getattr(event.plugindata.data, 'kicked', None)
        my_pid = getattr(base_session, 'publisher_id', None)
        if kicked_pid is not None and my_pid is not None and kicked_pid != my_pid:
            # Moderator ack — the kick succeeded but we weren't the
            # one removed from the room. Nothing to do on this side.
            self.log.debug('kicked ack: pid {} removed from room {} (we are pid {})'.format(
                kicked_pid, base_session.room.uri, my_pid))
            return
        self.log.info('kicked from room {session.room.uri} by moderation request'.format(session=base_session))
        # Tell the client the session was terminated so its Call /
        # Conference state-machine moves to 'terminated', closes the
        # PeerConnection and unmounts the conference UI.
        try:
            self.send(sylkrtc.VideoroomSessionTerminatedEvent(
                session=base_session.id, reason='kicked'))
        except Exception as e:
            self.log.warning('failed to forward kicked event to client: {}'.format(e))
        # Then clean up the gateway-side state — same path the normal
        # "publisher leaving" flow takes when our own publisher leaves
        # ("ok" branch of _EH_janus_videoroom_event_leaving).
        try:
            self._cleanup_videoroom_session(base_session)
        except Exception as e:
            self.log.warning('cleanup after kicked event failed: {}'.format(e))

    def _EH_janus_videoroom_event_display(self, event):
        # No-op: sylkrtc has no native "publisher-updated" event, and
        # re-emitting publishers-joined caused Android clients to add
        # the publisher a second time. Left+joined would force a full
        # WebRTC re-subscription — also unacceptable. So we just drop
        # display updates on the floor until the client/protocol grows
        # proper support.
        pass

    # Notification handlers

    def _NH_ChatSessionGotMessage(self, notification):
        session = notification.sender.sylk_session  # type: VideoroomSessionInfo
        message = notification.data.message
        sender = sylkrtc.SIPIdentity(uri=str(message.sender.uri), display_name=message.sender.display_name)
        content = message.content if isinstance(message.content, str) else message.content.decode('latin1')  # preserve binary data for transmitting over JSON
        if any(header.name == 'Message-Type' and header.value == 'status' and header.namespace == 'urn:ag-projects:xml:ns:cpim' for header in message.additional_headers):
            message_type = 'status'
        else:
            message_type = 'normal'
        self.send(sylkrtc.VideoroomMessageEvent(session=session.id, content=content, content_type=message.content_type, sender=sender, timestamp=str(message.timestamp), type=message_type))

    def _NH_ChatSessionGotComposingIndication(self, notification):
        session = notification.sender.sylk_session  # type: VideoroomSessionInfo
        composing = notification.data
        sender = sylkrtc.SIPIdentity(uri=str(composing.sender.uri), display_name=composing.sender.display_name)
        self.send(sylkrtc.VideoroomComposingIndicationEvent(session=session.id, state=composing.state, refresh=composing.refresh, content_type=composing.content_type, sender=sender))

    def _NH_ChatSessionDidDeliverMessage(self, notification):
        session = notification.sender.sylk_session  # type: VideoroomSessionInfo
        data = notification.data
        self.send(sylkrtc.VideoroomMessageDeliveryEvent(session=session.id, delivered=True, message_id=data.message_id, code=data.code, reason=data.reason))

    def _NH_ChatSessionDidNotDeliverMessage(self, notification):
        session = notification.sender.sylk_session  # type: VideoroomSessionInfo
        data = notification.data
        self.send(sylkrtc.VideoroomMessageDeliveryEvent(session=session.id, delivered=False, message_id=data.message_id, code=data.code, reason=data.reason))

    def _NH_SIPApplicationGotAccountDispositionNotification(self, notification):
        try:
            account_info = self.accounts_map[notification.sender]
        except KeyError:
            return

        if not account_info.auth_state:
            return

        message = notification.data.message
        key = ('imdn', message.message_id, message.state)
        if key in self._incoming_sent:
            return
        self._incoming_sent.append(key)
        self.log.messaging.debug('received IMDN {status} message {message_id} from {originator.uri}'.format(message_id=message.message_id, status=message.state, originator=notification.data.sender))
        self.send(message)

    def _NH_SIPApplicationGotAccountMessage(self, notification):
        try:
            account_info = self.accounts_map[notification.sender]
        except KeyError:
            return

        if not account_info.auth_state:
            return

        message = notification.data
        key = ('message', message.message_id)
        if key in self._incoming_sent:
            return
        self._incoming_sent.append(key)
        self.log.messaging.info('received {content_type} message {message_id} from {originator.uri}'.format(message_id=message.message_id, content_type=message.content_type, originator=message.sender))
        self.send(message)

    def _NH_SIPApplicationGotOutgoingAccountMessage(self, notification):
        try:
            account_info = self.accounts_map[notification.sender]
        except KeyError:
            return

        if not account_info.auth_state:
            return

        message = notification.data
        if message.content.message_id in self._outgoing_sent:
            return
        self._outgoing_sent.append(message.content.message_id)
        self.log.messaging.info('received outgoing {content_type} message {message_id} to {destination}'.format(message_id=message.content.message_id, content_type=message.content.content_type, destination=message.content.uri))
        self.send(message)

    def forked_message(self, account_id, event, outgoing):
        """A message from a SIP copy the proxy forked to this connection's contact: one the
        account sent itself (outgoing, a replicated copy) or one it got. The copy sent to a
        SylkServer stored it (maybe on another node, telling only the devices connected
        there): the client is only told, once -- this node may have told it already."""
        account_info = self.accounts_map.get(account_id)
        if account_info is None or not account_info.auth_state:
            return
        if isinstance(event, sylkrtc.AccountDispositionNotificationEvent):
            key, sent = ('imdn', event.message_id, event.state), self._incoming_sent
            text = 'received IMDN {} message {} (forked copy)'.format(event.state, event.message_id)
        elif outgoing:
            key, sent = event.content.message_id, self._outgoing_sent
            text = 'received outgoing {} message {} to {} (replicated copy)'.format(event.content.content_type, event.content.message_id, event.content.uri)
        else:
            key, sent = ('message', event.message_id), self._incoming_sent
            text = 'received {} message {} from {} (forked copy)'.format(event.content_type, event.message_id, event.sender.uri)
        if key in sent:
            return
        sent.append(key)
        self.log.messaging.info(text)
        self.send(event)

    def forked_sync_event(self, account_id, event):
        """What another device of the account read or removed, from the copy the SylkServer that
        handled it sent to this connection's contact."""
        account_info = self.accounts_map.get(account_id)
        if account_info is None or not account_info.auth_state:
            return
        self.log.messaging.info('received {} {} sync event (forked copy)'.format(event.type, event.action))
        self.send(event)

    def _NH_SIPApplicationGotAccountRemoveMessage(self, notification):
        try:
            account_info = self.accounts_map[notification.sender]
        except KeyError:
            return

        if not account_info.auth_state:
            return

        message = notification.data
        self.send(message)

    def _NH_SIPApplicationGotConversationReadMessage(self, notification):
        try:
            account_info = self.accounts_map[notification.sender]
        except KeyError:
            return

        if not account_info.auth_state:
            return

        message = notification.data
        self.send(message)

    def _NH_SIPApplicationGotConversationRemoveMessage(self, notification):
        try:
            account_info = self.accounts_map[notification.sender]
        except KeyError:
            return

        if not account_info.auth_state:
            return

        message = notification.data
        self.send(message)

    def _NH_SIPApplicationGotAddressbookUpdate(self, notification):
        # The account's addressbook changed on the XCAP server (xcap-diff
        # PUBLISH). Re-fetch and push it to this device. Fired on every
        # ConnectionHandler that has the account, so all the user's devices
        # are refreshed.
        try:
            account_info = self.accounts_map[notification.sender]
        except KeyError:
            return

        if not account_info.auth_state:
            return

        self.log.addressbook.info('addressbook changed on server (xcap-diff) — pushing refresh')
        # raise_on_error=True: if the re-fetch fails (XCAP unreachable / non-200),
        # do NOT broadcast. Pushing an empty addressbook to every online device
        # on a transient outage would look like a mass deletion and let clients
        # wipe local state. Skipping the refresh leaves every device with the
        # data it already has; the next successful change re-syncs them.
        addressbook = defer.maybeDeferred(get_addressbook, account_info, raise_on_error=True)
        if account_info.avatar_etags is not None:
            addressbook.addCallback(lambda result: attach_avatars(account_info, result, account_info.avatar_etags))
        def _push_refresh(result):
            self.send(sylkrtc.AccountAddressBookFetchedEvent(addressbook=result, account=account_info.id))
        def _skip_refresh(failure):
            self.log.addressbook.warning('addressbook re-fetch failed (%s) — skipping broadcast, devices keep current data' % failure.value)
        addressbook.addCallbacks(_push_refresh, _skip_refresh)
        return addressbook

    def _NH_SIPMessageDidSucceed(self, notification):
        notification_center = NotificationCenter()
        notification_center.remove_observer(self, sender=notification.sender)

        data = notification.data

        body = CPIMPayload.decode(notification.sender.body)
        message_id = next((header.value for header in body.additional_headers if header.name == 'Message-ID'), None)
        self.log.messaging.debug('message %s was accepted' % message_id)
        account = '{}@{}'.format(body.sender.uri.user.decode('utf-8'), body.sender.uri.host.decode('utf-8'))
        timestamp = body.timestamp

        if body.content_type != IMDNDocument.content_type:
            storage = MessageStorage()
            storage.update(account=account,
                           state='accepted',
                           message_id=message_id)

            event = sylkrtc.AccountDispositionNotificationEvent(account=account,
                                                                state='accepted',
                                                                message_id=message_id,
                                                                message_timestamp=str(timestamp),
                                                                code=data.code,
                                                                reason=data.reason,
                                                                timestamp=str(ISOTimestamp.now()))
            self.send(event)
            # The account may no longer be on this connection (socket was
            # replaced or the account was removed before the final response
            # arrived) — mirror _NH_SIPMessageDidFail and skip the fork
            # instead of raising KeyError.
            try:
                account_info = self.accounts_map[account]
            except KeyError:
                pass
            else:
                self._fork_event_to_online_accounts(account_info, event)

    def _NH_SIPMessageDidFail(self, notification):
        notification_center = NotificationCenter()
        notification_center.remove_observer(self, sender=notification.sender)
        data = notification.data
        body = CPIMPayload.decode(notification.sender.body)
        reason = data.reason.decode() if isinstance(data.reason, bytes) else data.reason
        callid = data.headers.get('Call-ID', Null).body if hasattr(data, 'headers') else None
        self.log.messaging.warning('could not deliver message to %s: %d %s (%s)' % (', '.join(([str(item.uri) for item in body.recipients])), data.code, reason, callid))
        message_id = next((header.value for header in body.additional_headers if header.name == 'Message-ID'), None)
        account = '{}@{}'.format(body.sender.uri.user.decode('utf-8'), body.sender.uri.host.decode('utf-8'))
        timestamp = body.timestamp

        if body.content_type != IMDNDocument.content_type:
            storage = MessageStorage()
            storage.update(account=account,
                           state='failed',
                           message_id=message_id)

            event = sylkrtc.AccountDispositionNotificationEvent(account=account,
                                                                state='failed',
                                                                message_id=message_id,
                                                                code=data.code,
                                                                reason=reason,
                                                                message_timestamp=str(timestamp),
                                                                timestamp=str(ISOTimestamp.now()))
            self._incoming_sent.append(('imdn', message_id, 'failed'))
            self.send(event)
            try:
                account_info = self.accounts_map[account]
            except KeyError:
                pass
            else:
                self._fork_event_to_online_accounts(account_info, event)
            if message_id in self._replicated_sent:
                self._send_failed_receipt(account, str(body.recipients[0].uri), event)

    def _send_failed_receipt(self, account, contact, event):
        """Tell the other devices of the account that a message it sent, which they show, has failed.

        As a receipt of the account to itself: the proxy forks it to the contacts of the account, on
        this node (told already), on the others and SIP. And in the journal, for those not connected:
        a sync returns new rows, not the new state of the message."""
        contact = _aor_text(contact)
        receipt_id = str(uuid.uuid4())
        MessageStorage().add(account=account,
                             contact=contact,
                             direction='incoming',
                             content=json.dumps(event.__data__),
                             content_type='message/imdn',
                             timestamp=event.timestamp,
                             disposition_notification='',
                             message_id=receipt_id,
                             state='received')
        self.log.messaging.info('sending IMDN failed for message {} to the other devices of {}'.format(event.message_id, account))
        receipt = IMDNDocument.create(message_id=event.message_id, datetime=event.message_timestamp, recipient_uri='sip:%s' % contact, notification=DeliveryNotification('failed'))
        identity = 'sip:%s' % account
        payload, content_type = CPIMPayload(receipt if isinstance(receipt, bytes) else receipt.encode(),
                                            IMDNDocument.content_type,
                                            charset='utf-8',
                                            sender=ChatIdentity(SIPURI.parse(identity), None),
                                            recipients=[ChatIdentity(SIPURI.parse(identity), None)],
                                            timestamp=event.timestamp,
                                            additional_headers=[CPIMHeader('Message-ID', CPIMNamespace('urn:ietf:params:imdn', 'imdn'), receipt_id)]).encode()
        MessageHandler().outgoing_message(identity, payload, content_type, identity)


# noinspection PyPep8Naming
@implementer(IObserver)
class VideoroomChatHandler(object):

    def __init__(self, session):
        self.sylk_session = session  # type: VideoroomSessionInfo
        self.sip_session = None      # type: Optional[Session]
        self.chat_stream = None
        self._started = False
        self._ended = False
        self._message_queue = deque()
        self._conference_participants = set()  # type: Set[str]
        self._last_emitted_participants = set()  # type: Set[str]
        # Per-participant snapshot last forwarded to THIS handler's client,
        # keyed by a stable diff key (participant_id for SIP surrogates,
        # 'webrtc:<aor>' for WebRTC publishers). Value:
        # {target_id, type, muted, publisher}. Diffed against the freshly
        # built snapshot on each conference-info NOTIFY to emit
        # publishers-joined / publishers-left / publisher-updated instead of
        # the whole-roster conference-participants event.
        self._participant_state = {}  # type: Dict[str, dict]

    @property
    def account(self):
        return self.sylk_session.account

    @property
    def room(self):
        return self.sylk_session.room

    @run_in_green_thread
    def start(self):
        if self._started:
            return
        self._started = True
        notification_center = NotificationCenter()
        # Each WebRTC participant opens its own chat leg to the conference focus
        # under its real AoR, so it appears as itself in the focus's roster (and
        # therefore to SIP-only subscribers) — no separate roster PUBLISH is
        # needed. This is a real session belonging to that user, authenticated
        # with the user's own credentials.
        from_uri = SIPURI.parse(self.account.uri)
        to_uri = SIPURI.parse('sip:{}'.format(self.room.uri))
        to_uri.host = to_uri.host.replace(b'videoconference', b'conference', 1)  # TODO: find a way to define this
        credentials = Credentials(username=from_uri.user, password=self.account.password.encode('utf-8'), digest=True)
        sip_account = DefaultAccount()
        # Resolve the focus route once per room and reuse it for the whole
        # conference, so every leg (each participant's chat session + its
        # conference-info SUBSCRIBE, and REFERs) reaches the same conference
        # bridge instance.
        try:
            route = self.room.get_conference_routes(self.room.log)[0]
        except (DNSLookupError, IndexError):
            self.end()
            self.room.log.error('chat session for {} failed: DNS lookup error'.format(self.account.id))
            notification_center.post_notification('ChatSessionDidFail', sender=self, data=NotificationData(originator='local', code=0, reason=None, failure_reason='DNS lookup error'))
            return
        if self._ended:  # end was called during DNS lookup
            self.room.log.debug('chat session for {} ended'.format(self.account.id))
            notification_center.post_notification('ChatSessionDidEnd', sender=self)
            return
        self.sip_session = Session(sip_account)
        self.chat_stream = MediaStreamRegistry.ChatStream()
        notification_center.add_observer(self, sender=self.sip_session)
        notification_center.add_observer(self, sender=self.chat_stream)
        self._route = route
        self.room.log.debug('chat {} starting at {}'.format(to_uri, route))
        # Advertise this connection's stable instance-id in the chat
        # session's Contact header (+sip.instance, RFC 5626). The conference
        # focus turns it into the endpoint's participant_id, which lets the
        # gateway later map a focus conference-info endpoint back to this
        # exact WebRTC device by id rather than by AoR. Best-effort: if the
        # contact URI can't be built or the sipsimple binding rejects the
        # parameter shape, fall back to the default contact (focus then
        # mints a random participant_id, i.e. the prior behaviour).
        contact_header = None
        try:
            instance_id = getattr(self.sylk_session.owner, 'sip_instance_id', None)
            if instance_id is not None:
                contact_header = ContactHeader(sip_account.contact[route])
                contact_header.parameters[b'+sip.instance'] = '"<urn:uuid:{}>"'.format(instance_id).encode()
        except Exception as e:
            self.room.log.warning('could not set +sip.instance on chat contact: {}'.format(e))
            contact_header = None
        # Explicitly route this session to the conference application on the
        # receiving SylkServer. Without the X-Sylk-App header the target server
        # falls back to its default_application / application_map (and to the
        # videoconference->conference host rewrite above), which is fragile.
        # Sending X-Sylk-App: conference makes the application selection
        # deterministic — get_application() reads this header first.
        extra_headers = [Header('X-Sylk-App', 'conference')]
        self.sip_session.connect(FromHeader(from_uri, self.account.display_name), ToHeader(to_uri), route=route, streams=[self.chat_stream], credentials=credentials, contact_header=contact_header, extra_headers=extra_headers)

    @run_in_twisted_thread
    def end(self):
        if self._ended:
            return
        notification_center = NotificationCenter()
        if self.sip_session is not None:
            notification_center.remove_observer(self, sender=self.sip_session)
            notification_center.remove_observer(self, sender=self.chat_stream)
            self.sip_session.end()
            self.sip_session = None
            self.chat_stream = None
            self._conference_participants = set()
            self._last_emitted_participants = set()
            self._participant_state = {}
            self.room.log.debug('chat session for {} ended'.format(self.account.id))
            notification_center.post_notification('ChatSessionDidEnd', sender=self)
        while self._message_queue:
            message_id, content, content_type = self._message_queue.popleft()
            data = NotificationData(message_id=message_id, message=None, code=0, reason='Chat session ended')
            notification_center.post_notification('ChatSessionDidNotDeliverMessage', sender=self, data=data)
        self._ended = True

    @run_in_twisted_thread
    def send_message(self, message_id, content, content_type='text/plain'):
        if self._ended:
            notification_center = NotificationCenter()
            data = NotificationData(message_id=message_id, message=None, code=0, reason='Chat session ended')
            notification_center.post_notification('ChatSessionDidNotDeliverMessage', sender=self, data=data)
        else:
            self._message_queue.append((message_id, content, content_type))
            if self.chat_stream is not None:
                self._send_queued_messages()

    @run_in_twisted_thread
    def send_composing_indication(self, state, refresh=None):
        if self.chat_stream is not None:
            self.chat_stream.send_composing_indication(state, refresh=refresh)

    def _send_queued_messages(self):
        while self._message_queue:
            message_id, content, content_type = self._message_queue.popleft()
            self.chat_stream.send_message(content, content_type, message_id=message_id)

    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_SIPSessionDidStart(self, notification):
        sess = self.sip_session
        leg = self.sylk_session.cdr
        if leg is not None and leg.call_id is None and getattr(sess, 'call_id', None):
            leg.call_id = sess.call_id      # the participant's videoroom leg goes by its chat leg's Call-ID
            CallRecords().save(leg)
        remote_focus = getattr(sess, 'remote_focus', False)
        remote_identity = getattr(sess, 'remote_identity', None)
        self.room.log.info(
            'chat session connected: account=%s remote=%s isfocus=%s '
            '(conference event subscription %s)',
            self.account.id,
            getattr(remote_identity, 'uri', '?') if remote_identity else '?',
            remote_focus,
            'will run automatically' if remote_focus else 'WILL NOT run (remote is not a focus)',
        )
        notification.center.post_notification('ChatSessionDidStart', sender=self)
        self._send_queued_messages()

    def _NH_SIPConferenceDidAddParticipant(self, notification):
        """
        Fires when we ourselves successfully add a participant to the
        conference via session.conference.add(uri). NOT triggered for
        other participants joining on their own — that comes through
        SIPSessionGotConferenceInfo. Logged here for completeness so
        every conference-related notification leaves a trace.
        """
        self.room.log.info(
            'SIPConferenceDidAddParticipant participant=%r',
            notification.data.participant,
        )

    def _NH_SIPConferenceDidRemoveParticipant(self, notification):
        """Fires when we ourselves remove a participant."""
        self.room.log.info(
            'SIPConferenceDidRemoveParticipant participant=%r',
            notification.data.participant,
        )

    def _NH_SIPConferenceDidNotAddParticipant(self, notification):
        self.room.log.warning(
            'SIPConferenceDidNotAddParticipant participant=%r code=%r reason=%r',
            notification.data.participant,
            getattr(notification.data, 'code', None),
            getattr(notification.data, 'reason', None),
        )

    def _NH_SIPConferenceDidNotRemoveParticipant(self, notification):
        self.room.log.warning(
            'SIPConferenceDidNotRemoveParticipant participant=%r code=%r reason=%r',
            notification.data.participant,
            getattr(notification.data, 'code', None),
            getattr(notification.data, 'reason', None),
        )

    def _NH_SIPSessionDidEnd(self, notification):
        notification.center.remove_observer(self, sender=self.sip_session)
        notification.center.remove_observer(self, sender=self.chat_stream)
        self.sip_session = None
        self.chat_stream = None
        self.end()
        self.room.log.debug('chat session for {} ended'.format(self.account.id))
        notification.center.post_notification('ChatSessionDidEnd', sender=self, data=notification.data)

    def _chat_failure_details(self, data):
        """Where the chat leg failed: SIP route, failing stage, MSRP transport, setup roles and both MSRP endpoints."""
        details = []
        route = getattr(self, '_route', None)
        if route is not None:
            details.append('sip_route={}:{};transport={}'.format(route.address, route.port, route.transport))
        if getattr(data, 'code', None):
            details.append('sip_code={} {}'.format(data.code, data.reason))
        if getattr(data, 'originator', None):
            details.append('originator={}'.format(data.originator))
        stream = self.chat_stream
        if stream is None:
            return ' '.join(details)
        try:
            connector = getattr(stream, 'msrp_connector', None)
            details.append('msrp_transport={}'.format(getattr(stream, 'transport', None)))
            if connector is not None:
                details.append('msrp_local_mode={}'.format(type(connector).__name__))
            details.append('msrp_local_setup={}'.format(getattr(stream, 'local_role', None)))
            local_uri = stream.local_uri
            if local_uri is not None:
                details.append('msrp_local={}:{}'.format(local_uri.host, local_uri.port))
            local_media = getattr(stream, 'local_media', None)
            if local_media is not None:
                path = local_media.attributes.getfirst(b'path')
                details.append('local_sdp_path={}'.format(path.decode() if path else None))
            remote_media = getattr(stream, 'remote_media', None)
            if remote_media is None:
                details.append('remote_sdp=none (failed before the answer was processed)')
            else:
                connection = remote_media.connection
                details.append('remote_sdp_c={}'.format(connection.address.decode() if connection is not None else None))
                details.append('remote_sdp_m={} {}'.format(remote_media.port, remote_media.transport.decode()))
                details.append('remote_setup={}'.format(remote_media.attributes.getfirst(b'setup', b'(none)').decode()))
                path = remote_media.attributes.getfirst(b'path')
                details.append('remote_sdp_path={}'.format(path.decode() if path else None))
                if path:
                    first_hop = path.decode().split()[0]
                    if connector is None or type(connector).__name__ != 'DirectAcceptor':
                        details.append('connect_target={}'.format(first_hop))
                    else:
                        details.append('waited_for_connection_from={}'.format(first_hop))
        except Exception as e:
            details.append('(details incomplete: {})'.format(e))
        return ' '.join(details)

    def _NH_SIPSessionDidFail(self, notification):
        failure_details = self._chat_failure_details(notification.data)
        notification.center.remove_observer(self, sender=self.sip_session)
        notification.center.remove_observer(self, sender=self.chat_stream)
        self.sip_session = None
        self.chat_stream = None
        self.end()
        self.room.log.error('chat session for {} failed: {} [{}]'.format(self.account.id, notification.data.failure_reason, failure_details))
        notification.center.post_notification('ChatSessionDidFail', sender=self, data=notification.data)

    # noinspection PyUnusedLocal
    def _NH_SIPSessionNewProposal(self, notification):
        self.sip_session.reject_proposal()

    def _NH_SIPSessionTransferNewIncoming(self, notification):
        # sylkserver's SIP Session class doesn't implement the transfer API
        # self.sip_session.reject_transfer(403)
        pass

    def _auto_mute_new_sip_participants(self, new_pid_uri_map, new_webrtc_pid_map, bridge_pid):
        """
        Send REFER ;method=MUTE for each newly-arrived SIP participant.

        Called from _NH_SIPSessionGotConferenceInfo once the per-NOTIFY
        pid maps have been rebuilt. The room-shared `auto_muted_pids`
        set records pids we have already auto-muted so multiple chat
        handlers (one per WebRTC client subscribed to this room) don't
        race to issue redundant REFERs for the same arrival.

        Pids no longer present in the current roster are dropped from
        the set so a participant that leaves and rejoins (focus mints
        a fresh pid for the new session) gets auto-muted again.

        WebRTC publishers and the audio-bridge endpoint are excluded —
        WebRTC peers are addressed through the regular client-side
        mute flow / mute-all broadcast, and muting the bridge would
        silence the entire PSTN leg of the conference.
        """
        room = self.room
        # Prune stale pids first so the set never grows unbounded.
        try:
            current_pids = set(new_pid_uri_map.keys())
            room.auto_muted_pids = {p for p in room.auto_muted_pids if p in current_pids}
        except Exception:
            room.auto_muted_pids = set()
        # Pre-resolve the focus URI once; bail if the chat session
        # isn't ready yet (a brand-new NOTIFY can race the SIP
        # session setup on initial join).
        if self.sip_session is None or not getattr(self.sip_session, 'remote_focus', False):
            return
        try:
            focus_uri = SIPURI.new(self.sip_session.remote_identity.uri)
        except SIPCoreError as e:
            room.log.debug('auto-mute: focus URI unresolved: {}'.format(e))
            return
        # Find an AccountInfo to attribute the REFER to. The chat
        # handler's own session is bound to a specific account already
        # (self.account); reuse it. Without an account credentials are
        # missing and SipFocusReferralHandler can't authenticate.
        if self.account is None:
            return
        new_sip_pids = []
        for pid, uri_str in new_pid_uri_map.items():
            if not pid or not uri_str:
                continue
            if pid in new_webrtc_pid_map:
                continue  # WebRTC peer; not a SIP arrival
            if bridge_pid and pid == bridge_pid:
                continue  # audio-bridge endpoint
            if pid in room.auto_muted_pids:
                continue  # already auto-muted this pid in this room
            new_sip_pids.append((pid, uri_str))
        if not new_sip_pids:
            return
        for pid, uri_str in new_sip_pids:
            if not uri_str.lower().startswith(('sip:', 'sips:')):
                uri_str = 'sip:{}'.format(uri_str)
            try:
                participant_uri = SIPURI.parse(uri_str)
            except SIPCoreError:
                room.log.warning('auto-mute: skipping SIP pid={} (invalid URI {!r})'.format(pid, uri_str))
                continue
            # Mark the pid as claimed BEFORE dispatching so a second
            # chat handler hitting this code path on the same NOTIFY
            # (rare but possible if NOTIFYs interleave) sees the set
            # entry and skips. The REFER itself is async; if it fails
            # downstream the pid stays marked until the participant
            # leaves and rejoins.
            room.auto_muted_pids.add(pid)
            room.log.info('auto-mute: referring {} ;method=MUTE (pid={}) — new SIP arrival'.format(
                participant_uri, pid))
            try:
                SipFocusReferralHandler(
                    focus_uri,
                    participant_uri,
                    self.account,
                    room.log,
                    method='MUTE',
                    refer_to_extra_params={'participant_id': pid},
                ).start()
            except Exception as e:
                room.log.warning('auto-mute: REFER MUTE for pid={} failed: {}'.format(pid, e))
                # Roll back so a retry on the next NOTIFY is possible.
                room.auto_muted_pids.discard(pid)

    def _NH_SIPSessionGotConferenceInfo(self, notification):
        conference_info = notification.data.conference_info
        current_display = {}
        for user in conference_info.users:
            display = user.display_text.value if user.display_text else None
            current_display[user.entity] = display
        # Diagnostic: surface incoming NOTIFY so we can correlate
        # mute REFER → focus republish → gateway forward → client
        # event end-to-end. Prints one line per arriving NOTIFY with
        # a short "uri[muted=…]" summary per endpoint. Cheap and
        # essential when chasing "icon didn't update" reports.
        try:
            _summary = []
            for u in conference_info.users:
                _ent = str(getattr(u, 'entity', '') or '')
                _eps = []
                for ep in u:
                    _m = getattr(ep, 'muted', None)
                    if _m is not None and hasattr(_m, 'value'):
                        _m = _m.value
                    _eps.append('muted={}'.format(_m))
                _summary.append('{}[{}]'.format(_ent, ','.join(_eps) or '-'))
            self.room.log.info('conference-info NOTIFY in: {}'.format(' | '.join(_summary)))
        except Exception as e:
            self.room.log.debug('conference-info NOTIFY summary failed: {}'.format(e))
        def _aor(uri):
            if uri.startswith('sip:'):
                uri = uri[4:]
            elif uri.startswith('sips:'):
                uri = uri[5:]
            return uri.split(';', 1)[0]

        def _is_bridge(uri):
            return _is_bridge_uri(uri)

        webrtc_publishers = {}
        # participant_id (focus token) -> WebRTC publisher session, keyed by
        # each connection's SIP instance-id. Every WebRTC connection
        # advertises a stable +sip.instance (ConnectionHandler.sip_instance_id)
        # on its conference chat session; the focus publishes that value back
        # as the endpoint's participant_id. So this is a PRECISE per-device
        # link — unlike the AoR map below it neither collapses two devices on
        # one AoR nor swallows a genuine SIP caller that happens to share a
        # WebRTC user's AoR. It is the key the per-endpoint classification
        # further down uses instead of matching by AoR.
        webrtc_by_instance = {}
        for session in self.room:
            if session.type != 'publisher' or session.account is None or getattr(session, 'parent_feed', None) is not None:
                continue
            webrtc_publishers[session.account.id] = session
            instance_id = getattr(getattr(session, 'owner', None), 'sip_instance_id', None)
            if instance_id is not None:
                webrtc_by_instance[str(instance_id)] = session
            # the client's own SIP stack in the conference (Blink's MSRP chat), as it announced on join
            client_instance = getattr(session, 'sip_instance', None)
            if client_instance:
                webrtc_by_instance[client_instance] = session

        # Find the bridge participant up front so we can log its admin
        # + UDP endpoints on every fresh arrival below. The bridge is
        # the only User in the NOTIFY that carries the agp-conf:admin*
        # extensions; scanning the list once here is cheap and avoids
        # threading state down through the per-user loop further below
        # just for logging.
        bridge_admin_url = None
        bridge_admin_token = None
        bridge_udp_endpoint = None
        for u in conference_info.users:
            if _is_bridge(getattr(u, 'entity', None)):
                bridge_admin_url = Videoroom._extension_value(getattr(u, 'admin_endpoint_url', None))
                bridge_admin_token = Videoroom._extension_value(getattr(u, 'admin_endpoint_token', None))
                bridge_udp_endpoint = Videoroom._extension_value(getattr(u, 'audio_levels_udp_endpoint', None))
                break

        sip_set = set(current_display)
        # Mirror the SIP-side roster onto the Videoroom so the
        # auto-kick path (which fires when the last WebRTC publisher
        # leaves) has an accurate, up-to-date list of SIP participants
        # to REFER ;method=BYE. The room outlives any single chat
        # handler, so this is the only place all handlers converge on
        # a shared view of who's currently in the conference focus.
        self.room._sip_roster = dict(current_display)
        previous_sip_set = self._conference_participants
        for entity in sip_set - previous_sip_set:
            if _aor(entity) in webrtc_publishers:
                continue
            display = current_display[entity]
            label = '{} <{}>'.format(display, _aor(entity)) if display else _aor(entity)
            self.room.log.info('SIP participant joined: {}'.format(label))
            # Show the bridge-advertised endpoints alongside every new
            # arrival so the operator can correlate which admin / UDP
            # endpoint that participant should be addressed through.
            # Token is a secret — print only a short prefix.
            if bridge_admin_url:
                token_preview = (bridge_admin_token[:6] + '…') if bridge_admin_token else '(no token)'
                udp_text = bridge_udp_endpoint or '(no UDP)'
                self.room.log.info('  bridge admin: {url} token={token} udp={udp}'.format(
                    url=bridge_admin_url, token=token_preview, udp=udp_text))
        for entity in previous_sip_set - sip_set:
            if _aor(entity) in webrtc_publishers:
                continue
            self.room.log.info('SIP participant left: {}'.format(_aor(entity)))
        self._conference_participants = sip_set

        sip_aor_map = {_aor(entity): entity for entity in sip_set}
        combined_set = set(sip_aor_map) | set(webrtc_publishers)
        # Build a richer dedup signature than just the participant URI
        # set: also fold in each endpoint's muted / status state, so a
        # mute/unmute toggle (which doesn't change the roster) still
        # passes the dedup gate and reaches the client. Without this,
        # a moderator-driven mute via REFER ;method=MUTE updates the
        # focus's audio_stream.muted flag and republishes conference
        # info, but the gateway saw an unchanged participant set and
        # returned early — the WebRTC client's tile never repainted.
        #
        # Tiny pre-scan over conference_info.users; mirrors the EXACT
        # extraction the diagnostic NOTIFY summary above uses (which
        # demonstrably sees muted=True), to avoid any divergence
        # between what gets logged and what gets dedup-compared. The
        # earlier attempt used a `_muted_of()` helper that called
        # `getattr(muted_elem, 'value', muted_elem)` — that path
        # silently lost the value for the sipsimple bool descriptor
        # in some cases, producing muted=None even when the summary
        # right above logged muted=True. Inline + minimal here.
        state_sig_parts = []
        for u in conference_info.users:
            ep_states = []
            for ep in u:
                ep_pid = Videoroom._extension_value(getattr(ep, 'participant_id', None))
                ep_status = getattr(ep, 'status', None)
                if ep_status is not None and hasattr(ep_status, 'value'):
                    ep_status = ep_status.value
                # Muted: same two-step the summary does — fetch the
                # attribute, unwrap .value if the descriptor returned
                # a wrapper. Whatever bool/None comes out goes into
                # the signature tuple as-is; equality between two
                # signatures fires only if BOTH the bool flag and the
                # absence/presence change.
                _ep_muted = getattr(ep, 'muted', None)
                if _ep_muted is not None and hasattr(_ep_muted, 'value'):
                    _ep_muted = _ep_muted.value
                ep_states.append((ep_pid or '', _ep_muted, str(ep_status or '')))
            state_sig_parts.append((str(getattr(u, 'entity', '') or ''), tuple(ep_states)))
        state_signature = tuple(state_sig_parts)
        # Dedup intentionally disabled. The previous dedup compared the
        # current state signature against `_last_emitted_state` (per-
        # chat-handler) and skipped the forward when nothing changed.
        # In the wild this hid the muted-state initial snapshot from
        # clients that reconnected (bundle reload, transport blip) AFTER
        # the muted state had already been emitted to the OLD handler —
        # the new handler had None _last_emitted_state, but the OLD
        # handler's state was preserved on its singleton _sip_roster
        # and (despite the per-handler reset) the FIRST NOTIFY a fresh
        # client receives can end up identical to its self-initialised
        # baseline if the join NOTIFY isn't a fresh-roster event. Net
        # effect for the user: the SIP-tile mute icon was stuck on
        # unmuted even after the focus reported muted=True.
        # Conference-info NOTIFYs are infrequent (one per join/leave/
        # mute/state change), so emitting every one to the client is
        # not a noise problem. Keep the bookkeeping fields so any
        # external observer relying on them survives; they just don't
        # gate the forward anymore.
        self._last_emitted_participants = combined_set
        self._last_emitted_state = state_signature
        self.room.log.debug('conference-info forward (dedup disabled): roster_size={} endpoints_total={}'.format(len(combined_set),sum(len(p[1]) for p in state_signature)))

        # Rebuild the participant_id → label cache for this room from
        # the current NOTIFY. Audio-level UDP datagrams arrive keyed by
        # participant_id (an opaque token); the periodic log resolves
        # back to "display <aor>" via this map.
        new_labels = {}
        # participant_id → VideoroomSession for every WebRTC publisher
        # currently in this room. Used by _RH_videoroom_mute_participant
        # to dispatch a per-participant mute event over the publisher's
        # own WS connection instead of proxying through the conference
        # focus's admin API — for WebRTC peers we want the mic to be
        # muted at the source, not just suppressed at the mix.
        new_webrtc_pid_map = {}
        # participant_id → user.entity (SIP URI string) for every user
        # in this NOTIFY. The SIP-side mute path uses it to build a
        # truthful Refer-To URI for the REFER ;method=MUTE / UNMUTE
        # the gateway sends back to the focus.
        new_pid_uri_map = {}
        payload_participants = []
        # Native-primitive view built alongside payload_participants:
        #   current_surrogates - SIP callers (type='sip') as publisher dicts,
        #                        cached on the room for join seeding.
        #   current_state      - diff map (see _participant_state) used to emit
        #                        join/leave/update deltas to this handler's
        #                        client. Only SIP surrogates are tracked here;
        #                        WebRTC join/leave/mute is owned by the native
        #                        videoroom flow.
        current_surrogates = []
        current_state = {}
        current_bridge_aors = set()
        current_bridge_info = None  # admin-only view of the audio bridge
        for user in conference_info.users:
            user_aor = _aor(getattr(user, 'entity', '') or '')
            user_display = ''
            try:
                if user.display_text and user.display_text.value:
                    user_display = user.display_text.value
            except AttributeError:
                pass
            # Short human-readable identifier used in the per-participant
            # audio-level log line: display name if SIP carried one,
            # otherwise the user part of the AoR (e.g. "ag" from
            # sip:ag@sip2sip.info). Falls back to the full AoR when even
            # the user part is empty, so the log never shows just "".
            user_local = user_aor.split('@', 1)[0] if '@' in user_aor else user_aor
            user_label = user_display or user_local or user_aor
            endpoints = []
            for endpoint in user:
                media_items = []
                for media in endpoint:
                    media_type = getattr(media, 'media_type', None) or getattr(media, 'type', None)
                    media_status = getattr(media, 'status', None)
                    if media_status is not None and hasattr(media_status, 'value'):
                        media_status = media_status.value
                    media_items.append(sylkrtc.VideoroomConferenceMedia(
                        type=str(media_type) if media_type is not None else None,
                        status=str(media_status) if media_status is not None else None,
                    ))
                endpoint_status = getattr(endpoint, 'status', None)
                if endpoint_status is not None and hasattr(endpoint_status, 'value'):
                    endpoint_status = endpoint_status.value
                endpoint_display = getattr(endpoint, 'display_text', None)
                if endpoint_display is not None and hasattr(endpoint_display, 'value'):
                    endpoint_display = endpoint_display.value
                # Sylk-specific extensions on the Endpoint: participant_id
                # (the stable per-session token) and muted (server-side
                # input mute flag, set on every non-bridge endpoint).
                participant_id = Videoroom._extension_value(getattr(endpoint, 'participant_id', None))
                if participant_id:
                    new_labels[participant_id] = user_label
                    # Record pid → user.entity for the SIP-side mute
                    # path. user.entity is the canonical SIP URI as
                    # published by the focus; falling back to user_aor
                    # if the entity slipped through empty.
                    _entity = getattr(user, 'entity', None)
                    if _entity:
                        new_pid_uri_map[participant_id] = str(_entity)
                    elif user_aor:
                        new_pid_uri_map[participant_id] = 'sip:{}'.format(user_aor)
                # Muted state extraction. The diagnostic NOTIFY summary
                # at the top of this function reliably reads muted=True
                # for endpoints the focus has flagged muted, but the
                # earlier `getattr(elem,'value',elem)` + isinstance path
                # we used here ended up serialising muted as null on the
                # WS. Use the same hasattr-then-.value path the summary
                # uses, and tolerate string forms ("true"/"True"/"1")
                # because sipsimple's MutedFlag descriptor has shipped
                # both shapes across versions. Cast the final result to
                # a plain Python bool so BooleanProperty doesn't see a
                # truthy-but-non-bool value and skip emit.
                muted_elem = getattr(endpoint, 'muted', None)
                muted_value = None
                if muted_elem is not None:
                    if hasattr(muted_elem, 'value'):
                        raw = muted_elem.value
                    else:
                        raw = muted_elem
                    if isinstance(raw, bool):
                        muted_value = bool(raw)
                    elif isinstance(raw, str):
                        muted_value = raw.strip().lower() in ('true', '1', 'yes')
                    elif isinstance(raw, int):
                        muted_value = bool(raw)
                self.room.log.debug(
                    'muted-extract endpoint pid={} muted_elem_type={} muted_elem_repr={!r} muted_value={!r}'.format(
                        participant_id, type(muted_elem).__name__, muted_elem, muted_value))
                # SIP User-Agent of this endpoint's client, published by the
                # focus on every non-bridge endpoint (agp-conf:user_agent).
                # Surfaced to the admin UI so each SIP caller shows its client.
                user_agent = Videoroom._extension_value(getattr(endpoint, 'user_agent', None))
                _vce = sylkrtc.VideoroomConferenceEndpoint(
                    uri=str(endpoint.entity) if getattr(endpoint, 'entity', None) else None,
                    display_name=endpoint_display,
                    status=str(endpoint_status) if endpoint_status is not None else None,
                    media=media_items,
                    participant_id=participant_id,
                    muted=muted_value,
                    user_agent=user_agent,
                )
                # Confirm the model round-tripped the value — if the
                # BooleanProperty descriptor refuses to keep True for
                # some reason (e.g. optional=True with a falsey check)
                # we want to see it in the log rather than silently
                # shipping null to the mobile.
                self.room.log.debug('endpoint payload pid={} input_muted={!r} stored_muted={!r} user_agent={!r}'.format(participant_id, muted_value, getattr(_vce, 'muted', '<missing>'), user_agent))
                endpoints.append(_vce)
            participant_aor = _aor(user.entity)
            # Learn whether this User is the audio bridge from the
            # conference-event NOTIFY itself: the focus republishes the
            # bridge's agp-conf extensions (admin_endpoint_url /
            # audio_levels_udp_endpoint) on its User element. The
            # app=sylk-janus-audio-bridge marker is carried in the bridge's
            # SIP Contact (which the conference application consumes to
            # recognise it) and is NOT present on the entity URI we see
            # here, so the URI heuristic alone misses it — the extension
            # presence is the authoritative signal.
            _user_admin_url = Videoroom._extension_value(getattr(user, 'admin_endpoint_url', None))
            _user_admin_token = Videoroom._extension_value(getattr(user, 'admin_endpoint_token', None))
            _user_udp = Videoroom._extension_value(getattr(user, 'audio_levels_udp_endpoint', None))
            _user_is_bridge = bool(_user_admin_url or _user_udp) \
                or _is_bridge(user.entity) \
                or any(_is_bridge(getattr(e, 'uri', None)) for e in endpoints)
            # Classify by participant_id, not AoR. The bridge stays a
            # whole-User decision (its agp-conf extensions live on the User
            # element). For everyone else each endpoint is judged on its own
            # participant_id: an endpoint that matches one of our WebRTC
            # connections' instance-ids (webrtc_by_instance) is that device's
            # own echo in the focus — bound here for per-participant mute
            # routing and kept out of the SIP surrogate list below; any other
            # endpoint is a genuine SIP caller, surfaced as a surrogate keyed
            # by its own participant_id even when it shares this User's AoR
            # with a WebRTC device. `ptype` remains a coarse per-User label
            # used only by the (unsent) payload_participants and the bridge
            # branch; the surrogate decision is made per endpoint.
            if _user_is_bridge:
                ptype = 'bridge'
            elif participant_aor in webrtc_publishers:
                ptype = 'webrtc'
            else:
                ptype = 'sip'
            if not _user_is_bridge:
                for _ep in endpoints:
                    _pid = _ep.participant_id
                    if _pid and _pid in webrtc_by_instance:
                        new_webrtc_pid_map[_pid] = webrtc_by_instance[_pid]
            # Surface the admin endpoint URL + per-room token only on the
            # bridge participant — that's the only User in the NOTIFY that
            # carries the agp-conf:admin_endpoint_* extensions.
            admin_url = None
            admin_token = None
            udp_endpoint = None
            if ptype == 'bridge':
                admin_url = _user_admin_url
                admin_token = _user_admin_token
                udp_endpoint = _user_udp
                # Remember the bridge AoR so the join handler can tag the
                # bridge's Janus publisher as type='bridge' (it can't tell
                # from the publisher URI alone).
                if participant_aor:
                    current_bridge_aors.add(participant_aor)
                # Cache on the Videoroom so the WS request handler for
                # mute can reach the conference admin API on demand
                # (the request handler runs on a different async path
                # than the NOTIFY arrival).
                if admin_url:
                    self.room.admin_endpoint_url = admin_url
                if admin_token:
                    self.room.admin_endpoint_token = admin_token
                if udp_endpoint:
                    # Cache so the destroy path can drop_subscription()
                    # immediately instead of waiting for the focus's
                    # TTL to expire and "?" audio-level lines to leak
                    # past the destroyed videoroom.
                    self.room.audio_levels_udp_endpoint = udp_endpoint
                # Cache the bridge's participant_id so the audio-level
                # periodic log can skip the bridge entry — the bridge's
                # pjmedia in/out is plumbing, not a user-facing source.
                # Pick the first endpoint that carries one; the bridge
                # publishes a stable per-session pid on its endpoint.
                for ep in endpoints:
                    if ep.participant_id:
                        self.room.bridge_participant_id = ep.participant_id
                        # Drop the bridge entry from the label cache too,
                        # so the log never even attempts to render it.
                        new_labels.pop(ep.participant_id, None)
                        break
                # Admin-only view of the bridge for the management UI. Kept
                # OUT of sip_participants (which is replayed to WebRTC
                # clients as publishers) so clients don't render a bridge
                # tile; surfaced separately via room.bridge_info.
                _bridge_pid = next((ep.participant_id for ep in endpoints if ep.participant_id), None)
                current_bridge_info = dict(
                    id=_bridge_pid,
                    uri=str(user.entity) if getattr(user, 'entity', None) else None,
                    display_name=current_display.get(user.entity) or 'Audio bridge',
                    type='bridge',
                )
                # As soon as the bridge tells us where its audio-level UDP
                # server lives, register/refresh our subscription so the
                # remote focus starts streaming levels back. ensure_subscription
                # is idempotent — repeated NOTIFYs just bump the timestamp.
                if udp_endpoint and admin_token:
                    try:
                        from .audio_level_udp import AudioLevelUDPClient
                        AudioLevelUDPClient().ensure_subscription(
                            udp_endpoint, self.room.uri.replace('videoconference', 'conference', 1),
                            admin_token,
                        )
                    except Exception as e:
                        self.room.log.debug('audio-level UDP subscribe failed: %s' % e)
            payload_participants.append(sylkrtc.VideoroomConferenceParticipant(
                type=ptype,
                uri=user.entity,
                display_name=current_display[user.entity],
                endpoints=endpoints,
                admin_endpoint_url=admin_url,
                admin_endpoint_token=admin_token,
                audio_levels_udp_endpoint=udp_endpoint,
            ))
            # Build the native-primitive view of this user for the
            # join-seeding cache and the per-client diff. A SIP caller
            # becomes one surrogate participant per endpoint, whose `id` is
            # the focus's per-session token (the same key the audio-level
            # stream uses, so the client joins on `id`); WebRTC publishers
            # contribute only their muted state (the publisher itself already
            # reached the client via the native videoroom events). The bridge
            # is intentionally skipped here — it arrives as a Janus publisher.
            _surrogate_uri = 'sip:{}'.format(participant_aor)
            _display = current_display.get(user.entity) or ''
            # Build one SIP surrogate per endpoint that is NOT one of our own
            # WebRTC device echoes (those are owned by the native videoroom
            # events and would otherwise be double-shown). This replaces the
            # old whole-User `if ptype == 'sip'` gate, so a genuine SIP caller
            # sharing a WebRTC user's AoR is no longer swallowed. The bridge's
            # own endpoints are skipped entirely.
            if not _user_is_bridge:
                for _ep in endpoints:
                    if not _ep.participant_id:
                        continue
                    if _ep.participant_id in webrtc_by_instance:
                        continue  # our WebRTC device's own echo — skip
                    # Diagnostic for the "phantom SIP join 1s after a WebRTC
                    # client joins" symptom: if this endpoint's AoR belongs to
                    # a WebRTC publisher but its participant_id did NOT match
                    # any of our instance-ids, it's a WebRTC echo leaking back
                    # as a surrogate (the +sip.instance -> participant_id link
                    # failed to resolve). That produces a duplicate of someone
                    # already present, under a different id. Log it loudly with
                    # both sides so the mismatch is obvious in the trace.
                    if participant_aor in webrtc_publishers:
                        self.room.log.warning(
                            'conference-info: endpoint pid={} under WebRTC AoR {} did NOT match any instance-id '
                            '(known instance-ids: {}) — surfacing as SIP surrogate; +sip.instance link likely not resolving'.format(
                                _ep.participant_id, participant_aor, sorted(webrtc_by_instance) or '-'))
                    _sp = dict(
                        id=_ep.participant_id,
                        uri=_surrogate_uri,
                        display_name=_display,
                        type='sip',
                    )
                    if _ep.muted is not None:
                        _sp['muted'] = _ep.muted
                    # Coerce to a plain string — the agp-conf:user_agent
                    # extension accessor may hand back an XML element rather
                    # than a str, which wouldn't survive JSON serialisation
                    # in the admin participants endpoint.
                    _ua = getattr(_ep, 'user_agent', None)
                    if _ua:
                        _sp['user_agent'] = str(_ua).strip()
                    current_surrogates.append(_sp)
                    current_state[_ep.participant_id] = dict(
                        target_id=_ep.participant_id,
                        type='sip',
                        muted=_ep.muted,
                        publisher=_sp,
                    )
        for account_id, session in webrtc_publishers.items():
            if account_id in sip_aor_map:
                continue
            payload_participants.append(sylkrtc.VideoroomConferenceParticipant(
                type='webrtc',
                uri='sip:{}'.format(account_id),
                display_name=session.account.display_name,
                endpoints=[],
            ))
        # Replace the room's label cache wholesale. participant_ids
        # that vanish from the NOTIFY drop out, fresh ones get the
        # current label. Used by the audio-level periodic log.
        self.room.participant_labels = new_labels
        # Refresh the participant_id → WebRTC session map for this room
        # using the same wholesale-replace approach. Consumed by
        # _RH_videoroom_mute_participant to decide whether a mute target
        # is a local WebRTC peer (dispatched as a mute-request WS event)
        # or a SIP-only participant behind the bridge (proxied as a
        # REFER ;method=MUTE / UNMUTE to the conference focus).
        self.room.webrtc_participants_by_pid = new_webrtc_pid_map
        # And the pid → URI map used to build the Refer-To URI on the
        # SIP-side branch of the same handler.
        self.room.participant_uris_by_pid = new_pid_uri_map
        # Auto-mute on join is disabled by request: new SIP arrivals are no
        # longer muted automatically when they join the conference. The
        # _auto_mute_new_sip_participants helper and room.auto_muted_pids remain
        # in place but are intentionally not invoked, so the only muting that
        # happens is explicit (a WebRTC client muting a participant via the
        # mute-participant request).
        # Conference duration is no longer carried on these per-participant
        # deltas — the client seeds its local timer from the duration on the
        # VideoroomSessionAcceptedEvent at join (computed locally from the
        # videoroom's own start_time anchor, independent of the SIP focus's
        # `agp-conf:duration`) and counts up from there.
        # Publish the SIP-side view onto the room so a WebRTC client that
        # joins next can be seeded with the current SIP callers (see
        # _EH_janus_videoroom_joined). Shared, last-writer-wins cache — every
        # chat handler in the room recomputes the same view from the same
        # NOTIFY.
        self.room.sip_participants = current_surrogates
        self.room.bridge_aors = current_bridge_aors
        # Wholesale-replace the admin bridge view (None when no bridge user
        # is present in this NOTIFY, so a departed bridge drops out).
        self.room.bridge_info = current_bridge_info

        # Diff the freshly built snapshot against what this handler last
        # forwarded to its client and emit only the deltas, reusing the
        # native publisher primitives. SIP surrogates produce
        # publishers-joined / publishers-left; a muted change on any
        # participant (SIP surrogate or WebRTC publisher) produces a
        # publisher-updated. WebRTC join/leave is NOT emitted here — that is
        # owned by the native videoroom publisher events. Because a freshly
        # joined client already received the current SIP callers via the
        # initial-publishers event, the client treats publishers-joined as
        # an upsert (keyed by participant_id) so the first NOTIFY after join
        # is harmless if it re-announces them.
        previous_state = self._participant_state
        joined_publishers = []
        left_ids = []
        updated = []  # list of (target_id, muted)
        for key, cur in current_state.items():
            old = previous_state.get(key)
            if old is None:
                if cur['type'] == 'sip' and cur['publisher'] is not None:
                    joined_publishers.append(cur['publisher'])
            elif cur['muted'] != old['muted']:
                updated.append((cur['target_id'], cur['muted']))
        for key, old in previous_state.items():
            if key not in current_state and old['type'] == 'sip':
                left_ids.append(old['target_id'])
        self._participant_state = current_state

        # Operator-visible log of the SIP participant deltas this NOTIFY
        # produced for this client, plus the current SIP roster snapshot so
        # it's easy to confirm the bridge is classified as 'bridge' (and
        # therefore excluded from the surrogate list) rather than leaking
        # through as a 'sip' participant.
        if joined_publishers or left_ids or updated:
            _joined_desc = ', '.join('{}({})'.format(p.get('uri'), p.get('id')) for p in joined_publishers) or '-'
            _updated_desc = ', '.join('{}={}'.format(tid, 'muted' if m else 'unmuted') for tid, m in updated) or '-'
            self.room.log.info(
                'SIP participant deltas for {account}: joined=[{j}] left={l} muted-changed=[{u}]'.format(
                    account=self.account.id if self.account else '?',
                    j=_joined_desc, l=left_ids or '-', u=_updated_desc))
            self.room.log.info(
                'SIP roster now: {n} caller(s) [{roster}] bridge_aors={bridges}'.format(
                    n=len(current_surrogates),
                    roster=', '.join('{}({})'.format(s.get('uri'), s.get('id')) for s in current_surrogates) or '-',
                    bridges=', '.join(sorted(current_bridge_aors)) or '-'))

        owner = self.sylk_session.owner
        session_id = self.sylk_session.id
        try:
            if joined_publishers:
                owner.send(sylkrtc.VideoroomPublishersJoinedEvent(
                    session=session_id, publishers=joined_publishers))
            if left_ids:
                owner.send(sylkrtc.VideoroomPublishersLeftEvent(
                    session=session_id, publishers=left_ids))
            for target_id, muted in updated:
                owner.send(sylkrtc.VideoroomPublisherUpdatedEvent(
                    session=session_id, publisher=target_id, muted=muted))
        except Exception as e:
            self.room.log.warning('failed to forward SIP participant deltas: {}'.format(e))

    def _NH_ChatStreamGotMessage(self, notification):
        self.chat_stream.msrp_session.send_report(notification.data.chunk, 200, 'OK')
        notification.center.post_notification('ChatSessionGotMessage', sender=self, data=notification.data)

    def _NH_ChatStreamGotComposingIndication(self, notification):
        notification.center.post_notification('ChatSessionGotComposingIndication', sender=self, data=notification.data)

    def _NH_ChatStreamDidSendMessage(self, notification):
        notification.center.post_notification('ChatSessionDidSendMessage', sender=self, data=notification.data)

    def _NH_ChatStreamDidDeliverMessage(self, notification):
        notification.center.post_notification('ChatSessionDidDeliverMessage', sender=self, data=notification.data)

    def _NH_ChatStreamDidNotDeliverMessage(self, notification):
        notification.center.post_notification('ChatSessionDidNotDeliverMessage', sender=self, data=notification.data)
