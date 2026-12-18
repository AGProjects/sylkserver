
import base64
import datetime
import hashlib
import hmac
import json
import math
import mimetypes
import os
import secrets
import time
import urllib.parse
import uuid
from shutil import copyfileobj, rmtree

from application.notification import IObserver, NotificationCenter
from application.python.types import Singleton
from application.system import makedirs
from autobahn.twisted.resource import WebSocketResource
from sipsimple.core import Header
from sipsimple.streams.msrp.filetransfer import FileSelector
from sipsimple.threading import run_in_thread
from sipsimple.threading.green import call_in_green_thread
from twisted.internet import defer, reactor, threads
from twisted.python.failure import Failure
from twisted.web.server import Site, NOT_DONE_YET
from zope.interface import implementer
from werkzeug.exceptions import Forbidden, NotFound
from werkzeug.utils import safe_join, secure_filename

from sylk import __version__ as sylk_version
from sylk.configuration import WebServerConfig
from sylk.resources import Resources
from sylk.tls import certificate_files
from sylk.web import (File, Klein, StaticFileResource, create_tls_context_factory,
                      TrackedUploadHTTPChannel, server)

from . import account_storage
from . import call_links
from . import devices
from .account_storage import AccountStorage
from .call_policy import CallPolicies
from .sip_login import LoginError, TooManyAttempts, sip_login
from .audio_level_udp import AudioLevelUDPClient
from .cdr import CallRecords
from .configuration import (BUILTIN_WEBSERVER, AccountStorageConfig,
                            CallLinksConfig, CassandraConfig, FileStorageConfig, GeneralConfig,
                            JanusConfig)
from .datatypes import FileTransferData
from .file_locations import FileLocations
from .file_proxy import cancel_remote, proxy_download
from .videoroom_home import VideoroomHomes
from .factory import SylkWebSocketServerFactory
from .janus import JanusBackend
from .location import (LOCATION_CONTENT_TYPE, location_envelope,
                       location_session_id)
from .logger import log, file_transfers_log, messaging_log
from .metrics import Metrics
from .models import sylkrtc
from .protocol import SYLK_WS_PROTOCOL
from .push_proxy import PushProxy
from .sip_handlers import MessageHandler, SIP_ONLY_HEADER
from .errors import StorageError
from .storage import CASSANDRA_MODULES_AVAILABLE, MessageStorage, TokenStorage, transfer_folder_names

__all__ = 'WebHandler', 'AdminWebHandler'


class FileUploadRequest(object):
    def __init__(self, shared_file, content):
        self.deferred = defer.Deferred()
        self.shared_file = shared_file
        self.content = content
        self.had_error = False


class ApiTokenAuthError(Exception): pass


