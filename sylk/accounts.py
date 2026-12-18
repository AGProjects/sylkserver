
from application import log
from application.system import host
from gnutls.crypto import X509PrivateKey
from gnutls.errors import GNUTLSError
from gnutls.interfaces.twisted import X509Credentials
from sipsimple.account import Account, AccountManager
from sipsimple.configuration import SettingsObject
from sipsimple.configuration.datatypes import SIPAddress
from sipsimple.configuration.settings import SIPSimpleSettings
from sipsimple.core import Engine, Route, SIPURI

from sylk.configuration import SIPConfig
from sylk.tls import load_certificates


__all__ = 'DefaultAccount',


class DefaultContactURIFactory(object):

    def __init__(self):
        self.username = 'sylkserver'

    def __getitem__(self, key):
        if isinstance(key, tuple):
            # The first part of the key might be PublicGRUU and so on, but we don't care about
            # those here, so ignore them
            _, key = key
        if not isinstance(key, (str, Route)):
            raise KeyError("key must be a transport name or Route instance")

        transport = key if isinstance(key, str) else key.transport
        parameters = {} if transport=='udp' else {'transport': transport}
        if SIPConfig.local_ip not in (None, '0.0.0.0'):
            ip = SIPConfig.local_ip.normalized
        elif isinstance(key, str):
            ip = host.default_ip
        else:
            ip = host.outgoing_ip_for(key.address)
        if ip is None:
            raise KeyError("could not get outgoing IP address")
        port = getattr(Engine(), '%s_port' % transport, None)
        if port is None:
            raise KeyError("unsupported transport: %s" % transport)
        uri = SIPURI(user=self.username, host=ip, port=port)
        uri.parameters.update(parameters)
        return uri


class DefaultAccount(Account):
    """
    Subclass of Account which doesn't start any subsystem. SylkServer just
    uses it as the default account for all applications as a settings object.
    """

    __id__ = SIPAddress('default@sylkserver')

    id = property(lambda self: self.__id__)
    enabled = True

    def __new__(cls):
        #with AccountManager.load.lock:
        #    if not AccountManager.load.called:
        #        raise RuntimeError("cannot instantiate %s before calling AccountManager.load" % cls.__name__)
        return SettingsObject.__new__(cls)

    def __init__(self):
        super(DefaultAccount, self).__init__('default@sylkserver')
        self.contact = DefaultContactURIFactory()

    @property
    def uri(self):
        return SIPURI(user='sylkserver', host=SIPConfig.local_ip.normalized)

    @property
    def tls_credentials(self):
        # same as in Account, but the private key can be in a file of its own
        settings = SIPSimpleSettings()
        certificate = private_key = None
        if settings.tls.certificate is not None:
            try:
                certificate = load_certificates(settings.tls.certificate) or None
                if certificate is not None:
                    with open(settings.tls.private_key, 'rb') as f:
                        private_key = X509PrivateKey(f.read())
            except (OSError, GNUTLSError) as e:
                log.error('Cannot load the TLS certificate %s: %s' % (settings.tls.certificate, e))
                certificate = private_key = None
        if settings.tls.ca_list is not None and not self.trusted_cas:
            try:
                self.trusted_cas = load_certificates(settings.tls.ca_list.normalized)
            except OSError as e:
                log.error('Cannot load the TLS CA list %s: %s' % (settings.tls.ca_list, e))
        credentials = X509Credentials(certificate, private_key, self.trusted_cas)
        credentials.verify_peer = settings.tls.verify_server
        return credentials

    def _activate(self):
        pass

    def _deactivate(self):
        pass

