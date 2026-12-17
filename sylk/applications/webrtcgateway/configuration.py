
import os
import re

from application.configuration import ConfigFile, ConfigSection, ConfigSetting
from application.configuration.datatypes import (HostnameList, NetworkAddress,
                                                 StringList)

from sylk.configuration import ServerConfig, rename_settings
from sylk.configuration.datatypes import (URL, Path, SIPProxyAddress,
                                          TrustedPeerList, VideoBitrate,
                                          VideoCodec)
from sylk.resources import VarResources

__all__ = 'GeneralConfig', 'JanusConfig', 'AccountStorageConfig', 'CallLinksConfig', 'get_room_config', 'ExternalAuthConfig', 'get_auth_config', 'CassandraConfig'


# Datatypes

class AccessPolicyValue(str):
    allowed_values = ('allow,deny', 'deny,allow')

    def __new__(cls, value):
        value = re.sub('\s', '', value)
        if value not in cls.allowed_values:
            raise ValueError('invalid value, allowed values are: %s' % ' | '.join(cls.allowed_values))
        return str.__new__(cls, value)


class H264Profile(str):
    """An H.264 profile-level-id (6 hex digits, e.g. 42e01f), or empty for none."""

    def __new__(cls, value):
        value = str(value).strip().lower()
        if value in ('', 'none'):
            return str.__new__(cls, '')
        if not re.match(r'^[0-9a-f]{6}$', value):
            raise ValueError('illegal H.264 profile-level-id: %s, must be 6 hex digits (e.g. 42e01f)' % value)
        return str.__new__(cls, value)


class Domain(str):
    domain_re = re.compile(r"^[a-zA-Z0-9\-_]+(\.[a-zA-Z0-9\-_]+)*$")

    def __new__(cls, value):
        value = str(value)
        if not cls.domain_re.match(value):
            raise ValueError("illegal domain: %s" % value)
        return str.__new__(cls, value)


class SIPAddress(str):
    def __new__(cls, address):
        address = str(address)
        address = address.replace('@', '%40', address.count('@')-1)
        try:
            username, domain = address.split('@')
            Domain(domain)
        except ValueError:
            raise ValueError("illegal SIP address: %s, must be in user@domain format" % address)
        return str.__new__(cls, address)


class PolicyItem(object):
    def __new__(cls, item):
        lowercase_item = item.lower()
        if lowercase_item in ('none', ''):
            return 'none'
        elif lowercase_item in ('any', 'all', '*'):
            return 'all'
        elif '@' in item:
            return SIPAddress(item)
        else:
            return Domain(item)


class PolicySettingValue(object):
    def __init__(self, value):
        if isinstance(value, (tuple, list)):
            items = [str(x) for x in value]
        elif isinstance(value, str):
            items = re.split(r'\s*,\s*', value)
        else:
            raise TypeError("value must be a string, list or tuple")
        self.items = {PolicyItem(item) for item in items}
        self.items.discard('none')

    def __repr__(self):
        return '{0.__class__.__name__}({1})'.format(self, sorted(self.items))

    def match(self, uri):
        if 'all' in self.items:
            return True
        elif not self.items:
            return False
        uri = re.sub('^(sip:|sips:)', '', str(uri))
        domain = uri.split('@')[-1]
        return uri in self.items or domain in self.items


class ManagementInterfaceAddress(NetworkAddress):
    default_port = 20888


# Special keyword for http(s)_management_interface: instead of starting a
# standalone listener, mount the admin/management API on the main SylkServer
# web server (the [WebServer] section of config.ini) under
# /webrtcgateway/admin. The main server determines the scheme: HTTPS when a
# certificate is configured there, plain HTTP otherwise.
BUILTIN_WEBSERVER = 'builtin_webserver'


class ManagementInterfaceSetting(object):
    """Parse a host[:port] network address or the keyword 'builtin_webserver'."""

    def __new__(cls, value):
        if isinstance(value, str) and value.strip().lower() == BUILTIN_WEBSERVER:
            return BUILTIN_WEBSERVER
        return ManagementInterfaceAddress(value)


