
"""
Multi-core audio: a pool of AudioMixers so media work uses all CPU cores.

Each sipsimple AudioMixer (created device-less) starts its own pjmedia
master-port clock thread, and the mixing + codec work for that bridge runs in
that thread in C with the GIL released. So running N mixers spreads the media
load across N CPU cores inside this single SylkServer process - the Twisted
reactor (SIP signalling) stays on one core, which is cheap.

Usage:
    from sylk.audio import mixer_pool, assign_stream_mixer

    mixer_pool.build(size, sample_rate)          # once, at startup
    m = mixer_pool.pick()                         # per call (round-robin)
    m = mixer_pool.by_key(room_uri)               # per room (stable affinity)
    assign_stream_mixer(audio_stream, m)          # BEFORE session.accept()

A single point-to-point call or conference room must live entirely on one
mixer (an AudioBridge requires all its ports to share one mixer), so we
distribute *across* calls/rooms rather than splitting one.
"""

import hashlib
from threading import Lock, RLock

from application import log
from application.python.types import Singleton
from sipsimple.audio import AudioBridge, AudioConference, AudioDevice, RootAudioBridge
from sipsimple.core import AudioMixer

__all__ = ('mixer_pool', 'stereo_pool', 'assign_stream_mixer', 'stereo_mixer', 'PooledAudioConference',
           'offer_wants_stereo', 'room_modes', 'conference_mixer', 'prepare_conference_stream',
           'new_room_stereo')


class MixerPool(object, metaclass=Singleton):
    def __init__(self):
        self.mixers = []          # the AudioMixer instances (one clock thread each)
        self._roots = []          # keep RootAudioBridge + AudioDevice refs alive
        self._rr = 0              # round-robin cursor
        self._lock = Lock()
        self._built = False

    def build(self, size, sample_rate):
        """Create the mixer pool. size 0 means one mixer per CPU core. mixers[0]
        is the process voice mixer (registered first via prime()); this only
        creates the *additional* mixers up to the requested size."""
        if self._built:
            return
        self._built = True
        if size <= 0:
            import os
            # Auto: one mixer per core, but always leave at least one core for
            # the Twisted reactor (SIP signalling) so heavy media load on the
            # mixer clock threads can't starve call setup.
            size = max(1, (os.cpu_count() or 1) - 1)
        # mixers[0] is already present (primed from the voice mixer); create the
        # remaining mixers until the pool reaches the requested size.
        while len(self.mixers) < size:
            mixer = AudioMixer(None, None, sample_rate, 0, 9999)
            device = AudioDevice(mixer)
            bridge = RootAudioBridge(mixer)
            bridge.add(device)
            self.mixers.append(mixer)
            self._roots.append((bridge, device))

    def prime(self, mixer):
        """Register the already-created process voice mixer as mixers[0] so it
        participates in the pool instead of being a separate, unused mixer."""
        if mixer is not None and mixer not in self.mixers:
            self.mixers.insert(0, mixer)

    @property
    def size(self):
        return len(self.mixers)

    def pick(self):
        """Round-robin selection for independent calls (playback / echo)."""
        if not self.mixers:
            return None
        with self._lock:
            mixer = self.mixers[self._rr % len(self.mixers)]
            self._rr += 1
            return mixer

    def by_key(self, key):
        """Stable hash selection so all participants of one conference room (and
        the room's AudioConference) land on the same mixer."""
        if not self.mixers:
            return None
        return self.mixers[_key_index(key, len(self.mixers))]

    def load_summary(self):
        """Per-mixer live load as 'used_slot_count' (the number of pjmedia ports
        on each mixer's conference bridge). Read straight from the core, so it
        can't drift. It's a proxy for calls (each established call adds a few
        slots), but it tracks how work is distributed across the cores."""
        counts = []
        for m in self.mixers:
            try:
                counts.append(m.used_slot_count)
            except Exception:
                counts.append(0)
        return '%s total %d' % (','.join(str(c) for c in counts), sum(counts))


mixer_pool = MixerPool()


