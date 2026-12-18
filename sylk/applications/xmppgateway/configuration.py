
from application.system import host
from application.configuration import ConfigSection, ConfigSetting
from application.configuration.datatypes import StringList
from sipsimple.configuration.datatypes import NonNegativeInteger
from sylk.configuration import rename_settings
from sylk.configuration.datatypes import IPAddress, Port, Path


class XMPPGatewayConfig(ConfigSection):
    __cfgfile__ = 'xmppgateway.ini'
    __section__ = 'general'

    local_ip = ConfigSetting(type=IPAddress, value=IPAddress(host.default_ip))
    local_port = ConfigSetting(type=Port, value=5269)
    log_xmpp = False
    log_presence = False
    log_messages = False
    log_iscomposing = False
    transport = ConfigSetting(type=str, value='tls')
    ca_file = ConfigSetting(type=Path, value=Path('/etc/sylkserver/tls/ca.crt'))
    certificate = ConfigSetting(type=Path, value=Path('/etc/sylkserver/tls/default.crt'))
    certificate_letsencrypt_dir = ConfigSetting(type=Path, value=None)
    # Optional directory holding per-domain certificates named '<domain>.pem'
    # (key + fullchain), selected by TLS SNI. When unset, only 'certificate' is
    # used for every S2S connection.
    certificates_directory = ConfigSetting(type=Path, value=None)
    domains = ConfigSetting(type=StringList, value=[])
    muc_prefix = 'conference'
    sip_session_timeout = ConfigSetting(type=NonNegativeInteger, value=86400)
    use_msrp_for_chat = True
    use_cpim = True


rename_settings(XMPPGatewayConfig, {'log_xmpp': 'trace_xmpp'})