class EventsListenAddress(tuple):
    """host:port, or a port alone (on 127.0.0.1); empty, none or off disables."""
    default_host = '127.0.0.1'
    default_port = 9809

    def __new__(cls, value):
        if value is None:
            return None
        if isinstance(value, tuple):
            host, port = value
        else:
            value = value.strip()
            if value.lower() in ('', 'none', 'off', 'no', 'false'):
                return None
            host, sep, port = value.rpartition(':')
            if not sep:
                host, port = (cls.default_host, value) if value.isdigit() else (value, cls.default_port)
            host = host.strip('[]') or cls.default_host
        port = int(port)
        if not 0 < port < 65536:
            raise ValueError('invalid port: %d' % port)
        return tuple.__new__(cls, (host, port))


class AuthType(str):
    allowed_values = ('SIP', 'IMAP')

    def __new__(cls, value):
        value = re.sub('\s', '', value)
        if value not in cls.allowed_values:
            raise ValueError('invalid value, allowed values are: %s' % ' | '.join(cls.allowed_values))
        return str.__new__(cls, value)


class SIPBackendName(str):
    # Keep in sync with sip_backends.backend_names (not imported here, to keep
    # the configuration module free of the backend dependencies)
    allowed_values = ('janus', 'sipsimple')

    def __new__(cls, value):
        value = value.strip().lower()
        if value not in cls.allowed_values:
            raise ValueError('invalid value, allowed values are: %s' % ' | '.join(cls.allowed_values))
        return str.__new__(cls, value)


class SIPBackendMap(object):
    """
    Comma separated list of account_or_domain:backend items, for example
    'alice@example.com:sipsimple, test.example.com:sipsimple'. An account
    (user@domain) entry takes precedence over the entry for its domain.
    """

    def __init__(self, value):
        self.accounts = {}
        self.domains = {}
        for item in (item.strip() for item in (value or '').split(',')):
            if not item:
                continue
            target, sep, backend = item.rpartition(':')
            target = target.strip().lower()
            if not sep or not target:
                raise ValueError('invalid item %r, expected account_or_domain:backend' % item)
            backend = SIPBackendName(backend)
            if '@' in target:
                self.accounts[target] = backend
            else:
                self.domains[target] = backend

    def lookup(self, account):
        """Return the backend configured for account (user@domain), or None"""
        account = account.lower()
        try:
            return self.accounts[account]
        except KeyError:
            return self.domains.get(account.partition('@')[2])

    def __bool__(self):
        return bool(self.accounts or self.domains)

    def __repr__(self):
        items = ['%s:%s' % item for item in sorted(self.accounts.items())] + ['%s:%s' % item for item in sorted(self.domains.items())]
        return '%s(%r)' % (self.__class__.__name__, ', '.join(items))


class SIPAddressList(object):
    """A list of SIP uris separated by commas"""

    def __new__(cls, value):
        if isinstance(value, (tuple, list)):
            return [SIPAddress(x) for x in value]
        elif isinstance(value, str):
            if value.lower() in ('none', ''):
                return []
            items = re.split(r'\s*,\s*', value)
            items = {SIPAddress(item) for item in items}
            return items
        else:
            raise TypeError('value must be a string, list or tuple')


# Configuration objects

class ApplicationConfig(ConfigSection):
    __cfgfile__ = 'webrtcgateway.ini'
    __section__ = 'General'

    application_dir = ConfigSetting(type=Path, value=Path(VarResources.get('lib/sylkserver/webrtcgateway')))


