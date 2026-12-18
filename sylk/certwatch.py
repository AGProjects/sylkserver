
"""Restart SylkServer when the certificates it uses have been renewed on disk.

The TLS contexts and the SIP engine load their certificates at startup. The files
they were loaded from are polled and, once all of them stopped changing and every
certificate matches its private key, systemd is asked to restart the service. A
half copied or otherwise unusable certificate never causes a restart.

When not started by systemd only a warning is logged.
"""

import hashlib
import subprocess

from application import log
from application.python.types import Singleton
from OpenSSL import SSL
from sipsimple.threading import run_in_thread
from twisted.internet import task


__all__ = 'CertificateWatcher',


def _systemd_unit():
    """The name of the systemd service this process runs in, None if there is none"""
    try:
        with open('/proc/self/cgroup') as f:
            names = [line.strip().rsplit('/', 1)[-1] for line in f]
    except OSError:
        return None
    return next((name for name in names if name.endswith('.service')), None)


def _digest(path):
    try:
        with open(path, 'rb') as f:
            return hashlib.sha256(f.read()).digest()
    except OSError:
        return None


class CertificateWatcher(object, metaclass=Singleton):
    interval = 30   # seconds between checks

    def __init__(self):
        self._call = task.LoopingCall(self._poll)
        self._watched = set()   # (certificate, private key) paths
        self._loaded = {}       # path -> digest of the content in use
        self._previous = None   # the digests seen by the previous check
        self._handled = None    # the digests already acted upon
        self._use_systemd = False

    def watch(self, cert_path, key_path):
        self._watched.add((cert_path, key_path))
        for path in (cert_path, key_path):
            self._loaded.setdefault(path, _digest(path))

    def start(self, use_systemd=False):
        if not self._watched:
            return
        self._use_systemd = use_systemd
        self._call.start(self.interval, now=False)
        log.info('CertificateWatcher: checking %s every %ds for renewed certificates' % (', '.join(sorted(self._loaded)), self.interval))

    def stop(self):
        if self._call.running:
            self._call.stop()

    def _poll(self):
        current = {path: _digest(path) for path in self._loaded}
        previous, self._previous = self._previous, current
        if current == self._loaded:
            self._handled = None
            return
        if current != previous or current == self._handled:
            return
        self._handled = current
        for cert_path, key_path in sorted(self._watched):
            if (current[cert_path], current[key_path]) == (self._loaded[cert_path], self._loaded[key_path]):
                continue
            try:
                context = SSL.Context(SSL.TLS_METHOD)
                context.use_certificate_chain_file(cert_path)
                context.use_privatekey_file(key_path)
                context.check_privatekey()
            except Exception as e:
                log.error('CertificateWatcher: %s changed but cannot be used with the private key in %s, not restarting: %s' % (cert_path, key_path, e))
                return
        changed = ', '.join(sorted(path for path in current if current[path] != self._loaded[path]))
        unit = _systemd_unit() if self._use_systemd else None
        if unit is None:
            log.warning('CertificateWatcher: %s changed, SylkServer must be restarted to use the new certificate' % changed)
        else:
            log.info('CertificateWatcher: %s changed, restarting %s' % (changed, unit))
            self._restart(unit)

    @run_in_thread('file-io')
    def _restart(self, unit):
        try:
            result = subprocess.run(['systemctl', '--no-block', 'restart', unit], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
        except Exception as e:
            log.error('CertificateWatcher: cannot restart %s: %s' % (unit, e))
        else:
            if result.returncode != 0:
                log.error('CertificateWatcher: cannot restart %s: %s' % (unit, result.stdout.decode(errors='replace').strip()))