class WebRTCGatewayWeb(object, metaclass=Singleton):
    app = Klein()

    def __init__(self, ws_factory):
        self._resource = self.app.resource()
        self._ws_resource = WebSocketResource(ws_factory)
        self._ws_factory = ws_factory

    @property
    def resource(self):
        return self._resource

    @app.route('/', branch=True)
    def index(self, request):
        return StaticFileResource(Resources.get('html/webrtcgateway/'))

    @app.route('/ws')
    def ws(self, request):
        return self._ws_resource

    # Admin/management API mounted on the built-in web server. Only active
    # when http_management_interface or https_management_interface is set
    # to 'builtin_webserver' (and authentication is configured) — see
    # AdminWebHandler.start. Two routes are needed: the branch route does
    # not match the bare '/admin/' URL (werkzeug's path converter requires
    # a non-empty remainder), which would otherwise fall through to the
    # static-files catch-all instead of the admin UI.

    @app.route('/admin/')
    def admin_index(self, request):
        resource = AdminWebHandler().builtin_resource
        if resource is None:
            raise NotFound()
        return resource

    @app.route('/admin', branch=True)
    def admin(self, request):
        resource = AdminWebHandler().builtin_resource
        if resource is None:
            raise NotFound()
        return resource

    @app.route('/filesharing/<string:conference>/<string:session_id>/<string:filename>', methods=['OPTIONS', 'POST', 'GET'])
    def filesharing(self, request, conference, session_id, filename):
        conference_uri = conference.lower()
        if conference_uri in self._ws_factory.videorooms:
            videoroom = self._ws_factory.videorooms[conference_uri]
            if session_id in videoroom:
                request.setHeader('Access-Control-Allow-Origin', '*')
                # 'range' must be allowed through preflight and the range
                # response headers exposed, otherwise a cross-origin client
                # cannot resume an interrupted download even though
                # twisted.web.static.File serves byte ranges just fine.
                request.setHeader('Access-Control-Allow-Headers', 'content-type, range')
                request.setHeader('Access-Control-Expose-Headers', 'content-range, accept-ranges, content-length')
                method = request.method.upper().decode()
                session = videoroom[session_id]
                if method == 'POST':
                    def log_result(result):
                        if isinstance(result, Failure):
                            videoroom.log.file_transfers.warning('{file.uploader.uri} failed to upload {file.filename}: {error}'.format(file=upload_request.shared_file, error=result.value))
                        else:
                            videoroom.log.file_transfers.info('{file.uploader.uri} has uploaded {file.filename}'.format(file=upload_request.shared_file))
                        return result

                    filename = secure_filename(filename)
                    filesize = int(request.getHeader('Content-Length'))
                    shared_file = sylkrtc.SharedFile(filename=filename, filesize=filesize, uploader=dict(uri=session.account.id, display_name=session.account.display_name), session=session_id)
                    session.owner.log.file_transfers.info('wants to upload file {filename} to video room {conference_uri} with session {session_id}'.format(filename=filename, conference_uri=conference_uri, session_id=session_id))
                    upload_request = FileUploadRequest(shared_file, request.content)
                    videoroom.add_file(upload_request)
                    upload_request.deferred.addBoth(log_result)
                    return upload_request.deferred
                elif method == 'GET':
                    filename = secure_filename(filename)
                    session.owner.log.file_transfers.info('wants to download file {filename} from video room {conference_uri} with session {session_id}'.format(filename=filename, conference_uri=conference_uri, session_id=session_id))
                    try:
                        path = videoroom.get_file(filename)
                    except LookupError as e:
                        videoroom.log.file_transfers.warning('{session.account.id} failed to download {filename}: {error}'.format(session=session, filename=filename, error=e))
                        raise NotFound()
                    else:
                        videoroom.log.file_transfers.info('{session.account.id} is downloading {filename}'.format(session=session, filename=filename))
                        request.setHeader('Content-Disposition', 'attachment;filename="%s"' % filename)
                        return File(path)
                else:
                    return 'OK'
        raise Forbidden()

    @app.route('/filetransfer/<string:sender>/<string:receiver>/<string:transfer_id>/<string:filename>', methods=['GET', 'POST', 'OPTIONS'])
    def filetransfer(self, request, sender, receiver, transfer_id, filename):
        request.setHeader('Access-Control-Allow-Origin', '*')
        # 'range' must be allowed through preflight and the range response
        # headers exposed, otherwise a cross-origin client cannot resume an
        # interrupted download even though twisted.web.static.File serves
        # byte ranges just fine. Attachments run to hundreds of megabytes;
        # restarting one from zero on every blip is not viable.
        # 'authorization' rides along with them: an upload from a client
        # with no WebSocket session here carries an Apikey header, and a
        # cross-origin one cannot send it unless preflight allows it.
        request.setHeader('Access-Control-Allow-Headers', 'content-type, range, authorization')
        request.setHeader('Access-Control-Expose-Headers', 'content-range, accept-ranges, content-length')
        method = request.method.upper().decode()

        if method == 'POST':
            filename = secure_filename(filename)
            transfer_id = secure_filename(transfer_id)
            if not filename or not transfer_id:
                raise Forbidden

            ip = request.getClientIP()
            connection_handlers = [connection.connection_handler for connection in self._ws_factory.connections if connection.peer.split(":")[1] == ip]
            sender_connection = next((connection_handler for connection_handler in connection_handlers if sender in connection_handler.accounts_map), False)

            # TODO: Form support to support extra metadata?

            filesize = int(request.getHeader('Content-Length'))
            filetype = request.getHeader('Content-Type') if request.getHeader('Content-Type') else 'application/octet-stream'
            transfer_data = FileTransferData(filename, filesize, filetype, transfer_id, sender, receiver, content=request.content)

            message_storage = MessageStorage()

            def lookup_accounts(result=None):
                account = defer.maybeDeferred(message_storage.get_account, receiver)
                account.addCallback(lambda result: self._check_receiver(result))

                sender_account = defer.maybeDeferred(message_storage.get_account, sender)
                sender_account.addCallback(lambda result: self._check_sender(result, transfer_data))

                d1 = defer.DeferredList([account, sender_account], consumeErrors=True)
                d1.addCallback(lambda result: self._handle_lookup_result(result, transfer_data, sender_connection))
                return d1

            if sender_connection:
                # A WebSocket session from this address already speaks for
                # the sender, which is how every browser and mobile client
                # gets here.
                return lookup_accounts()

            # Nothing here does. A SIP-only client -- Blink -- never opens a
            # WebSocket to this gateway at all, so before this it could not
            # upload anything: every POST it made was refused, whatever the
            # account. It holds the same API token the message history
            # endpoint issues it over SIP, so let it present that instead.
            # The token proves the account; the WebSocket only ever did the
            # same job, and _accept_upload does not use the connection.
            #
            # With SIP Thor the WebSocket of the client may be on another node
            # than this POST (DNS round robin): a device of the sender seen over
            # a WebSocket from this address recently -- on any node, devices.py
            # -- speaks for it as a WebSocket session here does. Asked when no
            # API token is given, or a wrong one (two devices that asked for
            # the first token at once: one of them holds a stale one).
            def by_device(failure=None):
                if failure is not None:
                    failure.trap(ApiTokenAuthError)
                device = threads.deferToThread(devices.connected_from, sender, ip, self.UPLOAD_DEVICE_WINDOW)

                def checked(entry):
                    if entry is None:
                        file_transfers_log.warning(f'File upload from {sender} at {ip} refused: no WebSocket session here, no device of it seen over a WebSocket from {ip}, no valid API token')
                        raise ApiTokenAuthError()
                    file_transfers_log.info(f'File upload from {sender} authorised by its device {entry.get("device_name") or entry.get("device_id")} connected over a WebSocket from {ip}')
                    return lookup_accounts()
                return device.addCallback(checked)

            if not request.requestHeaders.getRawHeaders('Authorization', default=None):
                return by_device()
            token = defer.maybeDeferred(message_storage.get_account_token, sender)
            token.addCallback(lambda result: self._check_upload_token(request, sender, result))
            token.addCallbacks(lookup_accounts, by_device)
            return token
        elif method in ('GET', 'HEAD'):
            folder = safe_join(GeneralConfig.file_transfer_dir.normalized, sender[:1], sender, receiver, transfer_id)
            if not folder:
                raise Forbidden

            path = safe_join(folder, filename)
            log_path = os.path.join(sender, receiver, transfer_id, filename)

            if path and os.path.exists(path):
                return self._serve_transfer_file(request, path, filename, log_path)
            if path and FileLocations().enabled:
                # with SIP Thor, the file may be on another node
                return self._relay_transfer_file(request, os.path.relpath(folder, GeneralConfig.file_transfer_dir.normalized), transfer_id, filename, log_path)
            file_transfers_log.warning('Download failed, file not found: %s' % (log_path))
            raise NotFound()
        else:
            return 'OK'

    # A file transfer stored on this node, asked for by another node of the SIP
    # Thor network on behalf of a client (see file_proxy.py). Only answered to
    # the live webrtc_gateway nodes, and only from the local disk.
    @app.route('/internal/filetransfer/<string:prefix>/<string:top>/<string:sub>/<string:transfer_id>/<string:filename>', methods=['GET', 'HEAD'])
    def internal_filetransfer(self, request, prefix, top, sub, transfer_id, filename):
        file_locations = FileLocations()
        ip = request.getClientIP()
        if not file_locations.enabled or ip not in file_locations.live_nodes():
            file_transfers_log.warning(f'Internal file transfer request from {ip} refused, not a live node')
            raise Forbidden()
        path = safe_join(GeneralConfig.file_transfer_dir.normalized, prefix, top, sub, transfer_id, filename)
        log_path = os.path.join(top, sub, transfer_id, filename)
        if not path or not os.path.isfile(path):
            file_transfers_log.debug(f'Internal download for node {ip} failed, file not found: {log_path}')
            raise NotFound()
        return self._serve_transfer_file(request, path, filename, log_path, f' for node {ip}')

    # Remove this node's copy of a transfer that was deleted on another node
    # (see FileLocations.release). The node asking deletes the location row.
    @app.route('/internal/filetransfer/<string:prefix>/<string:top>/<string:sub>/<string:transfer_id>', methods=['DELETE'])
    def internal_filetransfer_delete(self, request, prefix, top, sub, transfer_id):
        file_locations = FileLocations()
        ip = request.getClientIP()
        if not file_locations.enabled or ip not in file_locations.live_nodes():
            file_transfers_log.warning(f'Internal file transfer request from {ip} refused, not a live node')
            raise Forbidden()
        root = GeneralConfig.file_transfer_dir.normalized
        folder = safe_join(root, prefix, top, sub, transfer_id)
        if not folder or not os.path.isdir(folder):
            raise NotFound()

        def remove():
            rmtree(folder, ignore_errors=True)
            file_locations.forget_claim(os.path.relpath(folder, root))
            file_transfers_log.info(f'Removed transfer files {folder} for node {ip}')
            return 'OK'
        return threads.deferToThread(remove)

    # The live webrtc_gateway nodes, for the nodes themselves and for
    # tools/sylk-file-locations run on one of them (it asks its own Thor IP)
    @app.route('/internal/nodes', methods=['GET'])
    def internal_nodes(self, request):
        file_locations = FileLocations()
        ip = request.getClientIP()
        if not file_locations.enabled or ip not in file_locations.live_nodes():
            file_transfers_log.warning(f'Internal nodes request from {ip} refused, not a live node')
            raise Forbidden()
        request.setHeader('Content-Type', 'application/json')
        return json.dumps({'node': file_locations.node, 'nodes': sorted(file_locations.live_nodes())})

    # The conferences on this node -- SIP conference rooms of the conference
    # application and video rooms -- for tools/sylk-conference-rooms run on
    # any node of the SIP Thor network (it asks every webrtc_gateway node).
    @app.route('/internal/conferences', methods=['GET'])
    def internal_conferences(self, request):
        homes = self._check_node_request(request)
        request.setHeader('Content-Type', 'application/json')
        conferences = {}
        for uri, room in self._conference_rooms().items():
            entry = conferences.setdefault(self._conference_key(uri), {'uri': self._conference_key(uri)})
            entry['sip'] = {'participants': len(room.sessions), 'started': bool(room.started), 'subject': getattr(room, 'subject', '') or '',
                            'stereo': bool(getattr(room, 'stereo', False))}
        for room in list(SylkWebSocketServerFactory.videorooms):
            entry = conferences.setdefault(self._conference_key(room.uri), {'uri': self._conference_key(room.uri)})
            publishers = [session for session in list(room._sessions) if getattr(session, 'type', None) == 'publisher']
            entry['videoroom'] = {'uri': room.uri, 'janus_room_id': room.id, 'publishers': len(publishers),
                                  'relayed': sum(1 for session in publishers if getattr(session.owner, 'relayed_by', None)),
                                  'duration': int(time.time() - room.start_time)}
        for entry in conferences.values():
            entry['home'] = homes.home_or_self(entry['uri'])
        return json.dumps({'node': homes.node, 'thor': homes.enabled, 'nodes': sorted(homes.live_nodes()), 'conferences': sorted(conferences.values(), key=lambda entry: entry['uri'])})

    # The WebSocket connections on this node, for the admin End-points page of
    # any node of the SIP Thor network (it asks every webrtc_gateway node).
    @app.route('/internal/endpoints', methods=['GET'])
    def internal_endpoints(self, request):
        homes = self._check_node_request(request)
        request.setHeader('Content-Type', 'application/json')
        return json.dumps({'node': homes.node, 'endpoints': AdminWebHandler.local_endpoints()})

    # The live media statistics of the call legs in progress on this node, for
    # the admin API of any node of the SIP Thor network (/calls, its 'live').
    @app.route('/internal/calls', methods=['GET'])
    def internal_calls(self, request):
        homes = self._check_node_request(request)
        request.setHeader('Content-Type', 'application/json')
        answer = {'node': homes.node, 'legs': CallRecords().all_live_stats()}
        if request.args.get(b'debug'):
            # why a leg has no statistics: the handles Janus reports, the legs and the handle each points at
            from .janus_events import JanusEvents
            events = JanusEvents()
            answer['debug'] = {'janus_handles': {str(handle): sorted(events.stats(handle)) for handle in events.handles},
                               'legs_in_progress': CallRecords().live_legs()}
        return json.dumps(answer, default=str)

    @app.route('/internal/conferences/<string:uri>', methods=['GET'])
    def internal_conference(self, request, uri):
        homes = self._check_node_request(request)
        request.setHeader('Content-Type', 'application/json')
        key = self._conference_key(uri)
        result = {'node': homes.node, 'thor': homes.enabled, 'nodes': sorted(homes.live_nodes()), 'uri': key, 'home': homes.home_or_self(key), 'sip': None, 'videoroom': None}
        room = next((room for room_uri, room in self._conference_rooms().items() if self._conference_key(room_uri) == key), None)
        if room is not None:
            rtp_by_call_id = {}
            for session in list(room.sessions):
                rtp_by_call_id[getattr(session, 'call_id', None)] = [
                    '{} {}:{} <-> {}:{}'.format(stream.type, stream.local_rtp_address, stream.local_rtp_port, stream.remote_rtp_address, stream.remote_rtp_port)
                    for stream in list(session.streams or []) if stream.type in ('audio', 'video')]
            participants = []
            for entry in room.get_participants():
                participant = {name: entry.get(name) for name in ('participant_id', 'uri', 'contact_uri', 'display_name', 'is_audio_bridge',
                                                                   'muted', 'on_hold', 'media', 'call_id')}
                participant['rtp'] = rtp_by_call_id.get(entry.get('call_id'), [])
                participants.append(participant)
            result['sip'] = {'uri': room.uri, 'started': bool(room.started), 'subject': getattr(room, 'subject', '') or '', 'participants': participants,
                             'stereo': bool(getattr(room, 'stereo', False))}
        videoroom = next((room for room in list(SylkWebSocketServerFactory.videorooms) if self._conference_key(room.uri) == key), None)
        if videoroom is not None:
            from .handler import _room_video_rule
            participants = []
            for session in list(videoroom._sessions):
                if getattr(session, 'type', None) != 'publisher':
                    continue
                account = getattr(session, 'account', None)
                owner = getattr(session, 'owner', None)
                parent = getattr(session, 'parent_feed', None)
                participant = {
                    'session_id': session.id,
                    'janus_publisher_id': getattr(session, 'publisher_id', None),
                    'uri': getattr(account, 'id', None),
                    'display_name': getattr(account, 'display_name', None),
                    'user_agent': getattr(account, 'user_agent', None),
                    'offered_video': getattr(session, 'offered_video', None),
                    'extra_video_of': parent.id if parent is not None else None,
                    'label': getattr(session, 'label', None),
                    'subscriptions': len(list(getattr(session, 'feeds', None) or [])),
                    'slow_download': bool(getattr(session, 'slow_download', False)),
                    'slow_upload': bool(getattr(session, 'slow_upload', False)),
                    'connected_from': getattr(getattr(owner, 'protocol', None), 'peer', None),
                    'relayed_by': getattr(owner, 'relayed_by', None),
                }
                participants.append(participant)
            sip_roster = [{'uri': entry.get('uri'), 'display_name': entry.get('display_name'), 'muted': entry.get('muted')}
                          for entry in list(getattr(videoroom, 'sip_participants', None) or [])]
            result['videoroom'] = {'uri': videoroom.uri, 'janus_room_id': videoroom.id, 'audio': videoroom.audio, 'video': videoroom.video,
                                   'stereo': bool(getattr(videoroom, 'stereo', False)),
                                   'duration': int(time.time() - videoroom.start_time),
                                   'max_bitrate': getattr(videoroom.config, 'max_bitrate', None),
                                   'video_rule': _room_video_rule(videoroom),
                                   'participants': participants, 'sip_participants': sip_roster}
        return json.dumps(result)

    @staticmethod
    def _check_node_request(request):
        # this machine (loopback or its own addresses) or a live webrtc_gateway node
        homes = VideoroomHomes()
        ip = request.getClientIP()
        own = {'127.0.0.1', '::1', WebServerConfig.local_ip.normalized}
        if ip not in own and ip not in homes.live_nodes():
            file_transfers_log.warning(f'Internal request {request.path.decode(errors="replace")} from {ip} refused, not a live node')
            raise Forbidden()
        return homes

    @staticmethod
    def _conference_key(uri):
        try:
            return VideoroomHomes.conference_key(uri)
        except Exception:
            return uri

    @staticmethod
    def _conference_rooms():
        """The rooms of the conference application on this node, by URI, when it runs here."""
        from sylk.applications import ApplicationRegistry
        from sylk.configuration import ServerConfig
        registry = ApplicationRegistry()
        if 'conference' not in registry or 'conference' in ServerConfig.disabled_applications:
            return {}
        try:
            # the registry holds the application instances; key by the room's own URI
            return {room.uri: room for room in list(registry['conference']._rooms.values())}
        except Exception as e:
            log.warning(f'Cannot read the conference rooms: {e}')
            return {}

    # Cancel an upload in progress on this node, for the node that got the cancel request
    @app.route('/internal/cancel/<string:transfer_id>', methods=['POST'])
    def internal_cancel_upload(self, request, transfer_id):
        file_locations = FileLocations()
        ip = request.getClientIP()
        if not file_locations.enabled or ip not in file_locations.live_nodes():
            file_transfers_log.warning(f'Internal cancel request from {ip} refused, not a live node')
            raise Forbidden()
        if not self._cancel_local_upload(transfer_id):
            raise NotFound()
        file_transfers_log.info(f'Cancelled upload {transfer_id} for node {ip}')
        return 'OK'

    def _serve_transfer_file(self, request, path, filename, log_path, via=''):
        _, file_extension = os.path.splitext(path)
        render_type = 'inline' if file_extension.lower() in ('.jpg', '.png', '.jpeg', '.gif', '.mov', '.mp4', '.webm') else 'attachment'
        if render_type == 'inline':
            mime_type, encoding = mimetypes.guess_type(path)
            if mime_type:
                request.setHeader("Content-Type", mime_type)
            else:
                request.setHeader("Content-Type", "application/octet-stream")

        request.setHeader('Content-Disposition', '%s;filename="%s"' % (render_type, filename))
        file_size = os.path.getsize(path)
        file_transfers_log.info('Web %s file download %s (%s)%s' % (render_type, log_path, FileTransferData.format_file_size(file_size), via))
        return File(path)

    def _relay_transfer_file(self, request, folder, transfer_id, filename, log_path):
        def relay(result):
            nodes, stored_on = result
            if not nodes:
                if stored_on:
                    file_transfers_log.warning(f'Download failed, {log_path} is stored on unreachable node{"s" if len(stored_on) > 1 else ""} {", ".join(sorted(stored_on))}')
                else:
                    file_transfers_log.warning('Download failed, file not found: %s' % (log_path))
                raise NotFound()
            return proxy_download(request, nodes, folder, filename, log_path)
        deferred = FileLocations().holders(transfer_id, folder)
        deferred.addCallback(relay)
        return deferred

    @app.route('/filetransfer/cancel/<string:transfer_id>', methods=['POST', 'GET'])
    def cancel_upload(self, request, transfer_id):
        file_transfers_log.info(f'Cancel upload {transfer_id}')
        if self._cancel_local_upload(transfer_id):
            file_transfers_log.debug(f'Cancelled upload {transfer_id}')
            return f"Cancelled upload {transfer_id}\n"
        file_locations = FileLocations()
        others = sorted(file_locations.live_nodes() - {file_locations.node}) if file_locations.enabled else []
        if not others:
            return f"No active upload with transfer_id {transfer_id}\n"
        # with SIP Thor, the upload may be going to another node

        def answer(node):
            if node is None:
                return f"No active upload with transfer_id {transfer_id}\n"
            file_transfers_log.debug(f'Cancelled upload {transfer_id} on node {node}')
            return f"Cancelled upload {transfer_id}\n"
        deferred = cancel_remote(others, transfer_id)
        deferred.addCallback(answer)
        return deferred

    @staticmethod
    def _cancel_local_upload(transfer_id):
        channel = TrackedUploadHTTPChannel.active_uploads.get(transfer_id)
        if not channel:
            return False
        try:
            channel.transport.abortConnection()
        except AttributeError:
            pass
        TrackedUploadHTTPChannel.active_uploads.pop(transfer_id, None)
        return True

    # How recently a device of the sender must have been seen over a WebSocket,
    # from the address of an upload, to authorise it (see filetransfer)
    UPLOAD_DEVICE_WINDOW = 1800

    def _check_upload_token(self, request, account, token=None):
        """Authorise an upload by the account's API token.

        The same credential and the same header the message history
        endpoint takes -- 'Authorization: Apikey <token>' -- because it is
        the same token: issued over SIP as application/sylk-api-token and
        stored with add_account_token, which is what get_account_token
        reads back here.
        """
        if not token:
            file_transfers_log.warning(f'No API token stored for {account}, cannot authorise the file upload')
            raise ApiTokenAuthError()

        auth_headers = request.requestHeaders.getRawHeaders('Authorization', default=None)
        if not auth_headers:
            file_transfers_log.warning(f'File upload from {account} has no WebSocket session here and no Authorization header')
            raise ApiTokenAuthError()
        try:
            method, auth_token = auth_headers[0].split()
        except ValueError:
            file_transfers_log.warning(f'Authorization header is not correct for a file upload from {account}, it should be in the format: Apikey [TOKEN]')
            raise ApiTokenAuthError()
        # compare_digest rather than !=: this is a secret being checked
        # against one an unauthenticated caller supplies, and == leaks its
        # length and its matching prefix through timing.
        if method != 'Apikey' or not hmac.compare_digest(auth_token, token):
            file_transfers_log.warning(f'Token authentication error for a file upload from {account}')
            raise ApiTokenAuthError()
        file_transfers_log.info(f'File upload from {account} authorised by API token')

    def _check_receiver(self, account):
        if account is None:
            raise Exception("Receiver account for file upload not found")

    def _check_sender(self, account, transfer_data):
        if account is None:
            transfer_data.update_path_for_receiver()
            raise Exception("Sender account for file upload not found")

    def _handle_lookup_result(self, result, transfer_data, connection):
        failure = next((value for (success, value) in result if success is not True and value.check(StorageError)), None)
        if failure is not None:
            file_transfers_log.warning('File upload rejected: message storage unavailable')
            failure.raiseException()  # answered 503 by storage_error
        reject_session = all([success is not True for (success, value) in result])
        if reject_session:
            self._reject_upload("Sender and receiver accounts for file upload were not found")
            return

        file_transfers_log.info('File upload from {sender.uri} to {receiver.uri} will be saved to {path}/{filename}'.format(**transfer_data.__dict__))
        return self._accept_upload(transfer_data, connection)

    def _reject_upload(self, error):
        file_transfers_log.warning(f'File upload rejected: {error}')
        raise NotFound()

    def _accept_upload(self, transfer_data, connection):
        makedirs(transfer_data.path)
        with open(transfer_data.full_path, 'wb') as output_file:
            copyfileobj(transfer_data.content, output_file)

        part_size = 64 * 1024
        sha1 = hashlib.sha1()

        with open(transfer_data.full_path, 'rb') as f:
            while True:
                data = f.read(part_size)
                if not data:
                    break
                sha1.update(data)

        file_selector = FileSelector.for_file(transfer_data.full_path)
        file_selector.hash = sha1

        metadata = sylkrtc.TransferredFile(**transfer_data.__dict__, hash=file_selector.hash)

        meta_filepath = os.path.join(transfer_data.path, f'meta-{metadata.filename}')

        try:
            with open(meta_filepath, 'w+') as output_file:
                output_file.write(json.dumps(metadata.__data__))
        except (OSError, IOError):
            file_transfers_log.warning('Could not save metadata %s' % meta_filepath)

        FileLocations().stored(metadata)

        message_handler = MessageHandler()
        payload = transfer_data.cpim_message_payload(metadata)
        message_handler.outgoing_message_to_self(f'sip:{metadata.receiver.uri}', payload, content_type='message/cpim', identity=f'sip:{metadata.sender.uri}')

        xml_payload = transfer_data.cpim_rcsfthttp_message_payload(metadata)
        message_handler.outgoing_replicated_message(f'sip:{metadata.receiver.uri}', xml_payload, content_type='message/cpim', identity=f'sip:{metadata.sender.uri}')
        message_handler.outgoing_message(f'sip:{metadata.receiver.uri}', xml_payload, content_type='message/cpim', identity=f'sip:{metadata.sender.uri}')

        if not metadata.filename.endswith('.asc'):
            message_handler.outgoing_replicated_message(f'sip:{metadata.receiver.uri}', transfer_data.message_payload, content_type='text/plain', identity=f'sip:{metadata.sender.uri}', extra_headers=[Header(SIP_ONLY_HEADER, 'yes')])
            message_handler.outgoing_message(f'sip:{metadata.receiver.uri}', transfer_data.message_payload, content_type='text/plain', identity=f'sip:{metadata.sender.uri}', extra_headers=[Header(SIP_ONLY_HEADER, 'yes')])

        return "OK"

    def verify_api_token(self, request, account, msg_id, token=None):
        # print(msg_id)
        # return self.get_account_messages(request, account)
        if token:
            auth_headers = request.requestHeaders.getRawHeaders('Authorization', default=None)
            if auth_headers:
                try:
                    method, auth_token = auth_headers[0].split()
                except ValueError:
                    messaging_log.warning(f'Authorization headers is not correct for message history request for {account}, it should be in the format: Apikey [TOKEN]')
            else:
                messaging_log.warning(f'Authorization headers missing on message history request for {account}')

            if not auth_headers or method != 'Apikey' or auth_token != token:
                #log.warning(f'Token authentication error for {account}')
                raise ApiTokenAuthError()
            else:
                self._device_seen(request, account)
                return self.get_account_messages(request, account, msg_id)
        else:
            messaging_log.debug(f'Token not found for {account}')
            raise ApiTokenAuthError()

    def tokenError(self, error, request):
        raise ApiTokenAuthError()

    def get_account_messages(self, request, account, msg_id=None):
        # Demoted to .debug — fired on every history pull from every
        # client and was originally added while wiring up the message
        # storage endpoint. Re-enable by flipping to .info when
        # troubleshooting the history HTTP path.
        messaging_log.debug(f'Returning message history for {account}')
        account = account.lower()
        storage = MessageStorage()
        since = request.args.get(b'since', [None])[0]
        if since is not None:
            since = since.decode() if isinstance(since, bytes) else since
        content_types = self._history_content_types(request)
        messages = storage[[account, msg_id, since]]
        request.setHeader('Content-Type', 'application/json')
        if isinstance(messages, defer.Deferred):
            return messages.addCallback(lambda result: self._history_page(request, account, result, content_types))

    @staticmethod
    def _history_content_types(request):
        # ?content_type=message/imdn&content_type=application/sylk-location-sharing (or comma
        # separated): only the entries of these content types. None (no argument): all of them.
        values = request.args.get(b'content_type') or []
        content_types = set()
        for value in values:
            value = value.decode() if isinstance(value, bytes) else str(value)
            content_types.update(part.strip().lower() for part in value.split(',') if part.strip())
        return content_types or None

    @staticmethod
    def _history_page(request, account, result, content_types=None):
        # the entries after the cursor, of the content types asked for (all when none were): the
        # cursor of the next page is the last entry returned, whatever its type, so paging is unchanged.
        # A page of at most 5000; X-Sylk-Journal-Remaining is how many there are from this page on
        # (this page included), so a client can show its progress against the total
        if content_types is not None:
            def content_type(message):
                value = message.get('content_type') if isinstance(message, dict) else getattr(message, 'content_type', None)
                return str(value or '').lower()
            unfiltered = len(result)
            result = [message for message in result if content_type(message) in content_types]
            messaging_log.info(f'Message history for {account}: {len(result)} of {unfiltered} entries after the cursor are of the content types asked for '
                     f'({", ".join(sorted(content_types))}), {min(len(result), 5000)} returned')
        request.setHeader('X-Sylk-Journal-Remaining', str(len(result)))
        return json.dumps(sylkrtc.MessageHistoryData(account=account, messages=result[:5000]).__data__)

    @app.handle_errors(ApiTokenAuthError)
    def auth_error(self, request, failure):
        request.setResponseCode(401)
        return b'Unauthorized'

    @app.handle_errors(StorageError)
    def storage_error(self, request, failure):
        # the cause is logged where it happened
        log.warning(f'{request.method.decode()} {request.uri.decode()} answered 503: message storage unavailable')
        request.setResponseCode(503)
        request.setHeader('Retry-After', '30')
        return b'Message storage unavailable'

    @app.route('/messages/history/<string:account>', methods=['OPTIONS', 'GET'])
    @app.route('/messages/history/<string:account>/<string:msg_id>', methods=['OPTIONS', 'GET'])
    def messages(self, request, account, msg_id=None):
        storage = MessageStorage()
        token = storage.get_account_token(account)
        if isinstance(token, defer.Deferred):
            token.addCallback(lambda result: self.verify_api_token(request, account, msg_id, result))
            return token
        else:
            return self.verify_api_token(request, account, msg_id, token)

    # Remove messages of the account by id: {"ids": [...], "progress": N}.
    # No tombstone, no notification. With progress, the answer is JSON lines
    # {"done", "removed", "total"} every N ids, then {"ok", "requested", "removed"}.
    MAX_REMOVE_IDS = 1000

    @app.route('/messages/history/<string:account>/remove', methods=['POST'])
    def remove_messages(self, request, account):
        storage = MessageStorage()
        token = storage.get_account_token(account)
        if isinstance(token, defer.Deferred):
            token.addCallback(lambda result: self._remove_messages(request, account, result))
            return token
        else:
            return self._remove_messages(request, account, token)

    def _remove_messages(self, request, account, token):
        auth_headers = request.requestHeaders.getRawHeaders('Authorization', default=None)
        try:
            method, auth_token = auth_headers[0].split()
        except (TypeError, IndexError, ValueError):
            method = auth_token = None
        if not token or method != 'Apikey' or auth_token != token:
            raise ApiTokenAuthError()
        request.setHeader('Content-Type', 'application/json')
        account = account.strip().lower()
        raw = request.content.read() if request.content else b''
        try:
            payload = json.loads(raw.decode('utf-8')) if raw else {}
        except (UnicodeDecodeError, ValueError):
            payload = None
        ids = payload.get('ids') if isinstance(payload, dict) else None
        if not isinstance(ids, list) or not all(isinstance(message_id, str) and message_id for message_id in ids):
            request.setResponseCode(400)
            return json.dumps({'ok': False, 'error': 'ids must be a list of message ids'})
        ids = list(dict.fromkeys(ids))
        if len(ids) > self.MAX_REMOVE_IDS:
            request.setResponseCode(400)
            return json.dumps({'ok': False, 'error': f'at most {self.MAX_REMOVE_IDS} ids per request', 'max': self.MAX_REMOVE_IDS})

        every = payload.get('progress')
        stream = isinstance(every, int) and not isinstance(every, bool) and every > 0
        request_id = str(payload.get('request_id') or uuid.uuid4())[:64]
        messaging_log.info(f'Bulk removal {request_id} of {len(ids)} messages requested for {account} from {request.getClientIP()}')
        gone = []
        progress = None
        if stream:
            request.setHeader('Content-Type', 'application/x-ndjson')
            request.notifyFinish().addBoth(lambda result: gone.append(True))

            def write_progress(done, removed):
                if not gone:
                    request.write(json.dumps({'done': done, 'removed': removed, 'total': len(ids)}).encode() + b'\n')

            def progress(done, removed):
                reactor.callFromThread(write_progress, done, removed)

        def done(result):
            removed, files = result
            messaging_log.info(f'Bulk removal {request_id} for {account} done: {len(removed)} of {len(ids)} messages removed, {files} transfer folders removed'
                     + (', stopped by the client' if gone and len(removed) < len(ids) else ''))
            result = json.dumps({'ok': True, 'requested': len(ids), 'removed': removed})
            return result + '\n' if stream else result

        removed = defer.maybeDeferred(MessageStorage().removeMessages, account, ids, progress=progress,
                                      every=every if stream else 100, should_stop=lambda: bool(gone))
        removed.addCallback(done)
        return removed

    # The journal of an account at a glance, without downloading it: how many
    # entries, of which content types, in and out, the oldest and the newest.
    # Authorised by the account API token like the history; no content leaves.
    @app.route('/messages/summary/<string:account>', methods=['OPTIONS', 'GET'])
    def messages_summary(self, request, account):
        self._storage_cors(request)
        if request.method == b'OPTIONS':
            return b''
        try:
            account = account_storage.normalize_account(account)
        except account_storage.InvalidName:
            request.setResponseCode(400)
            return json.dumps({'ok': False, 'error': 'invalid account'})
        deferred = defer.maybeDeferred(MessageStorage().get_account_token, account)
        deferred.addCallback(lambda token: self._check_api_token(request, account, token))
        deferred.addCallback(lambda _: self._device_seen(request, account))
        content_types = self._history_content_types(request)       # ?content_type=..., as for the history
        deferred.addCallback(lambda _: threads.deferToThread(self._journal_summary, account, content_types))
        deferred.addCallback(lambda result: self._json_response(request, result))

        def failed(failure):
            if failure.check(ApiTokenAuthError):
                request.setResponseCode(401)
                request.setHeader('Content-Type', 'application/json')
                return json.dumps({'ok': False, 'error': 'unauthorized'})
            log.error(f'Journal summary of {account} failed: {failure.getErrorMessage()}')
            request.setResponseCode(500)
            request.setHeader('Content-Type', 'application/json')
            return json.dumps({'ok': False, 'error': 'internal error'})
        deferred.addErrback(failed)
        return deferred

    @staticmethod
    def _journal_summary(account, content_types=None):
        """In a thread: {account, backend, content_types, total, oldest, newest, conversations,
        by_type: {content type: {total, in, out}}, by_contact: {contact: {total, in, out}}}, of the
        entries of the content types given (all when None). Only the columns needed are read."""
        use_cassandra = CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points
        if use_cassandra:
            from .models.storage.cassandra import ChatMessage
            rows = ChatMessage.objects(ChatMessage.account == account).only(
                ['contact', 'created_at', 'direction', 'content_type']).limit(None)
            get = lambda row, name: getattr(row, name, None)
        else:
            try:
                path = os.path.join(FileStorageConfig.storage_dir.normalized, 'conversations',
                                    account[0], '{}_messages.json'.format(account))
                with open(path) as f:
                    rows = json.load(f)
            except (OSError, IOError, ValueError):
                rows = []
            get = lambda row, name: row.get(name) if isinstance(row, dict) else None
        total, by_type, by_contact = 0, {}, {}
        oldest = newest = None
        for row in rows:
            content_type = (get(row, 'content_type') or 'unknown').lower()
            if content_types is not None and content_type not in content_types:
                continue
            total += 1
            direction = 'out' if get(row, 'direction') == 'outgoing' else 'in'
            entry = by_type.setdefault(content_type, {'total': 0, 'in': 0, 'out': 0})
            entry['total'] += 1
            entry[direction] += 1
            contact = (get(row, 'contact') or '').strip().lower() or 'unknown'
            entry = by_contact.setdefault(contact, {'total': 0, 'in': 0, 'out': 0})
            entry['total'] += 1
            entry[direction] += 1
            created = get(row, 'created_at')
            if hasattr(created, 'isoformat'):
                if created.tzinfo is None:
                    created = created.replace(tzinfo=datetime.timezone.utc)     # Cassandra hands back naive UTC
                created = created.isoformat()
            else:
                created = str(created or '')
            if created:
                oldest = created if oldest is None or created < oldest else oldest
                newest = created if newest is None or created > newest else newest
        return {'account': account, 'backend': 'cassandra' if use_cassandra else 'file',
                'content_types': sorted(content_types) if content_types is not None else None, 'total': total,
                'oldest': oldest, 'newest': newest, 'conversations': len(by_contact),
                'by_type': dict(sorted(by_type.items(), key=lambda item: -item[1]['total'])),
                'by_contact': dict(sorted(by_contact.items(), key=lambda item: -item[1]['total']))}

    # The account's files in the file-transfer store, without downloading them:
    # what it sent (kept under its own sender folders) and what it received
    # (under the folders of the senders), by type, size and age, and when the
    # housekeeper removes them. Authorised by the account API token.
    @app.route('/transfers/summary/<string:account>', methods=['OPTIONS', 'GET'])
    def transfers_summary(self, request, account):
        self._storage_cors(request)
        if request.method == b'OPTIONS':
            return b''
        try:
            account = account_storage.normalize_account(account)
        except account_storage.InvalidName:
            request.setResponseCode(400)
            return json.dumps({'ok': False, 'error': 'invalid account'})
        deferred = defer.maybeDeferred(MessageStorage().get_account_token, account)
        deferred.addCallback(lambda token: self._check_api_token(request, account, token))
        deferred.addCallback(lambda _: self._device_seen(request, account))
        deferred.addCallback(lambda _: threads.deferToThread(self._transfers_summary, account))
        deferred.addCallback(lambda result: self._json_response(request, result))

        def failed(failure):
            request.setHeader('Content-Type', 'application/json')
            if failure.check(ApiTokenAuthError):
                request.setResponseCode(401)
                return json.dumps({'ok': False, 'error': 'unauthorized'})
            log.error(f'File transfer summary of {account} failed: {failure.getErrorMessage()}')
            request.setResponseCode(500)
            return json.dumps({'ok': False, 'error': 'internal error'})
        deferred.addErrback(failed)
        return deferred

    def _transfers_summary(self, account):
        """In a thread: {account, sent, received, expiry}; sent and received are {files, bytes,
        oldest, newest (ISO, UTC), by_type: {audio|image|video|file: {files, bytes}},
        contacts: [{contact, files, bytes}] (the largest first)}."""
        # the file-transfer store's helpers are the admin pages' (AdminWebHandler)
        root = GeneralConfig.file_transfer_dir.normalized
        names = {account, AdminWebHandler._hash_uri(account), AdminWebHandler._hash_uri('sip:' + account)}

        def tally():
            return {'files': 0, 'bytes': 0, 'oldest': None, 'newest': None,
                    'by_type': {transfer_type: {'files': 0, 'bytes': 0} for transfer_type in AdminWebHandler.TRANSFER_TYPES},
                    'contacts': {}}

        def add(result, contact, folder):
            # folder: <contact>/ under a sender, holding <transfer id>/<file>
            for dirpath, dirnames, filenames in os.walk(folder):
                for filename in filenames:
                    try:
                        info = os.stat(os.path.join(dirpath, filename))
                    except OSError:
                        continue
                    result['files'] += 1
                    result['bytes'] += info.st_size
                    kind = AdminWebHandler._transfer_type(None, filename)
                    result['by_type'][kind]['files'] += 1
                    result['by_type'][kind]['bytes'] += info.st_size
                    entry = result['contacts'].setdefault(contact, {'contact': contact, 'files': 0, 'bytes': 0})
                    entry['files'] += 1
                    entry['bytes'] += info.st_size
                    stamp = info.st_mtime
                    result['oldest'] = stamp if result['oldest'] is None else min(result['oldest'], stamp)
                    result['newest'] = stamp if result['newest'] is None else max(result['newest'], stamp)

        sent, received = tally(), tally()
        try:
            letters = os.listdir(root)
        except OSError:
            letters = []
        for letter in letters:
            try:
                senders = os.listdir(os.path.join(root, letter))
            except OSError:
                continue
            for sender in senders:
                base = os.path.join(root, letter, sender)
                if sender in names:
                    try:
                        receivers = os.listdir(base)
                    except OSError:
                        continue
                    for receiver in receivers:
                        add(sent, receiver, os.path.join(base, receiver))
                else:
                    for name in names:
                        folder = os.path.join(base, name)
                        if os.path.isdir(folder):
                            add(received, sender, folder)

        def finish(result):
            for name in ('oldest', 'newest'):
                if result[name] is not None:
                    result[name] = datetime.datetime.fromtimestamp(result[name], datetime.timezone.utc).isoformat()
            result['contacts'] = sorted(result['contacts'].values(), key=lambda entry: -entry['bytes'])[:20]
            return result

        days = GeneralConfig.filetransfer_expire_days
        return {'account': account, 'sent': finish(sent), 'received': finish(received),
                'expiry': {'large_bytes': 50 * 1024 * 1024, 'large_days': days, 'days': 2 * days}}

    # Private per-account object storage (see account_storage.py), authorised
    # by the account API token. Changes are announced to the account devices
    # with an application/sylk-storage-changed MESSAGE.
    STORAGE_CHANGED_CONTENT_TYPE = 'application/sylk-storage-changed'

    @staticmethod
    def _storage_cors(request):
        request.setHeader('Access-Control-Allow-Origin', '*')
        request.setHeader('Access-Control-Allow-Methods', 'GET, HEAD, PUT, DELETE, OPTIONS')
        request.setHeader('Access-Control-Allow-Headers', 'content-type, authorization, if-match, if-none-match, x-sylk-device-id, x-sylk-device-name')
        request.setHeader('Access-Control-Expose-Headers', 'etag, content-length, content-type, x-sylk-device-id, x-sylk-device-name')

    @staticmethod
    def _check_api_token(request, account, token):
        auth_headers = request.requestHeaders.getRawHeaders('Authorization', default=None)
        try:
            method, auth_token = auth_headers[0].split()
        except (TypeError, IndexError, ValueError):
            method = auth_token = None
        if not token or method != 'Apikey' or not hmac.compare_digest(auth_token, token):
            log.warning(f'Token authentication error for account storage request from {account}')
            raise ApiTokenAuthError()

    @staticmethod
    def _storage_failure(failure, request):
        errors = {ApiTokenAuthError: (401, 'unauthorized'),
                  account_storage.InvalidName: (400, None),
                  account_storage.Forbidden: (403, None),
                  account_storage.NotFound: (404, 'not found'),
                  account_storage.PreconditionFailed: (412, 'precondition failed'),
                  account_storage.TooLarge: (413, None),
                  account_storage.QuotaExceeded: (507, 'account storage quota exceeded')}
        for error_type, (code, message) in errors.items():
            if failure.check(error_type):
                break
        else:
            log.error(f'Account storage request {request.method.decode()} {request.uri.decode()} failed: {failure.getErrorMessage()}')
            code, message = 500, 'internal error'
        request.setResponseCode(code)
        request.setHeader('Content-Type', 'application/json')
        return json.dumps({'ok': False, 'error': message or str(failure.value)})

    def _storage_request(self, request, account, operation, render):
        """Authorise, run operation(storage, account) in a thread, then render(result) in the reactor."""
        self._storage_cors(request)
        if request.method == b'OPTIONS':
            return b''
        if not AccountStorageConfig.enabled:
            raise NotFound()
        try:
            account = account_storage.normalize_account(account)
        except account_storage.InvalidName as e:
            return self._storage_failure(Failure(e), request)
        deferred = defer.maybeDeferred(MessageStorage().get_account_token, account)
        deferred.addCallback(lambda token: self._check_api_token(request, account, token))
        deferred.addCallback(lambda _: self._device_seen(request, account))
        deferred.addCallback(lambda _: threads.deferToThread(operation, AccountStorage(), account))
        deferred.addCallback(render)
        deferred.addErrback(self._storage_failure, request)
        return deferred

    @staticmethod
    def _device_name(request):
        """X-Sylk-Device-Name: UTF-8, percent-encoded (a header is latin-1), e.g. Blink%20on%20Adri%C3%A1n's%20Mac."""
        value = request.getHeader('X-Sylk-Device-Name')
        return account_storage.normalize_device_name(urllib.parse.unquote(value)) if value else None

    def _device_seen(self, request, account):
        """A request with a valid token: the device that sent it used the account (devices.py).
        Only a device that names itself (X-Sylk-Device-Id) is recorded here."""
        device_id = request.getHeader('X-Sylk-Device-Id')
        if device_id:
            # the client's SIP/WebRTC user agent in X-Sylk-User-Agent; never User-Agent, over HTTP
            # that is its HTTP library's (python-requests, Python-urllib)
            user_agent = request.getHeader('X-Sylk-User-Agent')
            peer = request.getClientAddress()
            devices.seen(account, device_id, self._device_name(request), user_agent,
                         devices.forwarded_ip(request.getHeader('X-Forwarded-For'), getattr(peer, 'host', None)), 'https')

    def _storage_changed(self, request, account, namespace, object_id, op, meta):
        account_storage.announce_change(account, namespace, object_id, op, meta,
                                        request.getHeader('X-Sylk-Device-Id'), self._device_name(request))

    @staticmethod
    def _storage_writer(namespace, device_id, device_name):
        # A change of the private key must be traceable to the device that made it
        if namespace not in account_storage.RESERVED_NAMESPACES:
            return ''
        return f' by {account_storage.writer(device_id, device_name)}'

    @staticmethod
    def _json_response(request, data, code=200):
        request.setResponseCode(code)
        request.setHeader('Content-Type', 'application/json')
        request.setHeader('Cache-Control', 'private, no-cache')
        return json.dumps(data)

    @app.route('/storage/<string:account>', methods=['OPTIONS', 'GET'])
    def storage_namespaces(self, request, account):
        return self._storage_request(request, account,
                                     lambda storage, account: storage.namespaces(account),
                                     lambda result: self._json_response(request, result))

    @app.route('/storage/<string:account>/<string:namespace>', methods=['OPTIONS', 'GET'])
    def storage_index(self, request, account, namespace):
        return self._storage_request(request, account,
                                     lambda storage, account: storage.index(account, namespace),
                                     lambda result: self._json_response(request, result))

    @app.route('/storage/<string:account>/<string:namespace>/<string:object_id>', methods=['OPTIONS', 'GET', 'HEAD', 'PUT', 'DELETE'])
    def storage_object(self, request, account, namespace, object_id):
        method = request.method.upper()

        if method in (b'GET', b'HEAD'):
            def render(result):
                meta, data = result
                request.setHeader('ETag', f'"{meta["etag"]}"')
                request.setHeader('Cache-Control', 'private, no-cache')
                if meta.get('device_id'):
                    request.setHeader('X-Sylk-Device-Id', meta['device_id'])
                if meta.get('device_name'):
                    request.setHeader('X-Sylk-Device-Name', urllib.parse.quote(meta['device_name'], safe=" '()"))
                if account_storage.etag_matches(request.getHeader('If-None-Match'), meta['etag']):
                    request.setResponseCode(304)
                    return b''
                request.setHeader('Content-Type', meta['content_type'])
                return data
            return self._storage_request(request, account, lambda storage, account: storage.get(account, namespace, object_id), render)

        if method == b'PUT':
            try:
                account_storage.check_client_write(namespace)
            except account_storage.Forbidden as e:
                self._storage_cors(request)
                return self._storage_failure(Failure(e), request)
            length = request.getHeader('Content-Length')
            if length is not None and length.isdigit() and int(length) > AccountStorageConfig.max_object_size:
                self._storage_cors(request)
                return self._storage_failure(Failure(account_storage.TooLarge(f'object larger than {AccountStorageConfig.max_object_size} bytes')), request)
            data = request.content.read() if request.content else b''
            content_type = request.getHeader('Content-Type')
            if_match = request.getHeader('If-Match')
            if_none_match = request.getHeader('If-None-Match')
            device_id = request.getHeader('X-Sylk-Device-Id')
            device_name = self._device_name(request)

            def put(storage, account):
                return account, storage.put(account, namespace, object_id, data, content_type,
                                            if_match=if_match, if_none_match=if_none_match, device_id=device_id, device_name=device_name)

            def render(result):
                normalized, (meta, created) = result
                log.info(f'Account storage: {normalized} {"created" if created else "updated"} {namespace}/{object_id} ({meta["size"]} bytes){self._storage_writer(namespace, device_id, device_name)}')
                self._storage_changed(request, normalized, namespace, object_id, 'put', meta)
                request.setHeader('ETag', f'"{meta["etag"]}"')
                return self._json_response(request, meta, 201 if created else 200)
            return self._storage_request(request, account, put, render)

        if method == b'DELETE':
            if_match = request.getHeader('If-Match')

            def delete(storage, account):
                return account, storage.delete(account, namespace, object_id, if_match=if_match)

            def render(result):
                normalized, meta = result
                log.info(f'Account storage: {normalized} removed {namespace}/{object_id}{self._storage_writer(namespace, request.getHeader("X-Sylk-Device-Id"), self._device_name(request))}')
                self._storage_changed(request, normalized, namespace, object_id, 'delete', meta)
                request.setResponseCode(204)
                return b''
            return self._storage_request(request, account, delete, render)

        return self._storage_request(request, account, None, None)

    # Temporary call links (call_links.py), authorised by the account API token

    @staticmethod
    def _call_links_cors(request):
        request.setHeader('Access-Control-Allow-Origin', '*')
        request.setHeader('Access-Control-Allow-Methods', 'GET, POST, PUT, PATCH, DELETE, OPTIONS')
        request.setHeader('Access-Control-Allow-Headers', 'content-type, authorization, x-sylk-device-id, x-sylk-device-name')

    @staticmethod
    def _call_links_failure(failure, request):
        errors = {ApiTokenAuthError: (401, 'unauthorized'),
                  account_storage.InvalidName: (400, None),
                  call_links.InvalidRequest: (400, None),
                  call_links.NotFound: (404, 'not found'),
                  call_links.LimitExceeded: (409, None)}
        for error_type, (code, message) in errors.items():
            if failure.check(error_type):
                break
        else:
            log.error(f'Call links request {request.method.decode()} {request.uri.decode()} failed: {failure.getErrorMessage()}')
            code, message = 500, 'internal error'
        request.setResponseCode(code)
        request.setHeader('Content-Type', 'application/json')
        return json.dumps({'ok': False, 'error': message or str(failure.value)})

    @staticmethod
    def _call_links_body(request):
        try:
            body = json.loads((request.content.read() if request.content else b'') or b'{}')
        except ValueError:
            raise call_links.InvalidRequest('the body is not JSON')
        if not isinstance(body, dict):
            raise call_links.InvalidRequest('the body is not a JSON object')
        return body

    def _call_links_request(self, request, account, operation, render):
        self._call_links_cors(request)
        if request.method == b'OPTIONS':
            return b''
        if not CallLinksConfig.enabled:
            raise NotFound()
        try:
            account = account_storage.normalize_account(account)
        except account_storage.InvalidName as e:
            return self._call_links_failure(Failure(e), request)
        deferred = defer.maybeDeferred(MessageStorage().get_account_token, account)
        deferred.addCallback(lambda token: self._check_api_token(request, account, token))
        deferred.addCallback(lambda _: self._device_seen(request, account))
        deferred.addCallback(lambda _: threads.deferToThread(operation, call_links.CallLinks(), account))
        deferred.addCallback(render)
        deferred.addErrback(self._call_links_failure, request)
        return deferred

    @staticmethod
    def _call_link_log(account, op, link, request):
        expires = datetime.datetime.fromtimestamp(link['expires'] / 1000, datetime.timezone.utc).isoformat(timespec='minutes')
        writer = account_storage.writer(request.getHeader('X-Sylk-Device-Id'), WebRTCGatewayWeb._device_name(request))
        log.info(f'Call links: {account} {op} link {link["id"]} ({link["name"]}) valid until {expires} by {writer}')

    @app.route('/call-links/<string:account>', methods=['OPTIONS', 'GET', 'POST'])
    def call_links_list(self, request, account):
        if request.method == b'POST':
            try:
                body = self._call_links_body(request)
            except call_links.CallLinkError as e:
                self._call_links_cors(request)
                return self._call_links_failure(Failure(e), request)
            device_id, device_name = request.getHeader('X-Sylk-Device-Id'), self._device_name(request)

            def create(links, account):
                return account, links.create(account, body.get('name'), body.get('expires'), device_id, device_name)

            def render(result):
                account, link = result
                self._call_link_log(account, 'created', link, request)
                return self._json_response(request, link, 201)
            return self._call_links_request(request, account, create, render)

        return self._call_links_request(request, account,
                                        lambda links, account: {'account': account, 'links': links.list(account)},
                                        lambda result: self._json_response(request, result))

    @app.route('/call-links/<string:account>/login', methods=['OPTIONS', 'POST'])
    def call_links_login(self, request, account):
        # SIP credentials for the API token, for a page opened without one (sip_login.py)
        self._call_links_cors(request)
        request.setHeader('Cache-Control', 'no-store')
        if request.method == b'OPTIONS':
            return b''
        if not CallLinksConfig.enabled:
            raise NotFound()
        try:
            body = self._call_links_body(request)
        except call_links.CallLinkError as e:
            return self._json_response(request, {'ok': False, 'error': str(e)}, 400)
        peer = request.getClientAddress()
        address = devices.forwarded_ip(request.getHeader('X-Forwarded-For'), getattr(peer, 'host', None))

        def done(token):
            answer = {'ok': True, 'account': account.strip().lower(), 'token': token}
            if CallLinksConfig.public_url:
                answer['base'] = CallLinksConfig.public_url.rstrip('/')
            return self._json_response(request, answer)

        def failed(failure):
            if failure.check(TooManyAttempts):
                return self._json_response(request, {'ok': False, 'error': str(failure.value)}, 429)
            if failure.check(LoginError):
                code = 401 if 'wrong' in str(failure.value) else 400 if 'invalid' in str(failure.value) or 'not allowed' in str(failure.value) else 502
                return self._json_response(request, {'ok': False, 'error': str(failure.value)}, code)
            log.error(f'SIP login for {account} failed: {failure.getErrorMessage()}')
            return self._json_response(request, {'ok': False, 'error': 'internal error'}, 500)
        deferred = sip_login().login(account, body.get('ha1'), address)
        deferred.addCallbacks(done, failed)
        return deferred

    @app.route('/call-links/<string:account>/<string:link_id>', methods=['OPTIONS', 'PUT', 'PATCH', 'DELETE'])
    def call_link(self, request, account, link_id):
        if request.method == b'DELETE':
            def delete(links, account):
                return account, links.delete(account, link_id)

            def render(result):
                account, link = result
                self._call_link_log(account, 'removed', link, request)
                request.setResponseCode(204)
                return b''
            return self._call_links_request(request, account, delete, render)

        if request.method in (b'PUT', b'PATCH'):
            try:
                body = self._call_links_body(request)
            except call_links.CallLinkError as e:
                self._call_links_cors(request)
                return self._call_links_failure(Failure(e), request)

            def update(links, account):
                return account, links.update(account, link_id, name=body.get('name'), expires=body.get('expires'))

            def render(result):
                account, link = result
                self._call_link_log(account, 'updated', link, request)
                return self._json_response(request, link)
            return self._call_links_request(request, account, update, render)

        return self._call_links_request(request, account, None, None)

    # Push proxy: mirrors the push server's API and relays to it. POST/DELETE
    # on /v2/tokens/<account> add and remove a device token. The
    # /push/auth/<secret>/ variant carries the shared secret in the URL for
    # clients that cannot set headers. See push_proxy.py.

    @app.route('/push/v2/tokens/<string:account>/push', methods=['POST'])
    @app.route('/push/v2/tokens/<string:account>/push/<string:device_id>', methods=['POST'])
    def push_proxy(self, request, account, device_id=None):
        return self._push_proxy_response(request, account, device_id, None)

    @app.route('/push/v2/tokens/<string:account>', methods=['POST', 'DELETE'])
    def push_proxy_token(self, request, account):
        return self._push_proxy_response(request, account, None, None, token_request=True)

    @app.route('/push/auth/<string:secret>/v2/tokens/<string:account>/push', methods=['POST'])
    @app.route('/push/auth/<string:secret>/v2/tokens/<string:account>/push/<string:device_id>', methods=['POST'])
    def push_proxy_with_secret(self, request, secret, account, device_id=None):
        return self._push_proxy_response(request, account, device_id, secret)

    @app.route('/push/auth/<string:secret>/v2/tokens/<string:account>', methods=['POST', 'DELETE'])
    def push_proxy_token_with_secret(self, request, secret, account):
        return self._push_proxy_response(request, account, None, secret, token_request=True)

    @staticmethod
    def _push_proxy_response(request, account, device_id, secret, token_request=False):
        request.setHeader('Content-Type', 'application/json')
        code, body = PushProxy().handle(request, account, device_id, path_secret=secret,
                                        token_request=token_request)
        request.setResponseCode(code)
        return json.dumps(body)