class GeneralConfig(ConfigSection):
    __cfgfile__ = 'webrtcgateway.ini'
    __section__ = 'General'

    web_origins = ConfigSetting(type=StringList, value=['*'])
    sip_domains = ConfigSetting(type=StringList, value=['*'])
    outbound_sip_proxy = ConfigSetting(type=SIPProxyAddress, value=None)
    log_webrtc_client_api = False
    log_webrtc_client_api_ping = False  # include the ping requests and their acks in the client API log
    # Log categories, can be changed without a restart. A disabled category
    # logs nothing; messaging, addressbook and file transfers log to their own
    # file, connections to the main log.
    log_messaging = False
    log_addressbook = False
    log_file_transfers = False
    log_connections = True
    messaging_log = ConfigSetting(type=Path, value=Path(os.path.join(ServerConfig.log_dir.normalized, 'webrtc', 'messaging.log')))
    addressbook_log = ConfigSetting(type=Path, value=Path(os.path.join(ServerConfig.log_dir.normalized, 'webrtc', 'addressbook.log')))
    file_transfers_log = ConfigSetting(type=Path, value=Path(os.path.join(ServerConfig.log_dir.normalized, 'webrtc', 'file_transfers.log')))
    websocket_ping_interval = 120
    application_dir = ApplicationConfig.application_dir
    recording_dir = ConfigSetting(type=Path, value=Path(os.path.join(ServerConfig.spool_dir.normalized, 'videoconference', 'recordings')))
    filesharing_dir = ConfigSetting(type=Path, value=Path(os.path.join(ServerConfig.spool_dir.normalized, 'videoconference', 'files')))
    file_transfer_dir = ConfigSetting(type=Path, value=Path(os.path.join(ApplicationConfig.application_dir.normalized, 'file_transfers')))
    http_management_interface = ConfigSetting(type=ManagementInterfaceSetting, value=ManagementInterfaceAddress('127.0.0.1'))
    http_management_auth_secret = ConfigSetting(type=str, value=None)
    # Credentials for the browser-based admin UI served at / on the
    # management interface. When both are set, the UI login form accepts
    # them and issues a session cookie; that cookie also authorises the
    # /rooms* JSON endpoints. Leave unset to disable UI login. The
    # shared-secret header auth (http_management_auth_secret) is
    # unaffected and keeps working for tooling like sip-janus-bridge.
    http_management_admin_username = ConfigSetting(type=str, value=None)
    http_management_admin_password = ConfigSetting(type=str, value=None)
    # The admin/management interface runs TWO independent listeners:
    #
    #   * http_management_interface  — always plain HTTP. Used by internal
    #     tooling (sip-janus-bridge, the audio bridge's /rooms/events SSE
    #     subscription, etc.) that talk to the gateway over a trusted
    #     network. Keep this bound to an internal/private address.
    #
    #   * https_management_interface — optional HTTPS, for reaching the
    #     browser admin UI over the internet. Uses the same certificate as
    #     the main web/WebSocket server (WebServerConfig.certificate /
    #     certificate_chain). Unset (None) disables the HTTPS listener.
    #
    # Both serve the same routes; pick a different port for the HTTPS one.
    #
    # Either setting also accepts the keyword 'builtin_webserver': no
    # standalone listener is started for it; instead the admin API is
    # mounted on the main SylkServer web server ([WebServer] in config.ini)
    # under /webrtcgateway/admin. The main server's TLS configuration
    # decides the scheme, so setting the keyword on both is equivalent to
    # setting it on one. Because the main web server is typically public,
    # the mount is refused unless authentication is configured
    # (http_management_auth_secret and/or admin username+password).
    https_management_interface = ConfigSetting(type=ManagementInterfaceSetting, value=None)
    # UDP listener for real-time audio-level updates pushed by a remote
    # conference focus (see sylk.applications.conference.audio_level_udp).
    # host:port; set to empty to disable. Pairs with the conference's
    # audio_level_udp_targets setting. Server-to-server only.
    audio_level_udp_listen = ConfigSetting(type=ManagementInterfaceAddress,
                                           value=ManagementInterfaceAddress('0.0.0.0:11000'))
    # Shared secret expected on inbound UDP datagrams. Defaults to
    # http_management_auth_secret. Datagrams that don't carry a matching
    # token are dropped silently (UDP, anyone could spoof — packets must
    # be authenticated even on a "trusted" network).
    audio_level_udp_token = ConfigSetting(type=str, value=None)
    # How often (seconds) the gateway emits a per-room summary log line
    # mirroring the conference focus's audio-levels log. Aggregates the
    # 4Hz UDP stream into one log line per room per period (avg/peak
    # per participant). Set to 0 to disable. Default 5s — same cadence
    # the conference uses for its own audio_level_log_period.
    audio_level_log_period = 5
    sylk_push_url = ConfigSetting(type=str, value=None)

    # Push proxy: mirrors the push server's /v2/tokens/<account>/push API on
    # the main web server under /webrtcgateway/push and relays to the push
    # server named by sylk_push_url. See push_proxy.py.
    sylk_push_proxy = False
    sylk_push_proxy_secret = ConfigSetting(type=str, value=None)
    # Source address ACL, same syntax as [SIP] trusted_peers including the
    # 'thor_network' keyword. Required unless sylk_push_proxy_secret is set.
    sylk_push_proxy_allowed_ips = ConfigSetting(type=TrustedPeerList, value=TrustedPeerList('none'))
    sylk_push_proxy_timeout = 10
    xcap_url = ConfigSetting(type=URL, value='')
    local_sip_messages = False
    # The domain of this server's own SIP conferences. In a call to a room there,
    # the sender of a message is the participant the room names (see
    # ConnectionHandler._in_call_sender). conference.<domain of the account>
    # is always taken as one.
    videoconference_domain = ConfigSetting(type=Domain, value=None)
    filetransfer_expire_days = 15
    # With SIP Thor, a file transfer stored on another node is fetched from it
    # over https://<node ip>:<[WebServer] local_port>. When enabled, the
    # certificate of that node is verified against [WebServer] hostname with
    # the system trust store (see file_proxy.py).
    filetransfer_proxy_verify_tls = False
    # The sylk-qos-server of this node (its localhost listener). When set, the
    # QoS summary of an answered call is added to its call detail record.
    qos_server_url = ConfigSetting(type=str, value=None)     # e.g. http://127.0.0.1:9811
    qos_server_token = ConfigSetting(type=str, value=None)   # its auth_token, when it has one
    # SIP signalling backend for the accounts of WebRTC clients: 'janus' (the
    # Janus SIP plugin) or 'sipsimple' (SylkServer's own SIP stack, with Janus
    # NoSIP for the media). sip_backend_accounts selects a different backend
    # for some accounts or domains (account_or_domain:backend, ...). With
    # sip_backend_override enabled, clients may also pick one per account in
    # account-add, which takes precedence over both.
    sip_backend = ConfigSetting(type=SIPBackendName, value=SIPBackendName('sipsimple'))
    sip_backend_accounts = ConfigSetting(type=SIPBackendMap, value=SIPBackendMap(''))
    sip_backend_override = False