def _key_index(key, size):
    """The index of a key (a room) in a pool of size mixers: the same for the mono and the stereo pool."""
    return int(hashlib.md5(str(key).encode('utf-8')).hexdigest(), 16) % size


class StereoMixerPool(object, metaclass=Singleton):
    """The stereo mixers: 48 kHz, 2 channels, no echo canceller, for stereo calls (playback sections with stereo =
    True) and stereo conference rooms. As many as the mono pool, each made on first use (a mixer is a clock thread:
    none runs while no stereo call or room needs it). Empty with an SDK without stereo audio (python3-sipsimple 5.7:
    AudioMixer channel_count): pick() and by_key() then give None and the call stays mono."""

    sample_rate = 48000

    def __init__(self):
        self.mixers = [None]
        self._roots = [None]      # keep RootAudioBridge + AudioDevice refs alive
        self._rr = 0
        self._lock = Lock()
        self.supported = True

    def build(self, size):
        """As many (future) mixers as the mono pool. Once, at startup, after mixer_pool.build()."""
        size = max(1, size)
        with self._lock:
            self.mixers = [None] * size
            self._roots = [None] * size

    @property
    def size(self):
        return len(self.mixers)

    def _get(self, index):
        with self._lock:
            mixer = self.mixers[index]
            if mixer is None and self.supported:
                try:
                    mixer = AudioMixer(None, None, self.sample_rate, 0, 9999, channel_count=2)
                except TypeError:
                    self.supported = False
                    return None
                device = AudioDevice(mixer)
                bridge = RootAudioBridge(mixer)
                bridge.add(device)
                self.mixers[index] = mixer
                self._roots[index] = (bridge, device)
            return mixer

    def pick(self):
        """Round-robin selection for independent calls (playback)."""
        with self._lock:
            index = self._rr % len(self.mixers)
            self._rr += 1
        return self._get(index)

    def by_key(self, key):
        """Stable hash selection: a stereo room and all its participants on one mixer."""
        return self._get(_key_index(key, len(self.mixers)))

    def load_summary(self):
        """Per-mixer used slots, '-' for a mixer not made yet."""
        counts = []
        for m in list(self.mixers):
            try:
                counts.append(str(m.used_slot_count) if m is not None else '-')
            except Exception:
                counts.append('0')
        return ','.join(counts)


stereo_pool = StereoMixerPool()


def _resolve_application_name(request_uri, headers):
    """Resolve which application a call is for using SylkServer's OWN routing
    (the X-Sylk-App header, then the application map, then the default app) so
    the mixer factory always agrees with how the call is actually handled.

    get_application's map matching expects str user/host (SylkServer normally
    calls it with the decoded session.request_uri), but at stream birth we have
    the raw invitation Request-URI with bytes fields -- so pass a decoded shim.
    """
    from types import SimpleNamespace
    from sylk.applications import IncomingRequestHandler
    uri = SimpleNamespace(
        user=request_uri.user.decode() if isinstance(request_uri.user, bytes) else (request_uri.user or ''),
        host=request_uri.host.decode() if isinstance(request_uri.host, bytes) else (request_uri.host or ''),
    )
    app = IncomingRequestHandler().get_application(uri, headers or {})
    return getattr(app, '__appname__', None)


def conference_room_key(uri):
    """Canonical 'user@host' key for a conference room, used by BOTH the mixer
    factory (at stream birth, given the INVITE Request-URI) and the Room (given
    its self.uri string), so a room and its participants always hash to the same
    mixer. Accepts a SIP URI object or a string. Decoded, case preserved (to
    match Room.uri), and any URI parameters are stripped -- e.g.
    '222222222222@conference.sip2sip.info;a=b' -> '222222222222@conference.sip2sip.info'.
    """
    if isinstance(uri, (str, bytes)):
        s = uri.decode() if isinstance(uri, bytes) else uri
    else:
        user = uri.user.decode() if isinstance(uri.user, bytes) else (uri.user or '')
        host = uri.host.decode() if isinstance(uri.host, bytes) else (uri.host or '')
        s = '%s@%s' % (user, host)
    # Drop any URI parameters (';transport=...', ';a=b', ...), trim whitespace,
    # and lower-case so equivalent room URIs map to one mixer regardless of case.
    return s.split(';', 1)[0].strip().lower()