class WebHandler(object):
    def __init__(self):
        self.backend = None
        self.factory = None
        self.resource = None
        self.web = None

    def start(self):
        ws_url = 'ws' + server.url[4:] + '/webrtcgateway/ws'
        self.factory = SylkWebSocketServerFactory(ws_url, protocols=[SYLK_WS_PROTOCOL], server='SylkServer/%s' % sylk_version)
        self.factory.setProtocolOptions(allowedOrigins=GeneralConfig.web_origins,
                                        allowNullOrigin=GeneralConfig.web_origins == ['*'],
                                        autoPingInterval=GeneralConfig.websocket_ping_interval,
                                        autoPingTimeout=GeneralConfig.websocket_ping_interval/2)

        self.web = WebRTCGatewayWeb(self.factory)
        server.register_resource(b'webrtcgateway', self.web.resource)

        log.info('WebSocket handler started at %s' % ws_url)

        push_proxy = PushProxy()
        push_proxy.start()
        if push_proxy.enabled:
            error = push_proxy.configuration_error()
            if error is None:
                log.info('Push proxy started at %s/webrtcgateway/push, relaying to %s' %
                         (server.url, push_proxy.base_url))
            else:
                log.error('Push proxy enabled but not usable: %s' % error)

        log.info('Allowed web origins: %s' % ', '.join(GeneralConfig.web_origins))
        log.info('Allowed SIP domains: %s' % ', '.join(GeneralConfig.sip_domains))
        log.info('Using Janus API: %s' % JanusConfig.api_url)

        self.backend = JanusBackend()
        self.backend.start()

        Metrics().start()

    def stop(self):
        if self.factory is not None:
            for conn in self.factory.connections.copy():
                conn.dropConnection(abort=True)
            self.factory = None
        if self.backend is not None:
            self.backend.stop()
            self.backend = None
        PushProxy().stop()
        Metrics().stop()


# TODO: This implementation is a prototype.  Moving forward it probably makes sense to provide admin API
# capabilities for other applications too.  This could be done in a number of ways:
#
# * On the main web server, under a /admin/ parent route.
# * On a separate web server, which could listen on a different IP and port.
#
# In either case, HTTPS aside, a token based authentication mechanism would be desired.
# Which one is best is not 100% clear at this point.

class AuthError(Exception): pass