class JanusConfig(ConfigSection):
    __cfgfile__ = 'webrtcgateway.ini'
    __section__ = 'Janus'

    api_url = 'ws://127.0.0.1:8188'
    api_secret = '0745f2f74f34451c89343afcdcae5809'
    log_janus_api = False
    max_bitrate = ConfigSetting(type=VideoBitrate, value=VideoBitrate(2016000))  # ~2 MBits/s
    video_codec = ConfigSetting(type=VideoCodec, value=VideoCodec('vp9'))
    # The H.264 profile all publishers of an h264 room must use. Without it Janus keeps each
    # publisher's first H.264 entry: Chrome's is Baseline (42001f), which libwebrtc's ObjC
    # decoder factory (Blink) does not take, macOS libwebrtc's is Constrained High (640c1f).
    # Constrained Baseline level 3.1 is what every client offers.
    h264_profile = ConfigSetting(type=H264Profile, value=H264Profile('42e01f'))
    decline_code = 486
    # Loopback HTTP listener for the Janus sample event handler (sampleevh):
    # the media statistics of the calls in progress are kept in memory (see
    # janus_events.py). The port the sample event handler posts to by default,
    # where sylk-qos-server listened before; none disables it.
    events_listen = ConfigSetting(type=EventsListenAddress, value=EventsListenAddress('127.0.0.1:9809'))
    # Pass the events on to [General] qos_server_url (its /janus-events), which
    # starts and stops its captures from them.
    forward_events = True


rename_settings(GeneralConfig, {'log_webrtc_client_api': 'trace_client'})
rename_settings(JanusConfig, {'log_janus_api': 'trace_janus'})


class CassandraConfig(ConfigSection):
    __cfgfile__ = 'webrtcgateway.ini'
    __section__ = 'Cassandra'

    cluster_contact_points = ConfigSetting(type=HostnameList, value=None)
    keyspace = ConfigSetting(type=str, value='')
    push_tokens_table = ConfigSetting(type=str, value='')


class FileStorageConfig(ConfigSection):
    __cfgfile__ = 'webrtcgateway.ini'
    __section__ = 'FileStorage'

    storage_dir = ConfigSetting(type=Path, value=Path(os.path.join(GeneralConfig.application_dir.normalized, 'storage')))


class AccountStorageConfig(ConfigSection):
    __cfgfile__ = 'webrtcgateway.ini'
    __section__ = 'AccountStorage'

    enabled = True
    storage_dir = ConfigSetting(type=Path, value=Path(os.path.join(GeneralConfig.application_dir.normalized, 'account_storage')))
    max_object_size = 262144
    max_account_size = 20971520
    max_objects = 10000


