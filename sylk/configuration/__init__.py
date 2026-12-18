
from application.configuration import ConfigFile, ConfigSection, ConfigSetting
from application.configuration.datatypes import NetworkRangeList, StringList
from application.system import host
from sipsimple.configuration.datatypes import NonNegativeInteger, SampleRate, SIPTransport

from sylk.configuration.datatypes import (AudioCodecs, IPAddress, LogLevel,
                                          Path, Port, PortRange,
                                          SIPProxyAddress, SRTPEncryption,
                                          TrustedPeerList)
from sylk.resources import Resources, VarResources
from sylk.tls import Certificate, PrivateKey


class ServerConfig(ConfigSection):
    __cfgfile__ = 'config.ini'
    __section__ = 'Server'

    ca_file = ConfigSetting(type=Path, value=Path(Resources.get('tls/ca.crt')))
    certificate = ConfigSetting(type=Path, value=Path(Resources.get('tls/default.crt')))
    certificate_letsencrypt_dir = ConfigSetting(type=Path, value=None)
    verify_server = False
    enable_bonjour = False
    default_application = 'conference'
    application_map = ConfigSetting(type=StringList, value=['echo:echo'])
    # Map MESSAGE Content-Type to an application, used as a fallback when the
    # Request-URI did not match anything in application_map. Format:
    # application_map_by_content_type = application/sylk-api-token:webrtcgateway
    application_map_by_content_type = ConfigSetting(type=StringList, value='')
    disabled_applications = ConfigSetting(type=StringList, value='')
    extra_applications_dir = ConfigSetting(type=Path, value=None)
    log_dir = ConfigSetting(type=Path, value=Path(VarResources.get('log/sylkserver')))
    log_dns = False
    log_sip = False
    log_msrp = False
    log_core = False
    log_notifications = False
    log_level = ConfigSetting(type=LogLevel, value=LogLevel('info'))
    spool_dir = ConfigSetting(type=Path, value=Path(VarResources.get('spool/sylkserver')))
    # Runtime (non-persistent) state directory, e.g. blacklist.txt.
    runtime_dir = ConfigSetting(type=Path, value=Path(VarResources.get('run/sylkserver')))


# Renamed settings: the old name is still honoured when the new one is not set
RENAMED_SETTINGS = {}  # (config file, section, new name) -> old name


def rename_settings(section, renames):
    """Read the old names (renames maps new name -> old name) of settings of
    a ConfigSection that are not set under their new name, and remember them
    for the ConfigWatcher."""
    config = ConfigFile(section.__cfgfile__)
    for name, old_name in renames.items():
        RENAMED_SETTINGS[(section.__cfgfile__, section.__section__, name)] = old_name
        if config.get_setting(section.__section__, name, default=None) is None:
            value = config.get_setting(section.__section__, old_name, default=None)
            if value is not None:
                setattr(section, name, value)


rename_settings(ServerConfig, {
    'log_dir': 'trace_dir',
    'log_dns': 'trace_dns',
    'log_sip': 'trace_sip',
    'log_msrp': 'trace_msrp',
    'log_core': 'trace_core',
    'log_notifications': 'trace_notifications',
})


class SIPConfig(ConfigSection):
    __cfgfile__ = 'config.ini'
    __section__ = 'SIP'

    local_ip = ConfigSetting(type=IPAddress, value=IPAddress(host.default_ip))
    local_udp_port = ConfigSetting(type=Port, value=5060)
    local_tcp_port = ConfigSetting(type=Port, value=5060)
    local_tls_port = ConfigSetting(type=Port, value=5061)
    advertised_ip = ConfigSetting(type=IPAddress, value=None)
    outbound_proxy = ConfigSetting(type=SIPProxyAddress, value=None)
    # [SIP] trusted_peers: an ACL of source IP ranges allowed to send SIP
    # requests to the server. Same syntax as a network range list (comma
    # separated IPs/CIDRs plus 'any'/'none') with one extra keyword:
    # 'thor_network', which trusts the live members of the Thor network
    # (only meaningful when Thor is enabled). The keyword can be combined
    # with explicit ranges, e.g. 'thor_network, 10.0.0.0/8'.
    trusted_peers = ConfigSetting(type=TrustedPeerList, value=TrustedPeerList('any'))
    enable_ice = False

    # DoS / call-flood mitigation. These limits cap the number of
    # concurrent SIP calls (INVITE sessions) the server will carry. A new
    # INVITE that would breach a limit is rejected with 603. A value of 0
    # disables that particular limit.
    #
    #   maximum_call_count          - total active calls across the server
    #   maximum_call_count_per_ip   - active calls allowed from one source IP
    #   maximum_call_count_exclude_ips
    #                               - source networks exempt from BOTH limits
    #                                 above (never rejected, never counted).
    #                                 Same ACL syntax as trusted_peers; the
    #                                 keywords 'any' and 'none' are accepted.
    #                                 Defaults to 'none' (no exemptions).
    maximum_call_count = ConfigSetting(type=NonNegativeInteger, value=200)
    maximum_call_count_per_ip = ConfigSetting(type=NonNegativeInteger, value=10)
    maximum_call_count_exclude_ips = ConfigSetting(type=NetworkRangeList, value=NetworkRangeList('none'))

    # Per-IP blacklisting of untrusted sources. A source IP that reaches
    # blacklist_threshold requests rejected by the trusted-peer ACL within
    # blacklist_window seconds is blacklisted; further requests from it are
    # refused 403 without logging. Default 1: a single request from outside
    # trusted_peers is an attack. Trusted peers are never counted. 0 disables.
    blacklist_threshold = ConfigSetting(type=NonNegativeInteger, value=1)
    blacklist_window = ConfigSetting(type=NonNegativeInteger, value=60)