@implementer(IObserver)
class AdminWebHandler(object, metaclass=Singleton):
    app = Klein()

    def __init__(self):
        self.listener = None
        # Klein resource served at /webrtcgateway/admin on the built-in
        # web server when http(s)_management_interface is set to
        # 'builtin_webserver'. None means the mount is inactive (the
        # public /admin route answers 404).
        self.builtin_resource = None
        # Active /rooms/events SSE clients (Twisted Request objects).
        self._event_subscribers = set()
        # Valid browser login sessions: token -> {'username', 'created'}.
        # Populated by /login, consumed by _check_auth, cleared by /logout.
        self._auth_tokens = {}
        # All active listeners (plain HTTP + optional HTTPS), closed in stop().
        self._listeners = []
        # Subscribe to videoroom lifecycle notifications fired by
        # VideoroomContainer.add / .remove / .clear in factory.py.
        nc = NotificationCenter()
        nc.add_observer(self, name='VideoroomCreated')
        nc.add_observer(self, name='VideoroomDestroyed')

    def handle_notification(self, notification):
        kind = {
            'VideoroomCreated': 'room-created',
            'VideoroomDestroyed': 'room-destroyed',
        }.get(notification.name)
        if kind is None:
            return
        payload = {
            'type': kind,
            'uri': notification.data.uri,
            'janus_room_id': notification.data.janus_room_id,
            'stereo': bool(getattr(notification.data, 'stereo', False)),
        }
        line = ('data: ' + json.dumps(payload) + '\n\n').encode('utf-8')
        for req in list(self._event_subscribers):
            try:
                req.write(line)
            except Exception:
                self._event_subscribers.discard(req)

    def start(self):
        site = Site(self.app.resource())
        site.noisy = False
        self._listeners = []

        http_iface = GeneralConfig.http_management_interface
        https_iface = GeneralConfig.https_management_interface

        # 'builtin_webserver' keyword: mount the admin API on the main
        # SylkServer web server at /webrtcgateway/admin instead of (or in
        # addition to) running standalone listeners. The main server
        # decides the scheme (HTTPS when it has a certificate, HTTP
        # otherwise), so the keyword means the same thing on either
        # setting. The built-in web server is typically public, so the
        # mount is refused unless authentication is configured.
        if BUILTIN_WEBSERVER in (http_iface, https_iface):
            auth_configured = bool(GeneralConfig.http_management_auth_secret
                                   or (GeneralConfig.http_management_admin_username
                                       and GeneralConfig.http_management_admin_password))
            if auth_configured:
                self.builtin_resource = self.app.resource()
                log.info('Admin web handler mounted on the built-in web server at %s/webrtcgateway/admin' % server.url)
            else:
                log.error('Admin web: refusing to mount the admin API on the '
                          'built-in web server without authentication; set '
                          'http_management_auth_secret and/or '
                          'http_management_admin_username/password')

        # Plain HTTP listener — internal tooling (sip-janus-bridge, the
        # audio bridge's /rooms/events SSE, etc.).
        if http_iface and http_iface != BUILTIN_WEBSERVER:
            host, port = http_iface
            # noinspection PyUnresolvedReferences
            self.listener = reactor.listenTCP(port, site, interface=host)
            self._listeners.append(self.listener)
            log.info('Admin web handler started at http://%s:%d' % (host, port))

        # Optional HTTPS listener — browser admin UI over the internet,
        # using the same certificate as the main web/WebSocket server.
        if https_iface and https_iface != BUILTIN_WEBSERVER:
            self._start_https(site, https_iface)

    def _start_https(self, site, https_iface):
        cert_path, key_path = certificate_files(WebServerConfig.certificate, WebServerConfig.certificate_letsencrypt_dir)
        if cert_path is None:
            log.warning('Admin web: https_management_interface is set but no TLS '
                        'certificate is configured (WebServerConfig.certificate); '
                        'HTTPS listener not started')
            return
        if not os.path.isfile(cert_path):
            log.error('Admin web: certificate file %s could not be found; '
                      'HTTPS listener not started' % cert_path)
            return
        try:
            cert_chain_path = (WebServerConfig.certificate_chain.normalized
                               if WebServerConfig.certificate_chain else None)
            if cert_path != key_path or (cert_chain_path is not None and not os.path.isfile(cert_chain_path)):
                cert_chain_path = None
            ssl_ctx_factory = create_tls_context_factory(cert_path, key_path, cert_chain_path)
            shost, sport = https_iface
            # noinspection PyUnresolvedReferences
            listener = reactor.listenSSL(sport, site, ssl_ctx_factory, interface=shost)
            self._listeners.append(listener)
            log.info('Admin web handler started at https://%s:%d' % (shost, sport))
        except Exception:
            log.exception('Admin web: failed to start HTTPS listener')

    def stop(self):
        for listener in self._listeners:
            try:
                listener.stopListening()
            except Exception:
                pass
        self._listeners = []
        self.listener = None
        self.builtin_resource = None

    # Admin web API

    SESSION_COOKIE = b'sylk_admin_session'

    def _has_valid_session(self, request):
        token = request.getCookie(self.SESSION_COOKIE)
        if not token:
            return False
        if isinstance(token, bytes):
            token = token.decode()
        return token in self._auth_tokens

    def _check_auth(self, request):
        # A valid browser login session always passes.
        if self._has_valid_session(request):
            return
        # Shared-secret header (back-compat for sip-janus-bridge & tooling).
        auth_secret = GeneralConfig.http_management_auth_secret
        if auth_secret:
            auth_headers = request.requestHeaders.getRawHeaders('Authorization', default=None)
            if auth_headers and auth_headers[0] == auth_secret:
                return
        # Enforce auth whenever either auth method is configured. If neither
        # the shared secret nor admin credentials are set, preserve the
        # historical open-access behaviour of the management interface.
        creds_configured = bool(GeneralConfig.http_management_admin_username
                                and GeneralConfig.http_management_admin_password)
        if auth_secret or creds_configured:
            raise AuthError()

    @app.handle_errors(AuthError)
    def auth_error(self, request, failure):
        request.setResponseCode(403)
        return 'Authentication error'

    @app.handle_errors(StorageError)
    def storage_error(self, request, failure):
        # the cause is logged where it happened
        log.warning(f'[admin] {request.method.decode()} {request.uri.decode()} answered 503: message storage unavailable')
        request.setResponseCode(503)
        request.setHeader('Retry-After', '30')
        return 'Message storage unavailable'

    # ------------------------------------------------------------------
    # Browser login — username/password issues a session cookie that
    # _check_auth honours. Credentials come from
    # http_management_admin_username / http_management_admin_password.
    # ------------------------------------------------------------------

    @app.route('/login', methods=['POST'])
    def login(self, request):
        request.setHeader('Content-Type', 'application/json')
        cfg_user = GeneralConfig.http_management_admin_username
        cfg_pass = GeneralConfig.http_management_admin_password
        if not cfg_user or not cfg_pass:
            request.setResponseCode(503)
            return json.dumps({'ok': False, 'error': 'admin login not configured'})

        raw = request.content.read() if request.content else b''
        try:
            payload = json.loads(raw.decode('utf-8')) if raw else {}
        except (UnicodeDecodeError, ValueError):
            payload = {}
        username = (payload.get('username') or '').strip()
        password = payload.get('password') or ''

        # constant-time comparison to avoid leaking length/content timing
        ok = (hmac.compare_digest(username, cfg_user)
              and hmac.compare_digest(password, cfg_pass))
        if not ok:
            request.setResponseCode(401)
            return json.dumps({'ok': False, 'error': 'invalid credentials'})

        token = secrets.token_urlsafe(32)
        self._auth_tokens[token] = {'username': username, 'created': time.time()}
        # Mark the cookie Secure only when the login itself came over HTTPS,
        # so a Secure cookie isn't set (and then dropped) over plain HTTP.
        request.addCookie(self.SESSION_COOKIE, token.encode(), path=b'/',
                          httpOnly=True, sameSite='Strict', secure=bool(request.isSecure()))
        return json.dumps({'ok': True, 'username': username})

    @app.route('/logout', methods=['POST'])
    def logout(self, request):
        request.setHeader('Content-Type', 'application/json')
        token = request.getCookie(self.SESSION_COOKIE)
        if token:
            if isinstance(token, bytes):
                token = token.decode()
            self._auth_tokens.pop(token, None)
        request.addCookie(self.SESSION_COOKIE, b'', path=b'/', max_age=b'0')
        return json.dumps({'ok': True})

    @app.route('/session', methods=['GET'])
    def session_info(self, request):
        request.setHeader('Content-Type', 'application/json')
        if self._has_valid_session(request):
            token = request.getCookie(self.SESSION_COOKIE)
            if isinstance(token, bytes):
                token = token.decode()
            return json.dumps({'authenticated': True,
                               'username': self._auth_tokens[token]['username']})
        # Tell the UI whether a login form is usable at all.
        configured = bool(GeneralConfig.http_management_admin_username
                          and GeneralConfig.http_management_admin_password)
        return json.dumps({'authenticated': False, 'login_configured': configured})

    # The admin UI lives in resources/html/webrtcgateway-admin: index.html
    # plus its assets/ (admin.css, admin.js). Read on every request so UI
    # edits apply without a restart. The UI itself is public; the data it
    # fetches is guarded by _check_auth.
    ADMIN_UI_DIRECTORY = 'html/webrtcgateway-admin/'

    @app.route('/', methods=['GET'])
    def index(self, request):
        request.setHeader('Content-Type', 'text/html; charset=utf-8')
        request.setHeader('Cache-Control', 'no-cache')
        with open(Resources.get(self.ADMIN_UI_DIRECTORY + 'index.html'), 'rb') as f:
            return f.read()

    @app.route('/assets/', branch=True, methods=['GET'])
    def assets(self, request):
        # Revalidate every time so a server upgrade never pairs a new
        # index.html with a stale cached admin.js.
        request.setHeader('Cache-Control', 'no-cache')
        return StaticFileResource(Resources.get(self.ADMIN_UI_DIRECTORY + 'assets/'))

    @app.route('/tokens/<string:account>')
    def get_tokens(self, request, account):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        storage = TokenStorage()
        tokens = storage[account]
        if isinstance(tokens, defer.Deferred):
            return tokens.addCallback(lambda result: json.dumps({'tokens': result}))
        else:
            return json.dumps({'tokens': tokens})

    @app.route('/tokens/<string:account>/<string:device_token>', methods=['DELETE'])
    def process_token(self, request, account, device_token):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        storage = TokenStorage()
        if request.method == 'DELETE':
            storage.remove(account, device_token)
        return json.dumps({'success': True})

    @app.route('/tokens/<string:account>/<string:app_id>/<string:device_id>', methods=['DELETE'])
    def delete_token(self, request, account, app_id, device_id):
        """Purge one push token (identified by app id + device id, the
        primary key columns) from the token store. Used by the Delete
        buttons in the admin UI's account view."""
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        account = account.strip().lower()
        log.info('[admin] delete push token requested for {} (app={}, device={})'.format(
            account, app_id, device_id))
        storage = TokenStorage()
        storage.remove(account, app_id, device_id)   # runs async in the storage thread
        return json.dumps({'ok': True, 'queued': True})

    # ------------------------------------------------------------------
    # End-points — all active WebSocket connections to the gateway.
    # One entry per connection; each connection lists the accounts added
    # on it (usually one). Consumed by the admin UI's End-points section.
    # ------------------------------------------------------------------

    @staticmethod
    def _peer_address(connection):
        """Split an autobahn peer string ('tcp4:1.2.3.4:56789',
        'tcp6:2001:db8::1:56789', ...) into (host, port)."""
        peer = getattr(connection, 'peer', '') or ''
        if peer.startswith(('tcp4:', 'tcp6:', 'unix:')):
            peer = peer.split(':', 1)[1]
        host, sep, port = peer.rpartition(':')
        if not sep:
            return peer, None
        return host, port

    ENDPOINTS_NODE_TIMEOUT = 5

    @app.route('/endpoints', methods=['GET'])
    def list_endpoints(self, request):
        # With SIP Thor, the connections of every live webrtc_gateway node:
        # each is asked through /internal/endpoints and its rows tagged with
        # it; a node that does not answer is reported in 'nodes'.
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        locations = FileLocations()
        if not locations.enabled:
            endpoints = self.local_endpoints()
            return json.dumps({'total': len(endpoints), 'endpoints': endpoints})
        from .file_proxy import fetch_json
        node = locations.node
        endpoints = [dict(endpoint, node=node) for endpoint in self.local_endpoints()]
        others = sorted(locations.live_nodes() - {node})
        status = {node: 'ok'}

        def answered(result, other):
            status[other] = 'ok'
            endpoints.extend(dict(endpoint, node=other) for endpoint in result.get('endpoints', []))

        def failed(failure, other):
            status[other] = failure.getErrorMessage() or failure.type.__name__
            log.warning(f'Admin end-points: node {other} did not answer: {status[other]}')

        def assemble(_):
            endpoints.sort(key=lambda e: ((e['accounts'][0]['uri'] or '~') if e['accounts'] else '~', e['node'], e['address']))
            return json.dumps({'total': len(endpoints), 'endpoints': endpoints, 'node': node, 'nodes': status})

        queries = [fetch_json(other, '/webrtcgateway/internal/endpoints', self.ENDPOINTS_NODE_TIMEOUT).addCallbacks(answered, failed, callbackArgs=(other,), errbackArgs=(other,)) for other in others]
        return defer.DeferredList(queries).addCallback(assemble)

    @classmethod
    def local_endpoints(cls):
        """The WebSocket connections on this node."""
        endpoints = []
        for connection in list(SylkWebSocketServerFactory.connections):
            handler = connection.connection_handler
            host, port = cls._peer_address(connection)
            accounts = []
            if handler is not None:
                for account in list(handler.accounts_map.values()):
                    accounts.append({
                        'uri': account.id,
                        'display_name': account.display_name,
                        'user_agent': account.user_agent,
                        'registration_state': account.registration_state,
                        'sip_backend': account.sip_backend.backend.name if account.sip_backend is not None else None,
                    })
            endpoints.append({
                'ip': host,
                'port': port,
                'address': '{}:{}'.format(host, port) if port else host,
                'device_id': getattr(handler, 'device_id', None),
                'state': getattr(handler, 'state', None),
                'accounts': accounts,
            })
        endpoints.sort(key=lambda e: ((e['accounts'][0]['uri'] or '~') if e['accounts'] else '~', e['address']))
        return endpoints

    # ------------------------------------------------------------------
    # Sessions — real-time one-to-one (SIP) sessions across all connected
    # end-points. Consumed by the admin UI's Sessions section.
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Calls -- the call detail records (cdr.py, docs/CALL-RECORDS.md), as
    # tools/sylk-cdrs shows them: by default the calls in progress, else
    # the newest legs of today, a day, a month or an account; one call by
    # its Call-ID with every leg in full.
    # ------------------------------------------------------------------

    CALLS_MAX_LIMIT = 1000

    @staticmethod
    def _call_row(row, with_summary=False):
        data = {}
        for name in row._columns:
            value = getattr(row, name, None)
            if name in ('qos_summary', 'quality_summary') and not with_summary:
                continue
            if isinstance(value, datetime.datetime):
                value = (value if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)).isoformat()
            elif isinstance(value, dict) or hasattr(value, 'items'):
                value = dict(value)
            elif isinstance(value, (set, frozenset, list, tuple)) or (hasattr(value, '__iter__') and not isinstance(value, (str, bytes))):
                value = sorted(value)
            data[name] = value
        for name in ('qos_summary', 'quality_summary'):
            if with_summary and data.get(name):
                try:
                    data[name] = json.loads(data[name])
                except ValueError:
                    pass
        return data

    LIVE_NODE_TIMEOUT = 3

    @staticmethod
    def _iana_zone():
        """This machine's IANA time zone ('Europe/Berlin'), or None: $TZ, /etc/timezone, the /etc/localtime link."""
        candidates = [os.environ.get('TZ', '').lstrip(':')]
        try:
            with open('/etc/timezone') as f:
                candidates.append(f.read().strip())
        except OSError:
            pass
        try:
            target = os.path.realpath('/etc/localtime')
            if '/zoneinfo/' in target:
                candidates.append(target.split('/zoneinfo/', 1)[1])
        except OSError:
            pass
        for name in candidates:
            if name and '/' in name or name == 'UTC':
                return name
        return None

    @classmethod
    def _server_zone(cls):
        """This node's time zone, for the clients showing times in it: {'zone' (IANA, when known),
        'name' (abbreviation now), 'offset' (seconds east of UTC now)}."""
        now = datetime.datetime.now().astimezone()
        return {'zone': cls._iana_zone(), 'name': now.tzname(), 'offset': int(now.utcoffset().total_seconds())}

    def _answer_calls(self, deferred, result):
        """Answer a /calls query (reactor thread), with the live media statistics of
        the legs in progress added as 'live': this node's from CallRecords.live_stats,
        the other live nodes' asked through their /internal/calls, at once, each for
        LIVE_NODE_TIMEOUT seconds at most. How each node answered is in 'live_nodes'."""
        records = CallRecords()
        homes = VideoroomHomes()
        node = homes.node
        in_progress = [leg for leg in result.get('legs', ()) if leg.get('ended_at') is None and leg.get('call_id') and leg.get('leg')]
        for leg in in_progress:
            if leg.get('node') in (None, node):
                stats = records.live_stats(leg['call_id'], leg['leg'])
                if stats:
                    leg['live'] = stats
        others = sorted({leg['node'] for leg in in_progress if leg.get('node') and leg['node'] != node} & homes.live_nodes())
        if not others:
            deferred.callback(json.dumps(result))
            return
        from .file_proxy import fetch_json
        stats = {}
        status = {node: 'ok'}

        def answered(answer, other):
            status[other] = 'ok'
            for entry in answer.get('legs', []):
                stats[(entry.get('call_id'), entry.get('leg'))] = entry.get('live')

        def failed(failure, other):
            if failure.check(defer.TimeoutError):
                status[other] = f'no answer in {self.LIVE_NODE_TIMEOUT}s'
            else:
                status[other] = failure.getErrorMessage() or failure.type.__name__
            log.warning(f'Admin calls: node {other} did not give its live statistics: {status[other]}')

        def assemble(_):
            for leg in in_progress:
                if 'live' not in leg and stats.get((leg['call_id'], leg['leg'])):
                    leg['live'] = stats[(leg['call_id'], leg['leg'])]
            result['live_nodes'] = status
            deferred.callback(json.dumps(result))

        queries = [fetch_json(other, '/webrtcgateway/internal/calls', self.LIVE_NODE_TIMEOUT).addCallbacks(answered, failed, callbackArgs=(other,), errbackArgs=(other,))
                   for other in others]
        defer.DeferredList(queries).addCallback(assemble)

    @app.route('/calls', methods=['GET'])
    def list_calls(self, request):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        if not (CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points):
            request.setResponseCode(501)
            return json.dumps({'error': 'call records need the Cassandra backend'})
        args = request.args or {}

        def arg(name):
            return args.get(name.encode(), [b''])[0].decode('utf-8', 'replace').strip()
        day, month, account, app_filter = arg('day'), arg('month'), arg('account').lower(), arg('app')
        try:
            limit = max(1, min(int(arg('limit') or 10), self.CALLS_MAX_LIMIT))
        except ValueError:
            limit = 10
        history = bool(day or month or account)
        active = arg('scope') == 'active' or (arg('scope') != 'all' and not history)
        deferred = defer.Deferred()

        @run_in_thread('cassandra')
        def query():
            from .models.storage.cassandra import CallRecordByAccount, CallRecordByDay, CallRecordByMonth
            now = datetime.datetime.now(datetime.timezone.utc)
            try:
                if account:
                    queries = [CallRecordByAccount.objects(account=account, month=month or now.strftime('%Y-%m'))]
                elif month:
                    queries = [CallRecordByMonth.objects(month=month)]
                elif day:
                    queries = [CallRecordByDay.objects(day=day)]
                else:
                    days = [now.strftime('%Y-%m-%d')]
                    if active:
                        days.append((now - datetime.timedelta(days=1)).strftime('%Y-%m-%d'))   # calls in progress over midnight
                    queries = [CallRecordByDay.objects(day=value) for value in days]
                # calls in progress: the partitions read whole and filtered (a long call is
                # not among the newest legs); otherwise the newest legs
                rows = []
                for queryset in queries:
                    rows.extend(queryset.limit(None) if active else queryset.limit(limit))
                if active:
                    rows = [row for row in rows if row.ended_at is None]
                if app_filter:
                    rows = [row for row in rows if (row.app or '') == app_filter]
                rows.sort(key=lambda row: row.started_at, reverse=True)
                limited = len(rows) > limit
                result = {'server_time': now.isoformat(), 'server_zone': self._server_zone(), 'scope': 'active' if active else 'all',
                          'limit': limit, 'limited': limited, 'legs': [self._call_row(row) for row in rows[:limit]]}
            except Exception as e:
                result = {'error': str(e)}
            reactor.callFromThread(self._answer_calls, deferred, result)

        query()
        return deferred

    @app.route('/calls/<string:call_id>', methods=['GET'])
    def show_call(self, request, call_id):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        if not (CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points):
            request.setResponseCode(501)
            return json.dumps({'error': 'call records need the Cassandra backend'})
        deferred = defer.Deferred()

        @run_in_thread('cassandra')
        def query():
            from .models.storage.cassandra import CallRecord
            try:
                rows = sorted(CallRecord.objects(call_id=call_id), key=lambda row: row.started_at)
                result = {'server_time': datetime.datetime.now(datetime.timezone.utc).isoformat(), 'server_zone': self._server_zone(), 'call_id': call_id,
                          'legs': [self._call_row(row, with_summary=True) for row in rows]}
            except Exception as e:
                result = {'error': str(e)}
            reactor.callFromThread(self._answer_calls, deferred, result)

        query()
        return deferred

    @app.route('/sessions', methods=['GET'])
    def list_sessions(self, request):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        now = time.time()
        sessions = []
        for connection in list(SylkWebSocketServerFactory.connections):
            handler = connection.connection_handler
            if handler is None:
                continue
            host, port = self._peer_address(connection)
            address = '{}:{}'.format(host, port) if port else host
            for session in list(handler.sip_sessions):
                account = getattr(session, 'account', None)
                local = getattr(session, 'local_identity', None)
                remote = getattr(session, 'remote_identity', None)
                created = getattr(session, 'created', None)
                sessions.append({
                    'id': session.id,
                    'direction': session.direction,
                    'state': session.state,
                    'account': getattr(account, 'id', None),
                    'display_name': getattr(account, 'display_name', None),
                    'user_agent': getattr(account, 'user_agent', None),
                    'local_uri': getattr(local, 'uri', None),
                    'remote_uri': getattr(remote, 'uri', None),
                    'remote_display_name': getattr(remote, 'display_name', None),
                    'call_id': getattr(session, 'call_id', None),
                    'media': list(getattr(session, 'media', None) or []),
                    'media_ports': dict(getattr(session, 'media_ports', None) or {}),
                    'duration': int(now - created) if created else None,
                    'address': address,
                    'slow_download': bool(getattr(session, 'slow_download', False)),
                    'slow_upload': bool(getattr(session, 'slow_upload', False)),
                    'sip_backend': session.backend.backend.name if getattr(session, 'backend', None) is not None else None,
                })
        sessions.sort(key=lambda s: (-(s['duration'] or 0), s['account'] or '~'))
        return json.dumps({'total': len(sessions), 'sessions': sessions})

    # ------------------------------------------------------------------
    # Accounts — usage overview: account / push-token / public-key
    # statistics from the storage backend (Cassandra when configured,
    # otherwise the file backend). The Cassandra numbers come from
    # full-partition scans of the small tables (chat_accounts,
    # push_tokens, public_key_by_account) — fine on demand, which is why
    # the UI only loads this tab when opened. The message table is only
    # counted via the separate /storage/messages endpoint (it can be
    # huge and rows expire via their one-year TTL).
    # ------------------------------------------------------------------

    _du_cache = {}      # path -> (timestamp, result), cached for 120 s
    DU_CACHE_TTL = 120

    def _dir_usage(self, path):
        """Deferred -> {'path', 'bytes', 'files'}, walked in a thread."""
        now = time.time()
        ts, cached = self._du_cache.get(path, (0, None))
        if cached is not None and now - ts < self.DU_CACHE_TTL:
            return defer.succeed(cached)

        def walk():
            total, files = 0, 0
            for dirpath, dirnames, filenames in os.walk(path):
                for filename in filenames:
                    try:
                        total += os.path.getsize(os.path.join(dirpath, filename))
                        files += 1
                    except OSError:
                        pass
            return {'path': path, 'bytes': total, 'files': files}

        d = threads.deferToThread(walk)

        def cache(result):
            self._du_cache[path] = (time.time(), result)
            return result
        d.addCallback(cache)
        return d

    @staticmethod
    def _cassandra_usage():
        """Deferred -> stats dict, gathered on the cassandra thread."""
        deferred = defer.Deferred()

        @run_in_thread('cassandra')
        def query_stats():
            from .models.storage.cassandra import (ChatAccount, PublicKey,
                                                   PushTokens)
            stats = {}
            now = datetime.datetime.utcnow()
            try:
                total = with_token = active_7d = active_30d = 0
                for acc in ChatAccount.objects.all():
                    total += 1
                    if acc.api_token:
                        with_token += 1
                    if acc.last_login is not None:
                        age = (now - acc.last_login).days
                        if age <= 7:
                            active_7d += 1
                        if age <= 30:
                            active_30d += 1
                stats['accounts'] = {'total': total, 'with_api_token': with_token,
                                     'active_7d': active_7d, 'active_30d': active_30d}
            except Exception as e:
                stats['accounts'] = {'error': str(e)}
            try:
                total, platforms, accounts = 0, {}, set()
                for token in PushTokens.objects.all():
                    total += 1
                    platform = token.platform or 'unknown'
                    platforms[platform] = platforms.get(platform, 0) + 1
                    accounts.add('{}@{}'.format(token.username, token.domain))
                stats['push_tokens'] = {'total': total, 'accounts': len(accounts),
                                        'platforms': platforms}
            except Exception as e:
                stats['push_tokens'] = {'error': str(e)}
            try:
                stats['public_keys'] = {'total': PublicKey.objects.count()}
            except Exception as e:
                stats['public_keys'] = {'error': str(e)}
            reactor.callFromThread(deferred.callback, stats)

        query_stats()
        return deferred

    @staticmethod
    def _file_backend_usage():
        """Stats dict for the pickle/json file backend."""
        stats = {}
        try:
            tokens = getattr(TokenStorage(), '_tokens', {}) or {}
            total = sum(len(devices) for devices in tokens.values())
            platforms = {}
            for devices in tokens.values():
                for device in devices.values():
                    platform = (device.get('platform') if isinstance(device, dict) else None) or 'unknown'
                    platforms[platform] = platforms.get(platform, 0) + 1
            stats['push_tokens'] = {'total': total, 'accounts': len(tokens),
                                    'platforms': platforms}
        except Exception as e:
            stats['push_tokens'] = {'error': str(e)}
        conversations_dir = os.path.join(FileStorageConfig.storage_dir.normalized, 'conversations')
        try:
            with open(os.path.join(conversations_dir, 'accounts.json')) as f:
                stats['accounts'] = {'total': len(json.load(f))}
        except (OSError, IOError, ValueError):
            stats['accounts'] = {'total': 0}
        try:
            with open(os.path.join(conversations_dir, 'public_keys.json')) as f:
                stats['public_keys'] = {'total': len(json.load(f))}
        except (OSError, IOError, ValueError):
            stats['public_keys'] = {'total': 0}
        return stats

    @app.route('/storage', methods=['GET'])
    def storage_info(self, request):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        use_cassandra = CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points
        result = {
            'backend': 'cassandra' if use_cassandra else 'file',
            'cassandra': ({'contact_points': list(CassandraConfig.cluster_contact_points),
                           'keyspace': CassandraConfig.keyspace,
                           'push_tokens_table': CassandraConfig.push_tokens_table or 'push_tokens'}
                          if use_cassandra else None),
            'storage_dir': FileStorageConfig.storage_dir.normalized,
            'messages_note': 'chat messages expire after one year (table TTL); not counted here',
        }
        stats_d = self._cassandra_usage() if use_cassandra else defer.succeed(self._file_backend_usage())

        def assemble(st_value):
            result.update(st_value)
            return json.dumps(result)

        def failed(failure):
            result['error'] = str(failure.value)
            return json.dumps(result)
        stats_d.addCallbacks(assemble, failed)
        return stats_d

    # ------------------------------------------------------------------
    # Media — disk usage of the media stores, one entry per directory:
    # one-to-one file transfers, per-room conference shared files and
    # conference recordings. Sizes are walked in a thread and cached for
    # DU_CACHE_TTL seconds.
    # ------------------------------------------------------------------

    @app.route('/media', methods=['GET'])
    def media_info(self, request):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        dirs = [
            ('file_transfers', GeneralConfig.file_transfer_dir.normalized,
             'one-to-one file transfers'),
            ('filesharing', GeneralConfig.filesharing_dir.normalized,
             'conference shared files (kept per active room, removed when the room closes)'),
            ('recordings', GeneralConfig.recording_dir.normalized,
             'conference recordings'),
        ]
        dl = defer.DeferredList([self._dir_usage(path) for _, path, _ in dirs],
                                consumeErrors=True)

        def assemble(results):
            out = {}
            for (key, path, note), (ok, value) in zip(dirs, results):
                entry = dict(value) if ok else {'path': path, 'error': str(value.value)}
                entry['note'] = note
                out[key] = entry
            if not FileLocations().enabled:
                return json.dumps(out)
            out['node'] = FileLocations().node   # the sizes are this node's disk

            def nodes(usage):
                out['nodes'] = usage
                return json.dumps(out)

            def nodes_failed(failure):
                out['nodes_error'] = str(failure.value)
                return json.dumps(out)
            return FileLocations().usage().addCallbacks(nodes, nodes_failed)
        dl.addCallback(assemble)
        return dl

    @staticmethod
    def _hash_uri(uri):
        # Same encoding older FileTransferData versions used for
        # directory names: urlsafe base64 of the uri's md5.
        return base64.urlsafe_b64encode(hashlib.md5(uri.encode('utf-8')).digest()).rstrip(b'=\n').decode('utf-8')

    TRANSFER_TYPES = ('audio', 'image', 'video', 'file')
    FILE_TRANSFER_CONTENT_TYPE = 'application/sylk-file-transfer'

    # Explicit extension maps checked before any mime type: mime types
    # coming from clients or from mimetypes.guess_type are unreliable
    # for container formats (.m4a is audio, yet often typed video/mp4).
    AUDIO_EXTENSIONS = {'.m4a', '.aac', '.mp3', '.ogg', '.oga', '.opus', '.wav',
                        '.flac', '.amr', '.awb', '.caf', '.aif', '.aiff', '.wma', '.mka'}
    IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.heic', '.heif',
                        '.bmp', '.tif', '.tiff', '.svg', '.avif', '.ico'}
    VIDEO_EXTENSIONS = {'.mp4', '.m4v', '.mov', '.webm', '.mkv', '.avi', '.wmv',
                        '.mpg', '.mpeg', '.3gp', '.3g2', '.ts'}

    @classmethod
    def _transfer_type(cls, filetype, filename):
        # Classify a transfer as audio, image, video or (generic) file.
        # The filename extension wins (with the .asc suffix of
        # PGP-encrypted files stripped), then the mime type stored in
        # the message metadata, then a mimetypes guess on the filename.
        name = filename or ''
        if name.endswith('.asc'):
            name = name[:-4]
        extension = os.path.splitext(name)[1].lower()
        if extension in cls.AUDIO_EXTENSIONS:
            return 'audio'
        if extension in cls.IMAGE_EXTENSIONS:
            return 'image'
        if extension in cls.VIDEO_EXTENSIONS:
            return 'video'
        candidates = []
        if filetype:
            candidates.append(filetype)
        guessed = mimetypes.guess_type(name)[0] if name else None
        if guessed:
            candidates.append(guessed)
        for mimetype in candidates:
            category = mimetype.split('/', 1)[0]
            if category in ('audio', 'image', 'video'):
                return category
        return 'file'

    def _probe_transfer_file(self, root, account, contact, transfer_id, filename):
        """Locate the file of a transfer in the file-transfer store.
        The store is laid out <letter>/<sender>/<receiver>/<transfer_id>/
        with directories named by plain account or by the legacy hashed
        names (urlsafe_b64(md5(uri))), and the file may sit under either
        party depending on which side stored it, so every combination is
        probed. Returns (filename, size) of the stored file or None.
        With SIP Thor, a transfer stored on another node -- also one that
        is down -- is found in its location row, as (filename, size, nodes).
        Synchronous Cassandra lookup then: call it in the cassandra thread."""
        pairs = []
        for encode in (lambda u: u, self._hash_uri, lambda u: self._hash_uri('sip:' + u)):
            one, two = encode(account), encode(contact)
            pairs.append((one, two))
            pairs.append((two, one))
        for top, sub in pairs:
            if not top or not sub:
                continue
            folder = os.path.join(root, top[:1], top, sub, transfer_id)
            if not os.path.isdir(folder):
                continue
            fallback = None
            try:
                names = os.listdir(folder)
            except OSError:
                continue
            for name in names:
                if name.startswith('meta-'):
                    continue
                full = os.path.join(folder, name)
                if not os.path.isfile(full):
                    continue
                try:
                    size = os.path.getsize(full)
                except OSError:
                    continue
                if filename and name in (filename, filename + '.asc'):
                    return name, size
                if fallback is None:
                    fallback = (name, size)
            if fallback is not None:
                return fallback
        # with SIP Thor, on another node, reachable or not: (filename, size, node)
        row = FileLocations().find(transfer_id, [os.path.join(top[:1], top, sub, transfer_id) for top, sub in pairs if top and sub])
        if row is not None:
            return row.filename, row.size or 0, ', '.join(sorted(row.nodes))
        return None

    def _orphan_transfer_dirs(self, root, account, contact_filter, db_ids):
        """Reverse search of the file-transfer store: transfer
        directories under the account's own trees (plain and legacy
        hashed names) whose transfer id has no file-transfer message in
        the database. Yields (receiver, transfer_id, path, filename,
        bytes, mtime) per orphan directory."""
        contact_names = None
        if contact_filter:
            contact_names = {contact_filter, self._hash_uri(contact_filter),
                             self._hash_uri('sip:' + contact_filter)}
        for name in (account, self._hash_uri(account), self._hash_uri('sip:' + account)):
            base = os.path.join(root, name[:1], name)
            if not os.path.isdir(base):
                continue
            for receiver in sorted(os.listdir(base)):
                receiver_path = os.path.join(base, receiver)
                if not os.path.isdir(receiver_path):
                    continue
                if contact_names is not None and receiver not in contact_names:
                    continue
                for transfer_id in os.listdir(receiver_path):
                    transfer_path = os.path.join(receiver_path, transfer_id)
                    if not os.path.isdir(transfer_path) or transfer_id in db_ids:
                        continue
                    total, filename, mtime = 0, None, 0
                    for dirpath, dirnames, filenames in os.walk(transfer_path):
                        for entry in filenames:
                            try:
                                stat = os.stat(os.path.join(dirpath, entry))
                            except OSError:
                                continue
                            total += stat.st_size
                            mtime = max(mtime, stat.st_mtime)
                            if filename is None and not entry.startswith('meta-'):
                                filename = entry
                    yield receiver, transfer_id, transfer_path, filename, total, mtime

    @app.route('/media/file-transfers/<string:account>', methods=['GET'])
    def file_transfers_account(self, request, account):
        """File transfers of one account, driven by the message database
        — the source of truth: every stored message with the
        application/sylk-file-transfer content type is one transfer,
        its message id being the transfer id. The file-transfer store
        on disk may or may not still hold the actual file, so after
        walking the database each transfer is probed on disk and
        reported with its on-disk status and size.

        Optional query parameters drive the admin drill-down:
        contact=<uri> narrows everything to messages with that contact
        and type=audio|image|video|file narrows the transfer list to
        one media type. The by_type breakdown reflects the contact
        filter (so drilling into a contact re-computes the type counts)
        while the contacts list always covers the whole account, so the
        UI can switch between contacts."""
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        account = account.strip().lower()
        args = request.args or {}
        contact_filter = args.get(b'contact', [b''])[0].decode('utf-8', 'replace').strip().lower()
        type_filter = args.get(b'type', [b''])[0].decode('utf-8', 'replace').strip().lower()
        if type_filter not in self.TRANSFER_TYPES and type_filter not in ('missing', 'nodb'):
            type_filter = ''
        sort = args.get(b'sort', [b'date'])[0].decode('utf-8', 'replace').strip().lower()
        if sort not in ('date', 'size', 'name'):
            sort = 'date'
        order = args.get(b'order', [b''])[0].decode('utf-8', 'replace').strip().lower()
        reverse = order != 'asc'
        root = GeneralConfig.file_transfer_dir.normalized
        use_cassandra = CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points

        def assemble(messages, backend, get):
            total, files = 0, 0
            on_disk, disk_bytes = 0, 0
            transfers = []
            by_type = {transfer_type: {'count': 0, 'bytes': 0, 'on_disk': 0, 'disk_bytes': 0}
                       for transfer_type in self.TRANSFER_TYPES + ('missing', 'nodb')}
            db_ids = set()
            contacts = {}
            for message in messages:
                content_type = get(message, 'content_type') or ''
                if not content_type.startswith(self.FILE_TRANSFER_CONTENT_TYPE):
                    continue
                contact = (get(message, 'contact') or '').strip().lower()
                metadata = {}
                try:
                    metadata = json.loads(get(message, 'content') or '')
                except (TypeError, ValueError):
                    pass
                if not isinstance(metadata, dict):
                    metadata = {}
                filename = metadata.get('filename')
                try:
                    filesize = int(metadata.get('filesize'))
                except (TypeError, ValueError):
                    filesize = 0
                transfer_type = self._transfer_type(metadata.get('filetype'), filename)
                for candidate in (get(message, 'message_id'), metadata.get('transfer_id')):
                    if candidate:
                        db_ids.add(candidate)
                entry = contacts.setdefault(contact, {'count': 0, 'bytes': 0})
                entry['count'] += 1
                entry['bytes'] += filesize
                if contact_filter and contact != contact_filter:
                    continue
                transfer_id = get(message, 'message_id') or metadata.get('transfer_id') or ''
                stored = self._probe_transfer_file(root, account, contact, transfer_id, filename) if transfer_id else None
                if filename is None and stored is not None:
                    # metadata was encrypted or unparseable — classify
                    # from the name of the file found on disk instead
                    transfer_type = self._transfer_type(None, stored[0])
                total += filesize
                files += 1
                by_type[transfer_type]['count'] += 1
                by_type[transfer_type]['bytes'] += filesize
                if stored is not None:
                    on_disk += 1
                    disk_bytes += stored[1]
                    by_type[transfer_type]['on_disk'] += 1
                    by_type[transfer_type]['disk_bytes'] += stored[1]
                else:
                    by_type['missing']['count'] += 1
                    by_type['missing']['bytes'] += filesize
                if type_filter == 'missing':
                    if stored is not None:
                        continue
                elif type_filter and transfer_type != type_filter:
                    continue
                created_at = get(message, 'created_at') or get(message, 'timestamp')
                date = str(created_at or '').replace('T', ' ')[:16]
                transfers.append({'contact': contact,
                                  'direction': get(message, 'direction'),
                                  'transfer_id': transfer_id,
                                  'filename': filename or (stored[0] if stored else None),
                                  'type': transfer_type,
                                  'bytes': filesize,
                                  'date': date,
                                  'sort_key': str(created_at or ''),
                                  'on_disk': stored is not None,
                                  'disk_bytes': stored[1] if stored else 0,
                                  'node': stored[2] if stored and len(stored) > 2 else None})
            # reverse search: files on disk without a database entry
            for receiver, transfer_id, path, filename, size, mtime in self._orphan_transfer_dirs(root, account, contact_filter, db_ids):
                by_type['nodb']['count'] += 1
                by_type['nodb']['bytes'] += size
                if type_filter != 'nodb':
                    continue
                date = time.strftime('%Y-%m-%d %H:%M', time.localtime(mtime)) if mtime else ''
                transfers.append({'contact': receiver, 'direction': None,
                                  'transfer_id': transfer_id,
                                  'filename': filename,
                                  'type': self._transfer_type(None, filename),
                                  'bytes': size, 'date': date, 'sort_key': date,
                                  'on_disk': True, 'disk_bytes': size,
                                  'in_db': False})
            if sort == 'size':
                transfers.sort(key=lambda transfer: transfer['bytes'], reverse=reverse)
            elif sort == 'name':
                transfers.sort(key=lambda transfer: (transfer['filename'] or '').lower(), reverse=reverse)
            else:
                transfers.sort(key=lambda transfer: transfer['sort_key'], reverse=reverse)
            for transfer in transfers:
                del transfer['sort_key']
            contact_list = [dict(name=name, **usage) for name, usage in contacts.items()]
            contact_list.sort(key=lambda entry: (-entry['count'], entry['name']))
            return json.dumps({'account': account, 'backend': backend,
                               'contact': contact_filter, 'type': type_filter,
                               'sort': sort, 'order': 'desc' if reverse else 'asc',
                               'bytes': total, 'files': files,
                               'on_disk': on_disk, 'disk_bytes': disk_bytes,
                               'by_type': by_type, 'contacts': contact_list,
                               'total_transfers': len(transfers),
                               'transfers': transfers[:50]})

        if not use_cassandra:
            def scan_file_backend():
                messages = []
                try:
                    path = os.path.join(FileStorageConfig.storage_dir.normalized, 'conversations',
                                        account[0], '{}_messages.json'.format(account))
                    with open(path) as f:
                        messages = json.load(f)
                except (OSError, IOError, ValueError):
                    pass
                return assemble(messages, 'file', get=lambda m, k: m.get(k))
            return threads.deferToThread(scan_file_backend)

        deferred = defer.Deferred()

        @run_in_thread('cassandra')
        def query_transfers():
            from .models.storage.cassandra import ChatMessage
            try:
                messages = ChatMessage.objects(ChatMessage.account == account).limit(None)
                result = assemble(messages, 'cassandra', get=lambda m, k: getattr(m, k, None))
            except Exception as e:
                result = json.dumps({'account': account, 'backend': 'cassandra', 'error': str(e)})
            reactor.callFromThread(deferred.callback, result)

        query_transfers()
        return deferred

    @app.route('/media/file-transfers/<string:account>/purge-orphaned', methods=['POST'])
    def purge_orphaned_transfers(self, request, account):
        """Delete the account's file-transfer messages whose file is no
        longer in the file-transfer store (expired or removed) — the
        database rows stay the source of truth for what happened, this
        just drops the ones pointing at files that are gone. The scope
        follows the admin drill-down: an optional contact and type in
        the JSON body narrow what is purged. Like the other message
        deletion actions, only supported on the Cassandra backend."""
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        account = account.strip().lower()
        raw = request.content.read() if request.content else b''
        try:
            payload = json.loads(raw.decode('utf-8')) if raw else {}
        except (UnicodeDecodeError, ValueError):
            payload = {}
        contact_filter = (payload.get('contact') or '').strip().lower()
        type_filter = (payload.get('type') or '').strip().lower()
        if type_filter not in self.TRANSFER_TYPES:
            # 'missing' needs no media-type restriction here — the purge
            # only ever deletes messages whose file is missing anyway
            type_filter = ''
        use_cassandra = CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points
        if not use_cassandra:
            request.setResponseCode(501)
            return json.dumps({'ok': False, 'error': 'purge is only supported on the Cassandra backend'})
        root = GeneralConfig.file_transfer_dir.normalized
        log.info('[admin] purge of file-transfer messages without files requested for {}{}{}'.format(
            account,
            ' contact {}'.format(contact_filter) if contact_filter else '',
            ' type {}'.format(type_filter) if type_filter else ''))
        deferred = defer.Deferred()

        @run_in_thread('cassandra')
        def purge():
            from .models.storage.cassandra import ChatMessage
            result = {'ok': True, 'account': account,
                      'contact': contact_filter, 'type': type_filter}
            checked = deleted = 0
            try:
                for message in ChatMessage.objects(ChatMessage.account == account).limit(None):
                    content_type = message.content_type or ''
                    if not content_type.startswith(self.FILE_TRANSFER_CONTENT_TYPE):
                        continue
                    contact = (message.contact or '').strip().lower()
                    if contact_filter and contact != contact_filter:
                        continue
                    try:
                        metadata = json.loads(message.content or '')
                    except (TypeError, ValueError):
                        metadata = {}
                    if not isinstance(metadata, dict):
                        metadata = {}
                    filename = metadata.get('filename')
                    transfer_id = message.message_id or metadata.get('transfer_id') or ''
                    stored = self._probe_transfer_file(root, account, contact, transfer_id, filename) if transfer_id else None
                    if type_filter:
                        transfer_type = self._transfer_type(metadata.get('filetype'), filename)
                        if filename is None and stored is not None:
                            transfer_type = self._transfer_type(None, stored[0])
                        if transfer_type != type_filter:
                            continue
                    checked += 1
                    if stored is None:
                        message.delete()
                        deleted += 1
            except Exception as e:
                result['ok'] = False
                result['error'] = str(e)
            result['checked'] = checked
            result['deleted'] = deleted
            log.info('[admin] purged {} of {} file-transfer message(s) without files for {}'.format(deleted, checked, account))
            reactor.callFromThread(deferred.callback, json.dumps(result))

        purge()
        return deferred

    def _transfer_dir_names(self, account, contact, transfer_id):
        """The folders of _transfer_dirs, relative to the store, whether they exist here or not."""
        variants = lambda uri: [name for name in (uri, self._hash_uri(uri), self._hash_uri('sip:' + uri)) if name]
        names = []
        for top in variants(account) + variants(contact):
            for sub in variants(contact) + variants(account):
                folder = os.path.join(top[:1], top, sub, transfer_id)
                if folder not in names:
                    names.append(folder)
        return names

    def _transfer_dirs(self, root, account, contact, transfer_id):
        """Every existing directory of a transfer in the file store,
        across all layout variants: plain and legacy hashed names for
        either party, in sender-first and receiver-first order, mixed
        freely (the contact may already be a hashed directory name, as
        with entries found by the reverse search)."""
        variants = lambda uri: [name for name in (uri, self._hash_uri(uri), self._hash_uri('sip:' + uri)) if name]
        dirs = []
        for top in variants(account) + variants(contact):
            for sub in variants(contact) + variants(account):
                folder = os.path.join(root, top[:1], top, sub, transfer_id)
                if os.path.isdir(folder) and folder not in dirs:
                    dirs.append(folder)
        return dirs

    @app.route('/media/file-transfers/<string:account>/delete', methods=['POST'])
    def delete_transfer(self, request, account):
        """Delete one file transfer completely: this account's
        file-transfer message row(s) with the given message id AND the
        transfer's directories in the file store. Works also for
        entries only present on one side (a message whose file already
        expired, or a file without a database entry). Like the other
        message deletions, Cassandra backend only."""
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        account = account.strip().lower()
        raw = request.content.read() if request.content else b''
        try:
            payload = json.loads(raw.decode('utf-8')) if raw else {}
        except (UnicodeDecodeError, ValueError):
            payload = {}
        transfer_id = (payload.get('transfer_id') or '').strip()
        contact = (payload.get('contact') or '').strip().lower()
        if not transfer_id:
            request.setResponseCode(400)
            return json.dumps({'ok': False, 'error': 'transfer_id is required'})
        use_cassandra = CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points
        if not use_cassandra:
            request.setResponseCode(501)
            return json.dumps({'ok': False, 'error': 'deletion is only supported on the Cassandra backend'})
        root = GeneralConfig.file_transfer_dir.normalized
        log.info('[admin] delete file transfer {} requested for {}{}'.format(
            transfer_id, account, ' contact {}'.format(contact) if contact else ''))
        deferred = defer.Deferred()

        @run_in_thread('cassandra')
        def delete_one():
            from .models.storage.cassandra import ChatMessage
            result = {'ok': True, 'account': account, 'transfer_id': transfer_id}
            deleted_messages = deleted_dirs = removed_bytes = 0
            try:
                matched = [message for message in ChatMessage.objects(ChatMessage.account == account).limit(None)
                           if message.message_id == transfer_id
                           and (message.content_type or '').startswith(self.FILE_TRANSFER_CONTENT_TYPE)]
                for message in matched:
                    message.delete()
                    deleted_messages += 1
                for folder in self._transfer_dirs(root, account, contact, transfer_id):
                    size = 0
                    for dirpath, dirnames, filenames in os.walk(folder):
                        for entry in filenames:
                            try:
                                size += os.path.getsize(os.path.join(dirpath, entry))
                            except OSError:
                                pass
                    try:
                        rmtree(folder)
                    except OSError as e:
                        result['ok'] = False
                        result['error'] = str(e)
                        continue
                    deleted_dirs += 1
                    removed_bytes += size
                # with SIP Thor, the copies on the other nodes
                local = {os.path.relpath(folder, root) for folder in self._transfer_dirs(root, account, contact, transfer_id)}
                remote = FileLocations().release(transfer_id, self._transfer_dir_names(account, contact, transfer_id)) - local
                if remote:
                    result['remote_dirs'] = len(remote)
            except Exception as e:
                result['ok'] = False
                result['error'] = str(e)
            result['deleted_messages'] = deleted_messages
            result['deleted_dirs'] = deleted_dirs
            result['bytes'] = removed_bytes
            log.info('[admin] deleted file transfer {} for {}: {} message(s), {} folder(s), {} bytes'.format(
                transfer_id, account, deleted_messages, deleted_dirs, removed_bytes))
            reactor.callFromThread(deferred.callback, json.dumps(result))

        delete_one()
        return deferred

    def _collect_transfer_ids(self, content_type, message_id, content, ids):
        """Collect the transfer ids a file-transfer message accounts
        for: its message id and the transfer_id in its metadata."""
        if not (content_type or '').startswith(self.FILE_TRANSFER_CONTENT_TYPE):
            return
        if message_id:
            ids.add(message_id)
        try:
            metadata = json.loads(content or '')
        except (TypeError, ValueError):
            return
        if isinstance(metadata, dict) and metadata.get('transfer_id'):
            ids.add(metadata['transfer_id'])

    @app.route('/media/file-transfers/<string:account>/delete-orphan-files', methods=['POST'])
    def delete_orphan_transfer_files(self, request, account):
        """Reverse cleanup: delete from the file-transfer store the
        transfer directories under this account that have no
        corresponding file-transfer message in the database — the
        database is the source of truth, so files it does not know
        about are leftovers. An optional contact in the JSON body
        narrows the scope. Only files are deleted, never database
        rows, so this works on both storage backends."""
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        account = account.strip().lower()
        raw = request.content.read() if request.content else b''
        try:
            payload = json.loads(raw.decode('utf-8')) if raw else {}
        except (UnicodeDecodeError, ValueError):
            payload = {}
        contact_filter = (payload.get('contact') or '').strip().lower()
        root = GeneralConfig.file_transfer_dir.normalized
        use_cassandra = CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points
        log.info('[admin] delete of file-transfer files without database entry requested for {}{}'.format(
            account, ' contact {}'.format(contact_filter) if contact_filter else ''))

        def delete_orphans(db_ids):
            deleted, removed_bytes, errors = 0, 0, 0
            dropped = []
            for receiver, transfer_id, path, filename, size, mtime in list(self._orphan_transfer_dirs(root, account, contact_filter, db_ids)):
                try:
                    rmtree(path)
                except OSError:
                    errors += 1
                    continue
                deleted += 1
                removed_bytes += size
                dropped.append(os.path.relpath(path, root))
            FileLocations().dropped(dropped)
            result = {'ok': True, 'account': account, 'contact': contact_filter,
                      'deleted': deleted, 'bytes': removed_bytes}
            if errors:
                result['errors'] = errors
            log.info('[admin] deleted {} file-transfer folder(s) without database entry ({} bytes) for {}'.format(
                deleted, removed_bytes, account))
            return json.dumps(result)

        if not use_cassandra:
            def file_backend():
                ids = set()
                try:
                    path = os.path.join(FileStorageConfig.storage_dir.normalized, 'conversations',
                                        account[0], '{}_messages.json'.format(account))
                    with open(path) as f:
                        messages = json.load(f)
                except (OSError, IOError, ValueError):
                    messages = []
                for message in messages:
                    self._collect_transfer_ids(message.get('content_type'), message.get('message_id'),
                                               message.get('content'), ids)
                return delete_orphans(ids)
            return threads.deferToThread(file_backend)

        deferred = defer.Deferred()

        @run_in_thread('cassandra')
        def query_and_delete():
            from .models.storage.cassandra import ChatMessage
            try:
                ids = set()
                for message in ChatMessage.objects(ChatMessage.account == account).limit(None):
                    self._collect_transfer_ids(message.content_type, message.message_id, message.content, ids)
                result = delete_orphans(ids)
            except Exception as e:
                result = json.dumps({'ok': False, 'account': account, 'error': str(e)})
            reactor.callFromThread(deferred.callback, result)

        query_and_delete()
        return deferred

    # ------------------------------------------------------------------
    # Account lookup — per-account storage details for the Accounts tab
    # search box, modelled on the sylk-db 'show' and
    # sylk-dump-message-cassandra --types CLI tools: storage state, API
    # token (+TTL), last login, message counts by category and content
    # type, unread count, push tokens and PGP public keys.
    # ------------------------------------------------------------------

    @staticmethod
    def _categorize_messages(messages, account, get=None):
        get = get or (lambda m, k: getattr(m, k, None))
        counters = {'total': 0, 'text': 0, 'imdn': 0, 'filetransfer': 0,
                    'metadata': 0, 'other': 0, 'unread_text': 0}
        by_type = {}
        for message in messages:
            content_type = get(message, 'content_type') or 'unknown'
            counters['total'] += 1
            by_type[content_type] = by_type.get(content_type, 0) + 1
            if content_type.startswith('text'):
                counters['text'] += 1
            elif content_type.startswith('message/imdn'):
                counters['imdn'] += 1
            elif content_type.startswith('application/sylk-file-transfer'):
                counters['filetransfer'] += 1
            elif content_type.startswith('application/sylk-message-metadata'):
                counters['metadata'] += 1
            else:
                counters['other'] += 1
            if (content_type in ('text/plain', 'text/html')
                    and get(message, 'direction') == 'incoming'
                    and get(message, 'contact') != account
                    and 'display' in (get(message, 'disposition') or [])):
                counters['unread_text'] += 1
        counters['by_type'] = dict(sorted(by_type.items(), key=lambda item: -item[1]))
        return counters

    def _account_info_file(self, account):
        """Account details from the file backend (accounts.json etc)."""
        storage = MessageStorage()
        result = {'account': account, 'backend': 'file'}
        info = (getattr(storage, '_accounts', None) or {}).get(account)
        result['found'] = info is not None
        if info is not None:
            result['api_token'] = info.get('api_token')
            result['token_ttl'] = info.get('token_expire')
            result['last_login'] = info.get('last_login')
        messages = []
        try:
            path = os.path.join(FileStorageConfig.storage_dir.normalized, 'conversations',
                                account[0], '{}_messages.json'.format(account))
            with open(path) as f:
                messages = json.load(f)
        except (OSError, IOError, ValueError):
            pass
        result['messages'] = self._categorize_messages(messages, account, get=lambda m, k: m.get(k))
        devices = TokenStorage()[account] or {}
        result['push_tokens'] = [{'app_id': device.get('app_id'), 'device_id': device.get('device_id'),
                                  'platform': device.get('platform'),
                                  'token': device.get('token') or ''}
                                 for device in devices.values() if isinstance(device, dict)]
        public_key = (getattr(storage, '_public_keys', None) or {}).get(account)
        result['public_keys'] = [public_key] if public_key else []
        return json.dumps(result)

    # ------------------------------------------------------------------
    # Accounts marked for deletion — sylk-mobile's delete-account flow
    # stores an application/sylk-account-delete-request message on the
    # account's own AOR (see confirm_account_deletion below, which
    # correlates the email confirmation against it). This finds every
    # account holding such a message. On Cassandra it is a server-side
    # filtered scan of chat_messages_by_timestamp (ALLOW FILTERING) —
    # on-demand only, like the message counter.
    # ------------------------------------------------------------------

    ACCOUNT_DELETE_REQUEST_TYPE = 'application/sylk-account-delete-request'

    @app.route('/accounts/marked-for-deletion', methods=['GET'])
    def accounts_marked_for_deletion(self, request):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        use_cassandra = CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points
        started = time.time()

        def assemble(accounts, error=None):
            entries = [dict(account=name, **usage) for name, usage in accounts.items()]
            entries.sort(key=lambda entry: entry['last_request'] or '', reverse=True)
            result = {'content_type': self.ACCOUNT_DELETE_REQUEST_TYPE,
                      'total': len(entries), 'accounts': entries,
                      'elapsed': round(time.time() - started, 1)}
            if error:
                result['error'] = error
            return json.dumps(result)

        if not use_cassandra:
            def scan_files():
                accounts = {}
                conversations_dir = os.path.join(FileStorageConfig.storage_dir.normalized, 'conversations')
                for dirpath, dirnames, filenames in os.walk(conversations_dir):
                    for filename in filenames:
                        if not filename.endswith('_messages.json'):
                            continue
                        try:
                            with open(os.path.join(dirpath, filename)) as f:
                                messages = json.load(f)
                        except (OSError, IOError, ValueError):
                            continue
                        account = filename[:-len('_messages.json')]
                        for message in messages:
                            if message.get('content_type') == self.ACCOUNT_DELETE_REQUEST_TYPE:
                                entry = accounts.setdefault(account, {'requests': 0, 'last_request': None})
                                entry['requests'] += 1
                                created = str(message.get('created_at') or message.get('timestamp') or '')
                                if created and (entry['last_request'] is None or created > entry['last_request']):
                                    entry['last_request'] = created
                return assemble(accounts)
            return threads.deferToThread(scan_files)

        deferred = defer.Deferred()

        @run_in_thread('cassandra')
        def query_marked():
            from cassandra.cqlengine import connection as cql_connection
            from cassandra.query import SimpleStatement
            from .models.storage.cassandra import ChatMessage
            accounts = {}
            error = None
            try:
                session = cql_connection.get_session()
                statement = SimpleStatement(
                    'SELECT account, created_at FROM {}.{} WHERE content_type=%s ALLOW FILTERING'.format(
                        CassandraConfig.keyspace, ChatMessage.__table_name__),
                    fetch_size=1000)
                for row in session.execute(statement, [self.ACCOUNT_DELETE_REQUEST_TYPE], timeout=120):
                    entry = accounts.setdefault(row['account'], {'requests': 0, 'last_request': None})
                    entry['requests'] += 1
                    created = str(row['created_at']) if row['created_at'] is not None else None
                    if created and (entry['last_request'] is None or created > entry['last_request']):
                        entry['last_request'] = created
            except Exception as e:
                error = str(e)
            reactor.callFromThread(deferred.callback, assemble(accounts, error))

        query_marked()
        return deferred

    @app.route('/accounts/<string:account>/info', methods=['GET'])
    def account_info(self, request, account):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        account = account.strip().lower()
        use_cassandra = CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points
        if not use_cassandra:
            return self._account_info_file(account)

        deferred = defer.Deferred()

        @run_in_thread('cassandra')
        def query_account():
            from cassandra.cqlengine import connection as cql_connection
            from .models.storage.cassandra import (ChatAccount, ChatMessage,
                                                   PublicKey, PushTokens)
            result = {'account': account, 'backend': 'cassandra'}
            try:
                accounts = list(ChatAccount.objects(ChatAccount.account == account))
                result['found'] = bool(accounts)
                if accounts:
                    acc = accounts[0]
                    result['api_token'] = acc.api_token
                    result['last_login'] = str(acc.last_login) if acc.last_login is not None else None
                    if acc.api_token:
                        try:
                            session = cql_connection.get_session()
                            row = session.execute('SELECT TTL(api_token) AS ttl FROM {}.{} WHERE account=%s'.format(
                                CassandraConfig.keyspace, ChatAccount.__table_name__), [account])
                            result['token_ttl'] = row.one()['ttl']
                        except Exception:
                            result['token_ttl'] = None
                    messages = ChatMessage.objects(ChatMessage.account == account).limit(None)
                    result['messages'] = self._categorize_messages(messages, account)
                username, _, domain = account.partition('@')
                tokens = PushTokens.objects(PushTokens.username == username, PushTokens.domain == domain)
                result['push_tokens'] = [{'app_id': token.app_id, 'device_id': token.device_id,
                                          'platform': token.platform, 'user_agent': token.user_agent,
                                          'token': token.device_token or ''}
                                         for token in tokens]
                keys = PublicKey.objects(PublicKey.account == account)
                result['public_keys'] = [key.public_key for key in keys]
            except Exception as e:
                result['error'] = str(e)
            reactor.callFromThread(deferred.callback, json.dumps(result))

        query_account()
        return deferred

    # ------------------------------------------------------------------
    # Message types — per-account breakdown by content type for the
    # Messages tab (like sylk-dump-message-cassandra <account> --types),
    # and per-type deletion (like sylk-delete-cassandra <account>
    # --type T --apply, but matching the content type EXACTLY, never by
    # prefix, so a delete button removes exactly what its row shows).
    # Like the CLI, deletion only removes ChatMessage rows.
    # ------------------------------------------------------------------

    # Two live-location ticks to the same contact closer together than
    # this are treated as the same sharing session (so only the first is
    # kept as a "share start"). Used only for encrypted ticks, whose
    # start-vs-update pointer we cannot read; plaintext ticks are
    # classified exactly by their metadataId.
    LOCATION_SESSION_GAP_SECONDS = 300

    PGP_MESSAGE_HEADER = '-----BEGIN PGP MESSAGE-----'

    @staticmethod
    def _as_text(value):
        """Normalise a stored column value for JSON output: bytes decode as
        UTF-8, None stays None (so the UI shows an em-dash), everything else
        is coerced to str. Used for the cleartext `metadata` column."""
        if isinstance(value, (bytes, bytearray)):
            return value.decode('utf-8', 'ignore')
        return None if value is None else str(value)

    @classmethod
    def _metadata_action(cls, content, content_type):
        """Determine the action of an application/sylk-message-metadata
        message. Returns (action, encrypted, metadata_id):

          * action       — the metadata 'action' string, or None when the
                            row is not sylk-message-metadata.
          * encrypted     — True when the body is a PGP blob. Only
                            location metadata is ever encrypted, so an
                            encrypted metadata row is a live-location tick
                            (action reported as 'location').
          * metadata_id   — for plaintext location metadata, the origin
                            pointer: None on the share-start tick, set on
                            every follow-up update tick. None (unknown)
                            for encrypted ticks.
        """
        if content_type != 'application/sylk-message-metadata':
            return None, False, None
        if isinstance(content, (bytes, bytearray)):
            content = content.decode('utf-8', 'ignore')
        text = (content or '').strip()
        if text.startswith(cls.PGP_MESSAGE_HEADER):
            return 'location', True, None
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return 'unknown', False, None
        if not isinstance(data, dict):
            return 'unknown', False, None
        return str(data.get('action') or 'unknown'), False, data.get('metadataId')

    # The full cleartext `action` vocabulary of an
    # application/sylk-location-sharing tick, per
    # docs/messages/sylk-location-sharing-v1.md. Every message now carries an
    # explicit action, set by the sender and stored verbatim as
    # related_action (no re-derivation) — so the admin classifier trusts it
    # directly rather than inferring the purpose from one_shot / metadataId.
    _LOCATION_ACTIONS = frozenset((
        # coordinate-bearing (carry an encrypted `value`)
        'location_once', 'location_start', 'location_update',
        'meeting_request', 'meeting_start', 'meeting_update',
        # coordinate-free lifecycle signals (no `value`)
        'location_request', 'location_stop',
        'meeting_accept', 'meeting_reject', 'meeting_end'))

    # The coordinate-free lifecycle subset — the signals that ride the
    # sylk-location-sharing envelope with no coordinates. Kept for reference;
    # anything value-bearing is a coordinate tick.
    _LOCATION_SIGNAL_ACTIONS = frozenset((
        'location_request', 'location_stop',
        'meeting_accept', 'meeting_reject', 'meeting_end'))

    @classmethod
    def _related_action(cls, content, content_type, metadata=None):
        """related_action label derived from the CLEARTEXT envelope only.

        Live-location ticks migrated to the application/sylk-location-sharing
        payload model: the lifecycle fields ride in the clear as a JSON
        envelope ({..., "value": "<PGP coords blob>"}), so every tick can be
        labelled WITHOUT decrypting the coordinates. Every tick now carries an
        explicit cleartext `action` naming its purpose, so it is returned
        verbatim for the whole vocabulary (see _LOCATION_ACTIONS):

          * location_once / location_start / location_update
          * meeting_request / meeting_start / meeting_update
          * location_request / location_stop
          * meeting_accept / meeting_reject / meeting_end

        Where that envelope lives depends on the payload version — the
        message body up to version 1, the metadata column from version 2 on —
        so it is read through location_envelope, which handles both (see
        .location).

        A row without a recognised explicit action falls back to the legacy
        one_shot / metadataId heuristics (one_shot -> 'location_once', a
        metadataId pointer -> 'location_update', else the origin 'location').

        The legacy application/sylk-message-metadata model is mapped to the
        same vocabulary via _metadata_action. Returns None for everything
        else (plain chat, receipts, files, ...).
        """
        if content_type == LOCATION_CONTENT_TYPE:
            data = location_envelope(content_type, content, metadata)
            if not data:
                return 'location'
            action = data.get('action')
            if action in cls._LOCATION_ACTIONS:
                return str(action)
            # defensive fallback for a row that predates explicit actions
            if data.get('one_shot'):
                return 'location_once'
            if data.get('metadataId') is not None:
                return 'location_update'
            return 'location'
        if content_type == 'application/sylk-message-metadata':
            action, encrypted, metadata_id = cls._metadata_action(content, content_type)
            if action == 'location':
                return 'location_update' if metadata_id is not None else 'location'
            return action
        return None

    @classmethod
    def _location_session_id(cls, content, content_type, metadata=None):
        """The cleartext sessionId that groups every tick of one live-location
        / meet session — the origin and all its update ticks carry it, so the
        admin UI can nest the updates under their origin. Read from the
        sylk-location-sharing envelope — the metadata column for a version 2
        payload, the message body for version 1; None for a one-shot (which
        omits sessionId) or any non-location row."""
        return location_session_id(content_type, content, metadata)

    @classmethod
    def _mark_location_updates(cls, day_messages):
        """Stamp every row with an `is_update` flag instead of dropping any:
        True for a live-location / meet UPDATE tick (a follow-up that only
        refreshes an already-shown bubble), False for a standalone event
        (origin, one-shot, lifecycle signal, or any non-location row).

        Nothing is removed — the admin UI keeps the full tick list and folds
        the updates on the client, so both the folded ("standalone events
        only") and the full ("every tick") views are available without a
        refetch. Expects the list already sorted by (created_at, message_id);
        consumes the internal '_loc' marker set by the caller."""
        last_start = {}   # (contact, direction) -> datetime of last location tick
        for message in day_messages:
            loc = message.pop('_loc', None)
            if loc is None:
                message['is_update'] = False   # not a location tick — standalone
                continue
            try:
                when = datetime.datetime.strptime(
                    message['created_at'][:19], '%Y-%m-%d %H:%M:%S')
            except (ValueError, TypeError):
                when = None
            key = (message['contact'], message['direction'])
            if loc['encrypted']:
                # Pointer unreadable: a tick within the session gap of the
                # previous location tick to this contact is an update.
                previous = last_start.get(key)
                is_start = (previous is None or when is None
                            or (when - previous).total_seconds()
                            > cls.LOCATION_SESSION_GAP_SECONDS)
            else:
                # Plaintext / explicit action: an update tick is flagged.
                is_start = not loc['is_update']
            if when is not None:
                last_start[key] = when
            message['is_update'] = not is_start
        return day_messages

    @classmethod
    def _message_type_stats(cls, messages, get, contact_filter, date_filter):
        """Message counts by content type, with the admin drill-down
        filters applied: contact narrows to one contact and date_filter
        is a drill-down prefix ('', YYYY, YYYY-MM or YYYY-MM-DD) that
        narrows to that year, month or day. date_counts holds the next
        drill-down level below the current selection — messages per
        year, per month of the selected year, or per day of the
        selected month — like the client-side date filter.

        The two filters cross-scope each other's counters, so the
        drill-down works in one direction at a time: with a contact
        selected the date counters cover only that contact (until the
        contact is reset), and with a date selected the contact list
        and its counters cover only that period (until the date is
        reset).

        When the drill-down reaches a full day (date_filter is
        YYYY-MM-DD) the result also carries day_messages: that day's
        messages (honouring the contact filter) sorted by timestamp,
        without the message content, so the admin can see the individual
        messages behind the type summary."""
        by_type = {}
        contacts = {}
        date_counts = {}
        day_messages = []   # per-message list, only when a full day is selected
        oldest = newest = None
        level = len(date_filter)
        want_list = level == 10
        for message in messages:
            contact = (get(message, 'contact') or '').strip().lower()
            created = str(get(message, 'created_at') or get(message, 'timestamp') or '')
            date_match = not date_filter or created.startswith(date_filter)
            if date_match:
                # contact counters are scoped by the date filter
                contacts[contact] = contacts.get(contact, 0) + 1
            if contact_filter and contact != contact_filter:
                continue
            # date counters are scoped by the contact filter
            if created:
                if level == 0:
                    key = created[:4]
                elif created.startswith(date_filter):
                    key = created[5:7] if level == 4 else created[8:10] if level == 7 else None
                else:
                    key = None
                if key:
                    date_counts[key] = date_counts.get(key, 0) + 1
            if not date_match:
                continue
            content_type = get(message, 'content_type') or 'unknown'
            by_type[content_type] = by_type.get(content_type, 0) + 1
            if created:
                oldest = created if oldest is None or created < oldest else oldest
                newest = created if newest is None or created > newest else newest
            if want_list:
                msg_ts = str(get(message, 'msg_timestamp') or '')
                _raw_content = get(message, 'content')
                if isinstance(_raw_content, (bytes, bytearray)):
                    _raw_content = _raw_content.decode('utf-8', 'ignore')
                _raw_metadata = cls._as_text(get(message, 'metadata'))
                action, encrypted, metadata_id = cls._metadata_action(
                    _raw_content, content_type)
                related = cls._related_action(_raw_content, content_type, _raw_metadata)
                row = {'message_id': get(message, 'message_id') or '',
                       'created_at': created[:19],
                       'timestamp': msg_ts[:19] or None,
                       'direction': get(message, 'direction') or '',
                       'contact': contact,
                       'content_type': content_type,
                       'state': get(message, 'state') or '',
                       'disposition': list(get(message, 'disposition') or []),
                       'action': action,
                       'related_action': related,
                       'metadata': _raw_metadata,
                       'session': cls._location_session_id(_raw_content, content_type, _raw_metadata),
                       'content': _raw_content,
                       'encrypted': encrypted}
                # Mark location/meet UPDATE ticks so the post-sort pass keeps
                # only the origins and drops the follow-up update ticks.
                if content_type == LOCATION_CONTENT_TYPE:
                    # Explicit cleartext action — classify the tick exactly
                    # (both live-location and meet trails), no time-gap
                    # guessing needed for this payload model.
                    if related in ('location_update', 'meeting_update'):
                        row['_loc'] = {'encrypted': False, 'is_update': True}
                elif action == 'location':
                    # Legacy sylk-message-metadata tick: the encrypted variant
                    # has no readable pointer, so _mark_location_updates falls
                    # back to the per-contact time gap.
                    row['_loc'] = {'encrypted': encrypted,
                                   'is_update': bool(metadata_id)}
                day_messages.append(row)
        # the day's messages, sorted by timestamp (created_at is the stored
        # order and the table's clustering key, so it always exists)
        day_messages.sort(key=lambda m: (m['created_at'], m['message_id']))
        # Flag each row as origin vs update (is_update) but keep them all —
        # the UI shows every tick by default and can fold the updates on the
        # client. An origin (live-share start, meet start, one-shot) is a
        # standalone event; its rapid follow-up ticks only refresh the
        # coordinates of an already-shown bubble. sylk-location-sharing ticks
        # are classified exactly by their explicit cleartext action
        # (location_update / meeting_update above). Legacy
        # sylk-message-metadata plaintext ticks are classified by metadataId;
        # their encrypted variant (whose pointer we cannot read) uses a
        # per-contact time gap — a tick following a > LOCATION_SESSION_GAP_SECONDS
        # quiet period starts a new share, closer ticks are updates.
        day_messages = cls._mark_location_updates(day_messages)
        contact_list = [{'name': name, 'count': count} for name, count in contacts.items()]
        contact_list.sort(key=lambda entry: (-entry['count'], entry['name']))
        by_type = dict(sorted(by_type.items(), key=lambda item: -item[1]))
        return {'by_type': by_type, 'total': sum(by_type.values()),
                'contacts': contact_list,
                'date_counts': dict(sorted(date_counts.items())),
                'day_messages': day_messages if want_list else None,
                'oldest': oldest[:19] if oldest else None,      # trim milliseconds
                'newest': newest[:19] if newest else None}

    @staticmethod
    def _date_prefix_arg(value):
        # a date drill-down prefix: YYYY, YYYY-MM or YYYY-MM-DD
        value = (value or '').strip()[:10]
        patterns = {4: 'dddd', 7: 'dddd-dd', 10: 'dddd-dd-dd'}
        pattern = patterns.get(len(value))
        if pattern and all((c == '-') == (p == '-') and (p == '-' or c.isdigit())
                           for c, p in zip(value, pattern)):
            return value
        return ''

    @app.route('/messages/types/<string:account>', methods=['GET'])
    def message_types(self, request, account):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        account = account.strip().lower()
        args = request.args or {}
        contact_filter = args.get(b'contact', [b''])[0].decode('utf-8', 'replace').strip().lower()
        date_filter = self._date_prefix_arg(args.get(b'date', [b''])[0].decode('utf-8', 'replace'))
        use_cassandra = CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points

        if not use_cassandra:
            messages = []
            try:
                path = os.path.join(FileStorageConfig.storage_dir.normalized, 'conversations',
                                    account[0], '{}_messages.json'.format(account))
                with open(path) as f:
                    messages = json.load(f)
            except (OSError, IOError, ValueError):
                pass
            stats = self._message_type_stats(messages, lambda m, k: m.get(k),
                                             contact_filter, date_filter)
            return json.dumps(dict(stats, account=account, backend='file', can_delete=False,
                                   contact=contact_filter, date=date_filter))

        deferred = defer.Deferred()

        @run_in_thread('cassandra')
        def query_types():
            result = {'account': account, 'backend': 'cassandra', 'can_delete': True,
                      'contact': contact_filter, 'date': date_filter}
            from .models.storage.cassandra import ChatMessage
            try:
                messages = ChatMessage.objects(ChatMessage.account == account).limit(None)
                result.update(self._message_type_stats(messages, lambda m, k: getattr(m, k, None),
                                                       contact_filter, date_filter))
            except Exception as e:
                result['error'] = str(e)
            reactor.callFromThread(deferred.callback, json.dumps(result))

        query_types()
        return deferred

    @app.route('/messages/delete/<string:account>', methods=['POST'])
    def delete_messages_by_type(self, request, account):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        account = account.strip().lower()
        raw = request.content.read() if request.content else b''
        try:
            payload = json.loads(raw.decode('utf-8')) if raw else {}
        except (UnicodeDecodeError, ValueError):
            payload = {}
        content_type = (payload.get('content_type') or '').strip()
        if not content_type:
            request.setResponseCode(400)
            return json.dumps({'ok': False, 'error': 'content_type is required'})
        contact_filter = (payload.get('contact') or '').strip().lower()
        date_filter = self._date_prefix_arg(payload.get('date'))
        # same rules the UI enforces: file transfers are deleted from the
        # File transfers tab (files included); text messages only for a
        # selected day, to avoid wiping whole conversations by accident
        if content_type.startswith(self.FILE_TRANSFER_CONTENT_TYPE):
            request.setResponseCode(400)
            return json.dumps({'ok': False, 'error': 'file-transfer messages are deleted from the File transfers tab'})
        if content_type.startswith('text/') and len(date_filter) != 10:
            request.setResponseCode(400)
            return json.dumps({'ok': False, 'error': 'text messages can only be deleted with a day selected'})
        use_cassandra = CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points
        if not use_cassandra:
            request.setResponseCode(501)
            return json.dumps({'ok': False, 'error': 'deletion is only supported on the Cassandra backend'})

        log.info('[admin] delete messages requested for {} with type {}{}{}'.format(
            account, content_type,
            ' contact {}'.format(contact_filter) if contact_filter else '',
            ' date {}'.format(date_filter) if date_filter else ''))
        deferred = defer.Deferred()

        @run_in_thread('cassandra')
        def delete_matching():
            from .models.storage.cassandra import ChatMessage
            result = {'ok': True, 'account': account, 'content_type': content_type,
                      'contact': contact_filter, 'date': date_filter}
            deleted = 0

            def matches(message):
                if message.content_type != content_type:
                    return False
                if contact_filter and (message.contact or '').strip().lower() != contact_filter:
                    return False
                if date_filter and not str(message.created_at or '').startswith(date_filter):
                    return False
                return True

            try:
                matched = [message for message in ChatMessage.objects(ChatMessage.account == account).limit(None)
                           if matches(message)]
                for message in matched:
                    message.delete()
                    deleted += 1
            except Exception as e:
                result['ok'] = False
                result['error'] = str(e)
            result['deleted'] = deleted
            log.info('[admin] deleted {} {} message(s) for {}'.format(deleted, content_type, account))
            reactor.callFromThread(deferred.callback, json.dumps(result))

        delete_matching()
        return deferred

    # ------------------------------------------------------------------
    # Account purge — permanently remove ALL server-side data of one
    # account, like 'sylk-db remove all <account>': every ChatMessage
    # row, the chat_accounts row (and its API token), all push tokens
    # and the PGP public key. In addition the account's shared files are
    # removed from the file-transfer store (both the plain-named sender
    # directory and the legacy hashed ones older releases wrote).
    # ------------------------------------------------------------------

    @app.route('/accounts/<string:account>/purge', methods=['POST'])
    def purge_account(self, request, account):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        account = account.strip().lower()
        if '@' not in account:
            request.setResponseCode(400)
            return json.dumps({'ok': False, 'error': 'invalid account'})
        use_cassandra = CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points
        log.info('[admin] PURGE requested for account {}'.format(account))

        def purge_transfers():
            """Remove the account's sender directories from the
            file-transfer store; returns files/bytes removed."""
            root = GeneralConfig.file_transfer_dir.normalized
            removed_files, removed_bytes = 0, 0
            dropped = []
            for name in (account, self._hash_uri(account), self._hash_uri('sip:' + account)):
                base = os.path.join(root, name[:1], name)
                if not os.path.isdir(base):
                    continue
                for receiver in os.listdir(base):
                    try:
                        dropped.extend(os.path.join(name[:1], name, receiver, transfer_id) for transfer_id in os.listdir(os.path.join(base, receiver)))
                    except OSError:
                        pass
                for dirpath, dirnames, filenames in os.walk(base):
                    for filename in filenames:
                        try:
                            removed_bytes += os.path.getsize(os.path.join(dirpath, filename))
                            removed_files += 1
                        except OSError:
                            pass
                rmtree(base, ignore_errors=True)
            FileLocations().dropped(dropped)
            self._du_cache.pop(root, None)   # invalidate the cached tile size
            return {'transfer_files': removed_files, 'transfer_bytes': removed_bytes}

        if use_cassandra:
            db_deferred = defer.Deferred()

            @run_in_thread('cassandra')
            def purge_db():
                from .models.storage.cassandra import (ChatAccount, ChatMessage,
                                                       PublicKey, PushTokens)
                counts = {}
                try:
                    deleted = 0
                    transfers = []
                    for message in ChatMessage.objects(ChatMessage.account == account).limit(None):
                        if (message.content_type or '').startswith(self.FILE_TRANSFER_CONTENT_TYPE) and message.contact:
                            transfers.append((message.message_id, message.contact))
                        message.delete()
                        deleted += 1
                    counts['messages'] = deleted
                    # with SIP Thor, the account's sent files on the other nodes, as purge_transfers removes them here
                    file_locations = FileLocations()
                    if file_locations.enabled:
                        names = {account, self._hash_uri(account), self._hash_uri('sip:' + account)}
                        remote = 0
                        for transfer_id, contact in transfers:
                            folders = [folder for folder in transfer_folder_names(account, contact, transfer_id) if folder.split(os.sep)[1] in names]
                            remote += len(file_locations.release(transfer_id, folders))
                        counts['transfer_locations'] = remote
                    deleted = 0
                    for acc in ChatAccount.objects(ChatAccount.account == account):
                        acc.delete()
                        deleted += 1
                    counts['account_rows'] = deleted
                    username, _, domain = account.partition('@')
                    deleted = 0
                    for token in PushTokens.objects(PushTokens.username == username, PushTokens.domain == domain):
                        token.delete()
                        deleted += 1
                    counts['push_tokens'] = deleted
                    deleted = 0
                    for key in PublicKey.objects(PublicKey.account == account):
                        key.delete()
                        deleted += 1
                    counts['public_keys'] = deleted
                except Exception as e:
                    counts['error'] = str(e)
                reactor.callFromThread(db_deferred.callback, counts)

            purge_db()
        else:
            def purge_file_backend():
                counts = {}
                try:
                    TokenStorage().removeAll(account)
                    storage = MessageStorage()
                    storage.remove_account(account)
                    storage.remove_public_key(account)
                    conversations_dir = os.path.join(FileStorageConfig.storage_dir.normalized, 'conversations')
                    for suffix in ('_messages.json', '_id_timestamp.json'):
                        path = os.path.join(conversations_dir, account[0], account + suffix)
                        try:
                            os.remove(path)
                        except OSError:
                            pass
                    counts['messages'] = counts['account_rows'] = counts['push_tokens'] = counts['public_keys'] = -1
                except Exception as e:
                    counts['error'] = str(e)
                return counts
            db_deferred = threads.deferToThread(purge_file_backend)

        def purge_account_storage():
            files, size = AccountStorage().purge(account)
            CallPolicies().forget(account)
            return {'storage_objects': files, 'storage_bytes': size, 'call_links': call_links.CallLinks().purge(account)}

        dl = defer.DeferredList([db_deferred, threads.deferToThread(purge_transfers), threads.deferToThread(purge_account_storage)],
                                consumeErrors=True)

        def assemble(results):
            (db_ok, db_value), (ft_ok, ft_value), (st_ok, st_value) = results
            result = {'ok': True, 'account': account}
            if db_ok:
                result.update(db_value)
                if 'error' in db_value:
                    result['ok'] = False
            else:
                result['ok'] = False
                result['error'] = str(db_value.value)
            if ft_ok:
                result.update(ft_value)
            else:
                result['ok'] = False
                result.setdefault('error', str(ft_value.value))
            if st_ok:
                result.update(st_value)
            else:
                result['ok'] = False
                result.setdefault('error', str(st_value.value))
            log.info('[admin] purged account {}: {}'.format(account, result))
            return json.dumps(result)
        dl.addCallback(assemble)
        return dl

    # ------------------------------------------------------------------
    # Message dump — fetch a specific message by account + message id,
    # like 'sylk-dump-message-cassandra <account> --id ID'. Fast path
    # resolves created_at through chat_message_created_at_by_id and does
    # a primary-key read; if the mapping is gone (expired TTL) it falls
    # back to scanning the account partition like the CLI does.
    # ------------------------------------------------------------------

    @staticmethod
    def _dump_message_row(created_at, direction, contact, content_type, state, disposition, timestamp, content, metadata=None):
        if isinstance(content, (bytes, bytearray)):
            content = content.decode('utf-8', 'ignore')
        if isinstance(metadata, (bytes, bytearray)):
            metadata = metadata.decode('utf-8', 'ignore')
        return {'created_at': str(created_at) if created_at is not None else None,
                'timestamp': str(timestamp) if timestamp is not None else None,
                'direction': direction, 'contact': contact, 'content_type': content_type,
                'state': state, 'disposition': list(disposition or []),
                'metadata': metadata if metadata is None else str(metadata),
                'content': content}

    @app.route('/messages/dump/<string:account>/<string:message_id>', methods=['GET'])
    def dump_message(self, request, account, message_id):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        return self._lookup_message(account, message_id)

    # ------------------------------------------------------------------
    # Public single-message view — deliberately NOT behind _check_auth so
    # a message can be shared by URL (e.g. mailed to someone without an
    # admin account). The link carries both the account and the message
    # id; the message id is a UUID, so a link cannot be guessed, but
    # anyone holding one can read that message in full. Only ever hand
    # these out to people who are allowed to see the message.
    # Served at  <admin>/public/message?account=<uri>&id=<message-id>
    # and rendered by the '#messages?account=..&id=..' view of the UI.
    # ------------------------------------------------------------------

    @app.route('/public/message', methods=['GET'])
    def public_message(self, request):
        request.setHeader('Content-Type', 'application/json')
        # no caching: the message may be deleted from the admin UI
        request.setHeader('Cache-Control', 'no-store')

        def arg(name):
            values = request.args.get(name.encode(), [])
            if not values:
                return ''
            value = values[0]
            return value.decode('utf-8', 'replace') if isinstance(value, bytes) else value

        account = arg('account').strip().lower()
        message_id = arg('id').strip()
        if not account or not message_id:
            request.setResponseCode(400)
            return json.dumps({'error': 'account and id are required'})
        # This route is unauthenticated and the file backend derives a path
        # from the account, so only accept something that looks like a SIP
        # address: exactly one '@', and no path separators or dot segments.
        if (account.count('@') != 1 or not all(account.partition('@'))
                or any(c in account for c in '/\\') or '.' == account[0]
                or '..' in account):
            request.setResponseCode(400)
            return json.dumps({'error': 'invalid account'})
        log.info('[admin] public message view requested for {} (id={})'.format(
            account, message_id))
        return self._lookup_message(account, message_id, public=True)

    def _lookup_message(self, account, message_id, public=False):
        """Load one message by account + message id. Shared by the
        authenticated dump endpoint and the public share view; `public`
        only tags the result so the UI knows which view it is rendering."""
        account = account.strip().lower()
        message_id = message_id.strip()
        use_cassandra = CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points

        if not use_cassandra:
            result = {'account': account, 'message_id': message_id, 'backend': 'file',
                      'public': public}
            messages = []
            try:
                path = os.path.join(FileStorageConfig.storage_dir.normalized, 'conversations',
                                    account[0], '{}_messages.json'.format(account))
                with open(path) as f:
                    messages = json.load(f)
            except (OSError, IOError, ValueError):
                pass
            rows = [self._dump_message_row(m.get('created_at'), m.get('direction'), m.get('contact'),
                                           m.get('content_type'), m.get('state'), m.get('disposition'),
                                           m.get('timestamp'), m.get('content'), m.get('metadata'))
                    for m in messages if m.get('message_id') == message_id]
            result['found'] = bool(rows)
            result['messages'] = rows[:10]
            return json.dumps(result)

        deferred = defer.Deferred()

        @run_in_thread('cassandra')
        def query_message():
            from .models.storage.cassandra import ChatMessage, ChatMessageIdMapping
            result = {'account': account, 'message_id': message_id, 'backend': 'cassandra',
                      'public': public}
            rows = []
            try:
                mappings = list(ChatMessageIdMapping.objects(ChatMessageIdMapping.message_id == message_id))
                if mappings and mappings[0].created_at is not None:
                    rows = list(ChatMessage.objects(ChatMessage.account == account,
                                                    ChatMessage.created_at == mappings[0].created_at,
                                                    ChatMessage.message_id == message_id))
                if not rows:
                    # mapping expired or missing — scan the account partition
                    rows = [m for m in ChatMessage.objects(ChatMessage.account == account).limit(None)
                            if m.message_id == message_id]
                    result['scanned'] = True
            except Exception as e:
                result['error'] = str(e)
            result['found'] = bool(rows)
            result['messages'] = [self._dump_message_row(m.created_at, m.direction, m.contact,
                                                         m.content_type, m.state, m.disposition,
                                                         m.msg_timestamp, m.content,
                                                         getattr(m, 'metadata', None))
                                  for m in rows[:10]]
            reactor.callFromThread(deferred.callback, json.dumps(result))

        query_message()
        return deferred

    @app.route('/storage/messages', methods=['GET'])
    def storage_messages_count(self, request):
        """Total messages in the DB. Deliberately a separate endpoint,
        triggered from the UI's 'Count' button rather than on every
        Storage load: on Cassandra it is a full scan of
        chat_messages_by_timestamp (SELECT COUNT(*)), which can take a
        while on a big cluster. Rows expired by the one-year TTL are not
        included. On the file backend it walks every *_messages.json."""
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        started = time.time()
        use_cassandra = CASSANDRA_MODULES_AVAILABLE and CassandraConfig.cluster_contact_points

        def finish(result):
            result['elapsed'] = round(time.time() - started, 1)
            return json.dumps(result)

        if use_cassandra:
            deferred = defer.Deferred()

            @run_in_thread('cassandra')
            def count_messages():
                from .models.storage.cassandra import ChatMessage
                try:
                    total = ChatMessage.objects.timeout(120).count()
                except Exception as e:
                    reactor.callFromThread(deferred.callback, {'error': str(e)})
                else:
                    reactor.callFromThread(deferred.callback, {'total': total})

            count_messages()
            return deferred.addCallback(finish)
        else:
            def count_files():
                conversations_dir = os.path.join(FileStorageConfig.storage_dir.normalized, 'conversations')
                total = 0
                for dirpath, dirnames, filenames in os.walk(conversations_dir):
                    for filename in filenames:
                        if filename.endswith('_messages.json'):
                            try:
                                with open(os.path.join(dirpath, filename)) as f:
                                    total += len(json.load(f))
                            except (OSError, IOError, ValueError):
                                pass
                return {'total': total}
            return threads.deferToThread(count_files).addCallback(finish)

    # ------------------------------------------------------------------
    # Videoroom lookup — used by sip-janus-bridge and similar tooling to
    # translate the SIP-side room URI (e.g. 299472434@videoconference...)
    # into the random numeric Janus room id sylkserver assigned at
    # create time. Authenticated via http_management_auth_secret.
    # ------------------------------------------------------------------

    @app.route('/rooms', methods=['GET'])
    def list_rooms(self, request):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        rooms = []
        for room in SylkWebSocketServerFactory.videorooms:
            try:
                sessions = len(room._sessions)
            except AttributeError:
                sessions = 0
            rooms.append({
                'uri': room.uri,
                'janus_room_id': room.id,
                'sessions': sessions,
                'stereo': bool(getattr(room, 'stereo', False)),
            })
        return json.dumps({'rooms': rooms})

    @app.route('/rooms/<string:uri>', methods=['GET'])
    def get_room_by_uri(self, request, uri):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        # Klein passes the path segment URL-decoded already; videoroom keys
        # are stored as-is (lower-cased at create time by sylkserver).
        key = uri.lower()
        if key not in SylkWebSocketServerFactory.videorooms:
            request.setResponseCode(404)
            return json.dumps({'error': 'no such room', 'uri': uri})
        room = SylkWebSocketServerFactory.videorooms[key]
        try:
            sessions = len(room._sessions)
        except AttributeError:
            sessions = 0
        return json.dumps({
            'uri': room.uri,
            'janus_room_id': room.id,
            'sessions': sessions,
            'stereo': bool(getattr(room, 'stereo', False)),
        })

    @app.route('/rooms/by-id/<int:janus_room_id>', methods=['GET'])
    def get_room_by_id(self, request, janus_room_id):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        if janus_room_id not in SylkWebSocketServerFactory.videorooms:
            request.setResponseCode(404)
            return json.dumps({
                'error': 'no such room',
                'janus_room_id': janus_room_id,
            })
        room = SylkWebSocketServerFactory.videorooms[janus_room_id]
        try:
            sessions = len(room._sessions)
        except AttributeError:
            sessions = 0
        return json.dumps({
            'uri': room.uri,
            'janus_room_id': room.id,
            'sessions': sessions,
            'stereo': bool(getattr(room, 'stereo', False)),
        })

    @staticmethod
    def _room_participants(room):
        """Build the unified participant list for a Videoroom.

        Two populations are merged:
          * WebRTC publishers — the VideoroomSessionInfo objects in
            room._sessions with type 'publisher' (the audio bridge is
            tagged 'bridge' and excluded; subscriber feeds are skipped).
            Their `target_id` is the gateway videoroom session id.
          * SIP callers behind the audio bridge — room.sip_participants,
            rebuilt from every conference-info NOTIFY. Their `target_id`
            is the conference focus's per-session participant id.

        `target_id` is what the kick / mute endpoints address.
        """
        # Reverse map: WebRTC videoroom session id -> conference focus
        # participant id (pid). Audio-level datagrams are keyed by pid, so
        # this lets the UI match levels to WebRTC rows (SIP rows already
        # use the pid as their target_id). Built from the room's
        # NOTIFY-derived webrtc_participants_by_pid {pid: session}.
        session_id_to_pid = {}
        for pid, sess in (getattr(room, 'webrtc_participants_by_pid', None) or {}).items():
            sid = getattr(sess, 'id', None)
            if sid is not None:
                session_id_to_pid[sid] = pid
        participants = []
        for session in list(room._sessions):
            if getattr(session, 'type', None) != 'publisher':
                continue
            account = getattr(session, 'account', None)
            participants.append({
                'kind': 'webrtc',
                'target_id': session.id,
                'session_id': session.id,
                'audio_pid': session_id_to_pid.get(session.id),
                'janus_pid': getattr(session, 'publisher_id', None),
                'uri': getattr(account, 'id', None),
                'display_name': getattr(account, 'display_name', None),
                'user_agent': getattr(account, 'user_agent', None),
                'muted': None,  # source-controlled for WebRTC; not tracked here
                'slow_download': bool(getattr(session, 'slow_download', False)),
                'slow_upload': bool(getattr(session, 'slow_upload', False)),
            })
        for sp in list(getattr(room, 'sip_participants', None) or []):
            participants.append({
                'kind': 'sip',
                'target_id': sp.get('id'),
                'session_id': None,
                'audio_pid': sp.get('id'),
                'uri': sp.get('uri'),
                'display_name': sp.get('display_name'),
                'user_agent': sp.get('user_agent'),
                'muted': sp.get('muted'),
                'slow_download': False,
                'slow_upload': False,
            })
        # The audio bridge (sylk-janus-audio-bridge) — shown for visibility
        # only; it's infrastructure, so it carries no mute/kick actions and
        # no audio meter (its level is the conference mix, not a speaker).
        bridge = getattr(room, 'bridge_info', None)
        if bridge:
            participants.append({
                'kind': 'bridge',
                'target_id': bridge.get('id') or 'bridge',
                'session_id': None,
                'audio_pid': None,
                'janus_pid': None,
                'uri': bridge.get('uri'),
                'display_name': bridge.get('display_name') or 'Audio bridge',
                'user_agent': None,
                'muted': None,
                'slow_download': False,
                'slow_upload': False,
            })
        order = {'bridge': 0, 'webrtc': 1, 'sip': 2}
        participants.sort(key=lambda p: (order.get(p['kind'], 9), (p['uri'] or ''), str(p['target_id'])))
        return participants

    @app.route('/rooms/<string:uri>/participants', methods=['GET'])
    def get_room_participants(self, request, uri):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        key = uri.lower()
        if key not in SylkWebSocketServerFactory.videorooms:
            request.setResponseCode(404)
            return json.dumps({'error': 'no such room', 'uri': uri})
        room = SylkWebSocketServerFactory.videorooms[key]
        participants = self._room_participants(room)
        return json.dumps({
            'uri': room.uri,
            'janus_room_id': room.id,
            'participant_count': len(participants),
            'participants': participants,
        })

    # Latched WebRTC talking state is held until a stopped-talking event
    # arrives; if one is somehow missed (publisher dropped mid-talk) the
    # state would stick "on". Decay it after this many ms with no update.
    WEBRTC_TALKING_TTL_MS = 10000
    # SIP meter shaping. The focus reports pjmedia signal levels (0..255)
    # which are *mean* amplitude — for speech the mean sits low, so a raw
    # linear bar reads tiny even when it's loud (and doesn't track what you
    # hear). We instead drive the meter from the per-window PEAK and apply a
    # perceptual dB curve, matching how the sylk client VU meters look.
    #   FOCUS_DB_FLOOR: levels at/below this many dBFS read as 0 (also acts
    #                   as the silence gate — raise toward 0 for less
    #                   sensitivity, lower (e.g. -36) for more headroom).
    FOCUS_DB_FLOOR = -30.0
    FOCUS_SPEAKING_DISPLAY = 60  # of 255 on the shaped scale -> "speaking"

    @staticmethod
    def _focus_display_level(linear):
        # Map a 0..255 linear amplitude (peak) to a 0..255 perceptual meter
        # value via 20*log10, floored at FOCUS_DB_FLOOR (which doubles as a
        # noise gate so silence stays at 0).
        if linear <= 0:
            return 0
        db = 20.0 * math.log10(min(255.0, float(linear)) / 255.0)
        floor = AdminWebHandler.FOCUS_DB_FLOOR
        if db <= floor:
            return 0
        return int(round((1.0 - db / floor) * 255))

    @app.route('/rooms/<string:uri>/audio-levels', methods=['GET'])
    def get_room_audio_levels(self, request, uri):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        key = uri.lower()
        if key not in SylkWebSocketServerFactory.videorooms:
            request.setResponseCode(404)
            return json.dumps({'error': 'no such room', 'uri': uri})
        room = SylkWebSocketServerFactory.videorooms[key]
        participants = self._room_participants(room)
        # Two sources, merged per participant and keyed by target_id (the
        # same id the UI uses for each row):
        #   * SIP callers  -> conference focus UDP snapshot (continuous
        #                     0..255 RX level), keyed by focus pid.
        #   * WebRTC peers -> Janus talking/stopped-talking state (latched
        #                     speaker flag + a dBov-derived level), keyed
        #                     by Janus publisher_id.
        snap = AudioLevelUDPClient().latest_levels.get(key) or {}
        focus_levels = snap.get('levels', {}) if snap else {}
        focus_age = (int(max(0.0, (time.time() - snap.get('received', 0))) * 1000)
                     if snap else None)
        focus_stale = focus_age is None or focus_age > 3000
        talking_map = getattr(room, 'webrtc_talking', None) or {}
        now = time.time()
        out = {}
        for p in participants:
            tid = str(p['target_id'])
            if p['kind'] == 'sip':
                pid = p.get('audio_pid')
                v = focus_levels.get(pid) if pid else None
                # Drive the meter from the per-window peak (falls back to the
                # mean if a peak wasn't reported) and shape it perceptually.
                raw = int(v.get('rx_peak', v.get('rx', 0))) if v else 0
                display = self._focus_display_level(raw)
                out[tid] = {
                    'value': display, 'raw': raw,
                    'talking': (not focus_stale and display >= self.FOCUS_SPEAKING_DISPLAY),
                    'source': 'focus', 'stale': bool(focus_stale),
                }
            else:
                jpid = p.get('janus_pid')
                entry = talking_map.get(jpid) if jpid is not None else None
                if entry and (now - entry.get('ts', now)) * 1000 <= self.WEBRTC_TALKING_TTL_MS:
                    talking = bool(entry.get('talking'))
                    out[tid] = {
                        'value': int(entry.get('level', 0)) if talking else 0,
                        'talking': talking, 'source': 'janus',
                        'dbov': entry.get('dbov'), 'stale': False,
                    }
                else:
                    out[tid] = {'value': 0, 'talking': False, 'source': 'janus', 'stale': False}
        return json.dumps({
            'uri': uri,
            'scale': 255,
            'focus_age_ms': focus_age,
            'levels': out,
        })

    # ------------------------------------------------------------------
    # Moderation — kick / mute. These reuse the per-connection request
    # handlers (_RH_videoroom_remove / _RH_videoroom_mute_participant)
    # which already route correctly per participant type (Janus kick for
    # WebRTC, SIP REFER ;method=BYE/MUTE for callers behind the bridge).
    # They must run in the gateway's green thread, so we marshal onto it
    # via call_in_green_thread and reply to the browser with a queued ack.
    # ------------------------------------------------------------------

    @staticmethod
    def _pick_moderator(room, require_focus=False, exclude_session_id=None):
        """Return a WebRTC publisher session in the room to act as the
        moderator for a control request, or None. When require_focus is
        set, only a session whose chat leg reached a SIP focus qualifies
        (needed to REFER SIP participants)."""
        for session in list(room._sessions):
            if getattr(session, 'type', None) != 'publisher':
                continue
            if getattr(session, 'owner', None) is None:
                continue
            if exclude_session_id is not None and session.id == exclude_session_id:
                continue
            if require_focus:
                ch = getattr(session, 'chat_handler', None)
                sip = getattr(ch, 'sip_session', None) if ch is not None else None
                if sip is None or not getattr(sip, 'remote_focus', False):
                    continue
            return session
        return None

    class _AdminModerationRequest(object):
        """Minimal stand-in for a sylkrtc request object — the reused
        handlers only read these attributes."""
        def __init__(self, **kw):
            self.__dict__.update(kw)

    def _dispatch_moderation(self, room, moderator, method_name, req, label):
        """Run a moderation handler in the green thread, logging failures."""
        def _go():
            try:
                getattr(moderator.owner, method_name)(req)
            except Exception as e:
                room.log.warning('admin {} failed: {}'.format(label, e))
        call_in_green_thread(_go)

    @app.route('/rooms/<string:uri>/participants/<string:target_id>/kick', methods=['POST'])
    def kick_participant(self, request, uri, target_id):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        key = uri.lower()
        if key not in SylkWebSocketServerFactory.videorooms:
            request.setResponseCode(404)
            return json.dumps({'ok': False, 'error': 'no such room'})
        room = SylkWebSocketServerFactory.videorooms[key]
        # A WebRTC target is addressed by its own session id; a SIP target
        # by the focus participant id. Need a moderator that isn't the
        # target itself (the kick handler refuses self-kick), and one with
        # a focus chat leg when the target is SIP.
        is_sip = target_id not in room._id_map
        moderator = self._pick_moderator(room, require_focus=is_sip,
                                         exclude_session_id=target_id)
        if moderator is None:
            request.setResponseCode(409)
            return json.dumps({'ok': False,
                               'error': 'no eligible moderator session in room'})
        req = self._AdminModerationRequest(session=moderator.id,
                                           participants=[target_id])
        room.log.info('admin kick requested for {} in room {}'.format(target_id, room.uri))
        self._dispatch_moderation(room, moderator, '_RH_videoroom_remove', req,
                                  'kick {}'.format(target_id))
        return json.dumps({'ok': True, 'queued': True})

    @app.route('/rooms/<string:uri>/participants/<string:target_id>/mute', methods=['POST'])
    def mute_participant(self, request, uri, target_id):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        key = uri.lower()
        if key not in SylkWebSocketServerFactory.videorooms:
            request.setResponseCode(404)
            return json.dumps({'ok': False, 'error': 'no such room'})
        room = SylkWebSocketServerFactory.videorooms[key]
        raw = request.content.read() if request.content else b''
        try:
            payload = json.loads(raw.decode('utf-8')) if raw else {}
        except (UnicodeDecodeError, ValueError):
            payload = {}
        muted = bool(payload.get('muted', True))
        is_sip = target_id not in room._id_map
        moderator = self._pick_moderator(room, require_focus=is_sip)
        if moderator is None:
            request.setResponseCode(409)
            return json.dumps({'ok': False,
                               'error': 'no eligible moderator session in room'})
        req = self._AdminModerationRequest(session=moderator.id,
                                           participant_id=target_id, muted=muted)
        room.log.info('admin {} requested for {} in room {}'.format(
            'mute' if muted else 'unmute', target_id, room.uri))
        self._dispatch_moderation(room, moderator, '_RH_videoroom_mute_participant',
                                  req, '{} {}'.format('mute' if muted else 'unmute', target_id))
        return json.dumps({'ok': True, 'queued': True, 'muted': muted})

    @app.route('/metrics/daily', methods=['GET'])
    def metrics_daily(self, request):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')
        try:
            days = min(365, max(1, int(request.args.get(b'days', [b'30'])[0])))
        except (ValueError, TypeError):
            days = 30
        deferred = Metrics().get_daily(days)

        def fmt(result):
            day_list = [(datetime.datetime.utcnow() - datetime.timedelta(days=i)).strftime('%Y%m%d')
                        for i in range(days - 1, -1, -1)]
            metrics = {metric: [{'day': day, 'value': int((result.get(metric) or {}).get(day, 0))}
                                for day in day_list]
                       for metric in ('connections', 'registrations', 'accounts', 'sessions', 'sessions_audio', 'sessions_video', 'conferences', 'messages')}
            out = {'days': days, 'metrics': metrics}
            if 'error' in result:
                out['error'] = result['error']
            return json.dumps(out)
        deferred.addCallback(fmt)
        return deferred

    @app.route('/rooms/events', methods=['GET'])
    def rooms_events(self, request):
        """
        Server-Sent Events stream of videoroom lifecycle events.
        Each event is a `data: {...}\\n\\n` JSON payload with at least:
            type:  "room-created" | "room-destroyed"
            uri:   the room's SIP URI
            janus_room_id: numeric Janus room id
            stereo: whether the room has stereo audio (the audio bridge
                    then joins the SIP conference room in stereo)

        Klein keeps the response open as long as the Deferred we return
        below stays unfired. It fires only when the client disconnects.
        """
        self._check_auth(request)
        request.setHeader('Content-Type', 'text/event-stream')
        request.setHeader('Cache-Control', 'no-cache')
        request.setHeader('Connection', 'keep-alive')
        request.setHeader('Access-Control-Allow-Origin', '*')

        request.write(b': connected\n\n')

        # Seed with current set of live rooms so the client doesn't need
        # a separate /rooms call to bootstrap.
        for room in SylkWebSocketServerFactory.videorooms:
            payload = json.dumps({
                'type': 'room-created',
                'uri': room.uri,
                'janus_room_id': room.id,
                'stereo': bool(getattr(room, 'stereo', False)),
            })
            request.write(('data: ' + payload + '\n\n').encode('utf-8'))

        self._event_subscribers.add(request)

        # Send a comment every 25 s so the connection survives any
        # idle-timeout in proxies / HAProxy / load balancers.
        keepalive_call = reactor.callLater(25, self._sse_keepalive, request)

        # Return a Deferred that fires only when the peer disconnects —
        # this is what tells Klein to keep the HTTP response open.
        done = defer.Deferred()

        def _on_finish(_):
            self._event_subscribers.discard(request)
            if keepalive_call.active():
                keepalive_call.cancel()
            if not done.called:
                done.callback(None)
        request.notifyFinish().addBoth(_on_finish)
        return done

    def _sse_keepalive(self, request):
        try:
            request.write(b': keepalive\n\n')
        except Exception:
            self._event_subscribers.discard(request)
            return
        # Re-arm
        if request in self._event_subscribers:
            reactor.callLater(25, self._sse_keepalive, request)

    @app.route('/accounts/<string:account>', methods=['POST'])
    def confirm_account_deletion(self, request, account):
        self._check_auth(request)
        request.setHeader('Content-Type', 'application/json')

        # Read the POST body. cdrtool sends application/json; we
        # accept it as-is and fall back to logging the raw bytes
        # if it doesn't parse so the operator can spot a malformed
        # caller.
        raw = request.content.read() if request.content else b''
        try:
            payload = json.loads(raw.decode('utf-8')) if raw else {}
        except (UnicodeDecodeError, ValueError) as e:
            log.warning(f'[delete-account-api] {account}: malformed POST body ({e}); raw={raw[:200]!r}')
            payload = {}

        log.info(f'[delete-account-api] {account}: confirmation received, payload={json.dumps(payload, sort_keys=True)}')

        client_request_id = payload.get('client_request_id') if isinstance(payload, dict) else None
        if not client_request_id:
            log.info(f'[delete-account-api] {account}: no client_request_id in payload — cannot correlate to a chat-side message')
            return json.dumps({
                'ok': True,
                'matched': False,
                'reason': 'no_client_request_id_in_payload',
            })

        # Two-channel proof: the mobile/web client sent an
        # application/sylk-account-delete-request message to its
        # own AOR at request time, using client_request_id as the
        # message_id. A match here means the SIP-credential
        # holder INITIATED the request AND the email holder
        # CONFIRMED it — both halves of the round-trip accounted
        # for. Logging only at this stage; no storage cleanup.
        deferred = MessageStorage().find_message(
            account,
            client_request_id,
            content_type='application/sylk-account-delete-request',
        )

        def _on_result(matched):
            if matched:
                log.info(f'[delete-account-api] {account}: '
                         f'account deletion request match email confirmation request '
                         f'(client_request_id={client_request_id})')
            else:
                log.info(f'[delete-account-api] {account}: '
                         f'no user request has been found for the delete operation '
                         f'(client_request_id={client_request_id})')
            return json.dumps({
                'ok':                True,
                'matched':           bool(matched),
                'client_request_id': client_request_id,
            })

        deferred.addCallback(_on_result)
        return deferred