class CallLinksConfig(ConfigSection):
    __cfgfile__ = 'webrtcgateway.ini'
    __section__ = 'CallLinks'

    enabled = True
    storage_dir = ConfigSetting(type=Path, value=Path(os.path.join(GeneralConfig.application_dir.normalized, 'call_links')))
    max_links = 100
    max_lifetime = 365          # days
    retention = 7               # days an expired link stays listed
    public_url = ConfigSetting(type=str, value=None)    # web address the links start with, for a page opened without one


class RoomConfig(ConfigSection):
    __cfgfile__ = 'webrtcgateway.ini'

    record = False
    access_policy = ConfigSetting(type=AccessPolicyValue, value=AccessPolicyValue('allow, deny'))
    allow = ConfigSetting(type=PolicySettingValue, value=PolicySettingValue('all'))
    deny = ConfigSetting(type=PolicySettingValue, value=PolicySettingValue('none'))
    max_bitrate = ConfigSetting(type=VideoBitrate, value=JanusConfig.max_bitrate)
    video_codec = ConfigSetting(type=VideoCodec, value=JanusConfig.video_codec)
    h264_profile = ConfigSetting(type=H264Profile, value=JanusConfig.h264_profile)
    video_disabled = False
    invite_participants = ConfigSetting(type=SIPAddressList, value=[])
    persistent = False
    stereo = False      # stereo audio whoever makes the room (else: when its creator offers stereo Opus)


class VideoroomConfiguration(object):
    video_codec = 'vp9'
    h264_profile = '42e01f'
    max_bitrate = 2016000
    record = False
    recording_dir = None
    filesharing_dir = None
    # Janus videoroom audio-level detection. With these enabled Janus
    # inspects the RTP audio-level extension and emits talking /
    # stopped-talking events (carrying audio-level-dBov-avg) per
    # publisher, which the gateway surfaces as per-WebRTC-participant
    # speaker activity in the admin UI. Independent of the SIP conference
    # focus's UDP level feed, so it also works for pure-WebRTC rooms.
    #   audio_active_packets: packets averaged before deciding (Janus default 100)
    #   audio_level_average:  avg level threshold 0..127, 127=silence (Janus default 25)
    audiolevel_ext = True
    audiolevel_event = True
    audio_active_packets = 100
    audio_level_average = 25

    def __init__(self, data):
        self.__dict__.update(data)

    @property
    def janus_data(self):
        data = dict(videocodec=self.video_codec, bitrate=self.max_bitrate, record=self.record, rec_dir=self.recording_dir,
                    audiolevel_ext=self.audiolevel_ext, audiolevel_event=self.audiolevel_event,
                    audio_active_packets=self.audio_active_packets, audio_level_average=self.audio_level_average)
        if 'h264' in str(self.video_codec).split(',') and self.h264_profile:
            data['h264_profile'] = str(self.h264_profile)
        return data


def get_room_config(room):
    config_file = ConfigFile(RoomConfig.__cfgfile__)
    section = config_file.get_section(room)
    if section is not None:
        RoomConfig.read(section=room)
        config = VideoroomConfiguration(dict(RoomConfig))
        RoomConfig.reset()
    else:
        config = VideoroomConfiguration(dict(RoomConfig))  # use room defaults
    config.recording_dir = os.path.join(GeneralConfig.recording_dir, room)
    config.filesharing_dir = os.path.join(GeneralConfig.filesharing_dir, room)
    return config


class ExternalAuthConfig(ConfigSection):
    __cfgfile__ = 'auth.ini'
    __section__ = 'ExternalAuth'

    enable = False
    # this can't be per-server due to limitations in imaplib
    imap_ca_cert_file = ConfigSetting(type=str, value='/etc/ssl/certs/ca-certificates.crt')


class AuthConfig(ConfigSection):
    __cfgfile__ = 'auth.ini'

    auth_type = ConfigSetting(type=AuthType, value=AuthType('SIP'))
    imap_server = ConfigSetting(type=str, value='')


class AuthConfiguration(object):
    auth_type = AuthType('SIP')

    def __init__(self, data):
        self.__dict__.update(data)


def get_auth_config(domain):
    config_file = ConfigFile(AuthConfig.__cfgfile__)
    section = config_file.get_section(domain)
    if section is not None:
        AuthConfig.read(section=domain)
        config = AuthConfiguration(dict(AuthConfig))
        AuthConfig.reset()
    else:
        config = AuthConfiguration(dict(AuthConfig))  # use auth defaults
    return config