class MSRPConfig(ConfigSection):
    __cfgfile__ = 'config.ini'
    __section__ = 'MSRP'

    use_tls = True
    # The hostname advertised in the MSRP URIs put in the SDP, so that clients
    # can match it against the TLS certificate. When not set, the fully
    # qualified hostname of the system is used.
    msrp_hostname = ConfigSetting(type=str, value=None)
    # The TCP port where the MSRP connections of all incoming sessions are taken (one listening
    # socket, each connection given to its session by the To-Path of its first chunk; 2855 is the
    # MSRP relay's). 0: a port the system gives for each session, which cannot be reached behind
    # NAT or port forwarding.
    port = ConfigSetting(type=Port, value=2856)


class RTPConfig(ConfigSection):
    __cfgfile__ = 'config.ini'
    __section__ = 'RTP'

    audio_codecs = ConfigSetting(type=AudioCodecs, value=['G722', 'opus', 'PCMA', 'PCMU'])
    port_range = ConfigSetting(type=PortRange, value=PortRange('50000:50500'))
    srtp_encryption = ConfigSetting(type=SRTPEncryption, value='sdes')
    timeout = ConfigSetting(type=NonNegativeInteger, value=30)
    sample_rate = ConfigSetting(type=SampleRate, value=16000)
    # Number of audio mixers to run. Each AudioMixer drives its own pjmedia
    # clock thread (with the GIL released), so N mixers spread the media work
    # (mixing + codec) across N CPU cores within this single process.
    #   1 = original behaviour (one mixer, one core)
    #   0 = auto (one mixer per CPU core)
    # Calls and conference rooms are distributed across the pool; a single
    # conference room always stays on one mixer (its participants must share
    # mixer slots to hear each other).
    mixer_pool_size = ConfigSetting(type=NonNegativeInteger, value=1)


class WebServerConfig(ConfigSection):
    __cfgfile__ = 'config.ini'
    __section__ = 'WebServer'

    local_ip = ConfigSetting(type=IPAddress, value=IPAddress(host.default_ip))
    local_port = ConfigSetting(type=Port, value=10888)
    public_port = ConfigSetting(type=Port, value=None)
    hostname = ''
    certificate = ConfigSetting(type=Path, value=None)
    certificate_chain = ConfigSetting(type=Path, value=None)
    certificate_letsencrypt_dir = ConfigSetting(type=Path, value=None)
    log_dir = ConfigSetting(type=Path, value=Path(VarResources.get('log/sylkserver')))


class ThorNodeConfig(ConfigSection):
    __cfgfile__ = 'config.ini'
    __section__ = 'ThorNetwork'

    enabled = False
    domain = "sipthor.net"
    multiply = 1000
    certificate = ConfigSetting(type=Certificate, value=None)
    private_key = ConfigSetting(type=PrivateKey, value=None)
    ca = ConfigSetting(type=Certificate, value=None)
    # Used when looking up the SIP proxy for a user in the Thor network.
    # If enabled, the configured outbound proxy setting is bypassed and the
    # proxy is found per-user by looking up the responsible Thor node,
    # reached using the port and transport (tcp or tls) below
    outbound_proxy_enabled = False
    outbound_proxy_port = ConfigSetting(type=Port, value=5060)
    outbound_proxy_transport = ConfigSetting(type=SIPTransport, value='tcp')