def _bytes(value):
    return value if isinstance(value, bytes) else (value or '').encode()


def offer_wants_stereo(remote_sdp):
    """Whether an offer (SDPSession) asks for stereo Opus: an audio line in use with stereo=1 in the fmtp of an Opus
    payload type (RFC 7587). The signal that makes a new conference room stereo."""
    if remote_sdp is None:
        return False
    for media in remote_sdp.media:
        if _bytes(media.media) != b'audio' or media.port == 0:
            continue
        payload_types = set()
        for attribute in media.attributes:
            if _bytes(attribute.name) == b'rtpmap':
                payload_type, _, encoding = _bytes(attribute.value).partition(b' ')
                if encoding.strip().lower().startswith(b'opus/'):
                    payload_types.add(payload_type.strip())
        for attribute in media.attributes:
            value = _bytes(attribute.value)
            if _bytes(attribute.name) == b'fmtp' and value.split(b' ', 1)[0] in payload_types:
                if any(parameter.strip().lower() == b'stereo=1' for parameter in value.partition(b' ')[2].split(b';')):
                    return True
    return False


class RoomModes(object, metaclass=Singleton):
    """The audio mode of each live conference room, by conference_room_key(): True stereo, False mono. Set by the
    conference application when it makes a room (from the creator's offer), cleared when the room goes; read by the
    stream mixer factory, so a room's participants are born on its mixer, stereo or mono. A key not here is a room
    that does not exist yet: the offer that makes it decides."""

    def __init__(self):
        self._modes = {}

    def set(self, key, stereo):
        self._modes[conference_room_key(key)] = bool(stereo)

    def clear(self, key):
        self._modes.pop(conference_room_key(key), None)

    def get(self, key):
        """True (stereo), False (mono) or None (no such room)."""
        return self._modes.get(conference_room_key(key))


room_modes = RoomModes()


def _room_text(uri):
    """'user@host' of a room (SIP URI or string), case kept and parameters dropped: the conference.ini section."""
    if isinstance(uri, (str, bytes)):
        s = uri.decode() if isinstance(uri, bytes) else uri
    else:
        user = uri.user.decode() if isinstance(uri.user, bytes) else (uri.user or '')
        host = uri.host.decode() if isinstance(uri.host, bytes) else (uri.host or '')
        s = '%s@%s' % (user, host)
    return s.split(';', 1)[0].strip()


def new_room_stereo(room, remote_sdp=None):
    """Whether a room about to be made is stereo: its conference.ini section says stereo = True, or the offer that
    makes it asks for stereo Opus; and the SDK has stereo audio (python3-sipsimple 5.7). room is its SIP URI or
    'user@host'."""
    stereo = offer_wants_stereo(remote_sdp)
    if not stereo:
        try:
            from sylk.applications.conference.configuration import get_room_config
            stereo = bool(getattr(get_room_config(_room_text(room)), 'stereo', False))
        except Exception:
            stereo = False
    return stereo and stereo_pool.by_key(conference_room_key(room)) is not None


def conference_mixer(key, stereo):
    """The mixer of a conference room: the stereo pool's for a stereo room (None on an SDK without stereo audio), the
    mono pool's otherwise (None when the pool is disabled: the voice mixer)."""
    if stereo:
        return stereo_pool.by_key(key)
    return mixer_pool.by_key(key) if mixer_pool.size > 1 else None


def stream_mixer_factory(request_uri, headers=None, remote_sdp=None):
    """RTPStream.mixer_factory: pick the mixer a call's audio is born on.

    Playback and echo are independent calls -> round-robin across the pool (one
    core each). Conference -> hashed by the room URI (by_key), so every
    participant of a room is born on that room's mixer and mixes together on one
    core, while different rooms spread across cores. A stereo room is on the
    stereo pool: a room is stereo when its conference.ini section says stereo =
    True or the offer that makes it asks for stereo Opus (remote_sdp, see
    new_room_stereo), and its later participants follow
    the room (room_modes), whatever they offer. With an external IVR the
    Request-URI is already the real room, so this is correct from the start.
    (The built-in select_conference IVR carries the selector URI, not the room,
    so those legs land on the wrong mixer for now and are guarded in the welcome
    handler -- to be solved later.) Everything else stays on the voice mixer.
    Never raises (falls back to voice mixer).
    """
    if request_uri is None:
        return None
    try:
        app = _resolve_application_name(request_uri, headers)
        if app in ('playback', 'echo'):
            return mixer_pool.pick() if mixer_pool.size > 1 else None
        if app == 'conference':
            key = conference_room_key(request_uri)
            stereo = room_modes.get(key)
            if stereo is None:
                stereo = new_room_stereo(request_uri, remote_sdp)
            return conference_mixer(key, stereo)
    except Exception:
        return None
    return None


def assign_stream_mixer(stream, mixer):
    """Rebind an AudioStream (and its bridge + device) to a specific pool
    mixer. MUST be called before the stream is started (i.e. before
    session.accept()/accept_proposal()), because the codec engine
    (AudioTransport) is created from stream.mixer at start time.

    No-op if the pool is disabled (mixer is None) or the stream is already on
    the requested mixer. Best-effort and defensive: never let a redirect break
    call setup."""
    if mixer is None or stream is None:
        return
    try:
        if getattr(stream, 'mixer', None) is mixer:
            return
        # AudioStream.__init__ already built a bridge (with live multiplexer /
        # demultiplexer pjmedia ports) on the default voice mixer. Build the
        # replacement on the chosen mixer, swap it in, then EXPLICITLY stop the
        # old bridge in this (reactor) thread.
        #
        # Stopping it explicitly is essential: AudioBridge.stop() disconnects
        # the slot connections first and then removes the ports via the
        # deferred-safe path, all under the conference-bridge lock. If we leave
        # the old bridge to be reaped by Python GC instead, its ports get torn
        # down at an unpredictable moment, in the wrong order, racing the
        # mixer's clock thread -> SIGSEGV in get_frame()/write_port(). (That
        # also explains debris piling up on mixer #0, the default mixer every
        # stream starts on.)
        old_bridge = stream.bridge
        new_bridge = AudioBridge(mixer)
        new_device = AudioDevice(mixer)
        new_bridge.add(new_device)
        # No longer on the application's voice mixer: the SDK (5.7) must not
        # move it back there when it makes the transport (_follow_voice_mixer).
        stream._default_mixer = False
        stream.mixer = mixer
        stream.bridge = new_bridge
        stream.device = new_device
        if old_bridge is not None:
            try:
                old_bridge.stop()
            except Exception:
                pass
    except Exception:
        # Leave the stream on the default mixer rather than fail the call.
        pass


def prepare_conference_stream(stream, key, stereo):
    """A participant's audio stream, before it starts: on its room's mixer (the room key, stereo or mono) and, in a
    stereo room, offering stereo Opus (stereo=1; sprop-stereo=1: the call is stereo when the participant asks for it
    too). A mono participant in a stereo room stays mono: the stereo bridge converts its port."""
    from sipsimple.application import SIPApplication
    mixer = conference_mixer(key, stereo) or SIPApplication.voice_audio_mixer
    assign_stream_mixer(stream, mixer)
    if stereo and hasattr(stream, 'stereo'):
        stream.stereo = True


class PooledAudioConference(AudioConference):
    """AudioConference bound to a chosen pool mixer instead of the global voice
    mixer. Mirrors sipsimple.audio.AudioConference.__init__ exactly, but takes
    the mixer as an argument (the only reason a sipsimple change would
    otherwise be needed)."""

    def __init__(self, mixer):
        self.bridge = RootAudioBridge(mixer)
        self.device = AudioDevice(mixer)
        self.on_hold = False
        self.streams = []
        self._lock = RLock()
        self.bridge.add(self.device)


def stereo_mixer():
    """A stereo mixer for an independent stereo call (playback), round-robin across the stereo pool. None with an SDK
    without stereo audio: the call stays mono."""
    return stereo_pool.pick()
