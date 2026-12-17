
import json
import os
import random
import re
import secrets
import urllib.parse
import uuid
import zlib
from functools import partial

from application.notification import (IObserver, NotificationCenter,
                                      NotificationData)
from application.python import Null
from application.system import unlink
from sipsimple.configuration.settings import SIPSimpleSettings
from sipsimple.core import (SIPURI, FromHeader, Header, Message, Request,
                            Route, RouteHeader, ToHeader)
from sipsimple.lookup import DNSLookup, DNSLookupError
from sipsimple.payloads.imdn import IMDNDocument
from sipsimple.payloads.rcsfthttp import FTHTTPDocument
from sipsimple.streams.msrp.chat import CPIMPayload
from sipsimple.streams.msrp.chat import Message as SIPMessage
from sipsimple.threading import run_in_twisted_thread
from sipsimple.threading.green import run_in_green_thread
from sipsimple.util import ISOTimestamp
from twisted.internet import defer, reactor
from zope.interface import implementer

from sylk.configuration import SIPConfig, ThorNodeConfig
from sylk.web import server

from . import push
from .configuration import GeneralConfig
from .datatypes import FileTransferData
from .file_locations import FileLocations
from .location import LOCATION_CONTENT_TYPE, location_envelope
from .logger import log, file_transfers_log, messaging_log, QUIET_CONTENT_TYPES
from .metadata import metadata_from_cpim_headers
from .models import sylkrtc
from .errors import StorageError
from .storage import MessageStorage, storage_errback


def log_uri(uri):
    """Strip the sip:/sips: scheme from URIs for cleaner log lines"""
    return re.sub(r'sips?:', '', str(uri))


class ParsedSIPMessage(SIPMessage):
    __slots__ = 'message_id', 'disposition', 'destination', 'metadata'

    def __init__(self, content, content_type, sender=None, recipients=None, courtesy_recipients=None, subject=None, timestamp=None, required=None, additional_headers=None, message_id=None, disposition=None, destination=None, metadata=None):
        super(ParsedSIPMessage, self).__init__(content, content_type, sender, recipients, courtesy_recipients, subject, timestamp, required, additional_headers)
        self.message_id = message_id
        self.disposition = disposition
        self.destination = destination
        # Opaque application metadata carried in the CPIM envelope (see
        # .metadata) -- None for messages that arrive without it.
        self.metadata = metadata


# On the text notice of a file transfer for the SIP devices: the WebRTC clients get the transfer itself.
SIP_ONLY_HEADER = 'X-Sylk-Sip-Only'


@implementer(IObserver)
class ReplicatedMessage(Message):
    def __init__(self, from_header, to_header, route_header, content_type, body, credentials=None, extra_headers=None):
        super(ReplicatedMessage, self).__init__(from_header, to_header, route_header, content_type, body, credentials=None, extra_headers=None)
        self._request = Request("MESSAGE", from_header.uri, from_header, to_header, route_header, credentials=credentials, extra_headers=extra_headers, content_type=content_type, body=body if isinstance(body, bytes) else body.encode())


@implementer(IObserver)
class MessageHandler(object):

    def __init__(self):
        self.message_storage = MessageStorage()
        self.resolver = DNSLookup()
        self.from_header = None
        self.to_header = None
        self.content_type = None
        self.from_sip = None
        self.skip_journal = None
        self.body = None
        self.parsed_message = None

    def _thor_lookup_sip_proxy_node(self, uri):
        # Return the IP of the sip_proxy Thor node responsible for uri, or None
        if not ThorNodeConfig.enabled:
            log.warning('[ThorNetwork] outbound_proxy_enabled is set, but the Thor network is not enabled')
            return None
        from sylk.interfaces.sipthor import ConferenceNode
        uri = str(uri)
        sip_uri = SIPURI.parse(uri if uri.startswith(('sip:', 'sips:')) else 'sip:%s' % uri)
        key = '{}@{}'.format(sip_uri.user.decode('utf-8'), sip_uri.host.decode('utf-8'))
        node = ConferenceNode().lookup_sip_proxy(key)
        if node is not None:
            log.debug('SIP Thor lookup for {} yielded {}'.format(key, node))
        return node

    def _lookup_sip_target_route(self, uri, sender=None):
        if ThorNodeConfig.outbound_proxy_enabled:
            # route through the Thor node responsible for the sender
            key = sender or uri
            node = self._thor_lookup_sip_proxy_node(key)
            if node is not None:
                return Route(address=node, port=ThorNodeConfig.outbound_proxy_port, transport=str(ThorNodeConfig.outbound_proxy_transport))
            log.warning('SIP Thor lookup for {} yielded no node, falling back to DNS'.format(key))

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
        messaging_log.debug('DNS lookup for SIP message proxy for {} yielded {}'.format(uri, route))
        return route

    def _parse_message(self):
        cpim_message = None
        if self.content_type == "message/cpim":
            cpim_message = CPIMPayload.decode(self.body)
            body = cpim_message.content if isinstance(cpim_message.content, str) else cpim_message.content.decode()
            content_type = cpim_message.content_type
            disposition = next(([item.strip() for item in header.value.split(',')] for header in cpim_message.additional_headers if header.name == 'Disposition-Notification'), None)
            message_id = next((header.value for header in cpim_message.additional_headers if header.name == 'Message-ID'), str(uuid.uuid4()))
            message_metadata = metadata_from_cpim_headers(cpim_message.additional_headers)
        else:
            try:
                body = self.body.decode('utf-8')
            except UnicodeDecodeError as e:
                if self.content_encoding == 'deflate':
                    try:
                        body = zlib.decompress(self.body)
                    except zlib.error as b:
                        log.error('error decompressing message %s' %b);
                        return None
                    else:
                        body.decode('utf-8')
                else:
                    log.error('error decoding body %s' %e);
                    return None

            disposition = None
            message_id = self._request_message_id()
            content_type = str(self.content_type)
            message_metadata = None

        timestamp = str(cpim_message.timestamp) if cpim_message is not None and cpim_message.timestamp is not None else str(ISOTimestamp.now())
        # the SIP From: the proxy authenticated it, a CPIM From is whatever the sender wrote
        sender = sylkrtc.SIPIdentity(uri=f'{self.from_header.uri.user}@{self.from_header.uri.host}', display_name=self.from_header.display_name)
        destination = sylkrtc.SIPIdentity(uri=str(self.to_header.uri), display_name=self.to_header.display_name)

        if content_type == FTHTTPDocument.content_type:
            document = FTHTTPDocument.parse(body)
            for info in document:
                if info.type == 'file':
                    transfer_data = FileTransferData(info.file_name.value,
                                                     int(info.file_size.value),
                                                     info.content_type.value,
                                                     message_id,
                                                     sender.uri,
                                                     destination.uri,
                                                     url=info.data.url)
                    metadata = sylkrtc.TransferredFile(**transfer_data.__dict__)
                    body = json.dumps(sylkrtc.FileTransferMessage(**metadata.__data__).__data__)
                    content_type = 'application/sylk-file-transfer'

        return ParsedSIPMessage(body, content_type, sender=sender, disposition=disposition, message_id=message_id, timestamp=timestamp, destination=destination,
                                metadata=message_metadata)

    def _request_message_id(self):
        """The id of a message that has none (not CPIM): the same on every node, as all the copies of
        a request the proxy forks have its Call-ID and CSeq."""
        call_id, cseq = self._header_text('Call-ID'), self._header_text('CSeq')
        if call_id is None or cseq is None:
            return str(uuid.uuid4())
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f'{call_id}/{cseq}/{self.from_header.uri.user}@{self.from_header.uri.host}'))

    def _header_text(self, name):
        """The value of a header of the incoming request, as text, or None."""
        headers = getattr(self, 'sip_headers', None) or {}
        header = headers.get(name)
        if isinstance(header, (list, tuple)):
            header = header[0] if header else None
        if header is None or header is Null:
            return None
        value = getattr(header, 'body', header)
        if isinstance(value, bytes):
            value = value.decode(errors='replace')
        value = str(value).strip() if value is not None else ''
        return value or None

    def _device_name_header(self):
        """X-Sylk-Device-Name: percent-encoded UTF-8, as over HTTP."""
        value = self._header_text('X-Sylk-Device-Name')
        return urllib.parse.unquote(value) if value else None

    def _sip_client_ip(self):
        """Where the request came from: the bottom Via (the client's own), its received
        parameter (set by the first proxy) or else its host."""
        headers = getattr(self, 'sip_headers', None) or {}
        vias = headers.get('Via')
        if not vias or vias is Null:
            return None
        if not isinstance(vias, (list, tuple)):
            vias = [vias]
        via = vias[-1]
        parameters = getattr(via, 'parameters', None) or {}
        value = parameters.get('received') or getattr(via, 'host', None)
        if isinstance(value, bytes):
            value = value.decode(errors='replace')
        return str(value) if value else None

    def _send_public_key(self, from_header, to_header, public_key):
        if public_key:
            self.outgoing_message(from_header, public_key, 'text/pgp-public-key', str(to_header))

    def _handle_generate_token(self):
        account = f'{self.from_header.uri.user}@{self.from_header.uri.host}'
        destination = f'{self.to_header.uri.user}@{self.to_header.uri.host}'
        # Loop guard: a token request must originate from a real account, never
        # from the local sylkserver identity. If From == sylkserver, this is a
        # looped-back reply, not a legitimate request — drop it silently.
        if self.from_header.uri.user == 'sylkserver':
            messaging_log.warning(f'ignoring sylk-api-token request from sylkserver identity {account} to {destination} (loop suppression)')
            return
        messaging_log.info(f'Adding {account} for storing messages (token request to {destination})')
        self.message_storage.add_account(account)
        # a SIP-authenticated request: the device that sent it used the account (devices.py)
        from . import devices
        devices.seen(account, self._header_text('X-Sylk-Device-Id'), self._device_name_header(),
                     self._header_text('User-Agent'), self._sip_client_ip(), 'sip')

        def send_token(existing_token=None):
            # Idempotent issuance: if a valid token is already stored, re-send
            # it instead of minting a new one. Generating a fresh token on
            # every request revokes the previously issued one, so concurrent
            # requesters (multiple devices, client retries, duplicated
            # requests) keep invalidating each other's tokens and every 401
            # triggers yet another request — an endless request/401 loop.
            if existing_token:
                messaging_log.info(f'Re-sending existing API token for {account}')
                token = existing_token
            else:
                messaging_log.info(f'Generating new API token for {account}')
                token = secrets.token_urlsafe()
            self.outgoing_message(self.from_header.uri, json.dumps({'token': token, 'url': f'{server.url}/webrtcgateway/messages/history/{account}', 'storage_url': f'{server.url}/webrtcgateway/storage/{account}'}), 'application/sylk-api-token')
            # store in both cases to refresh the token expiry/TTL
            self.message_storage.add_account_token(account=account, token=token)

        existing_token = self.message_storage.get_account_token(account)
        if isinstance(existing_token, defer.Deferred):
            existing_token.addCallback(send_token)
            existing_token.addErrback(storage_errback(messaging_log, f'API token request of {account} not answered'))
        else:
            send_token(existing_token)

    def _handle_lookup_pgp_key(self):
        account = f'{self.to_header.uri.user}@{self.to_header.uri.host}'
        public_key = self.message_storage.get_public_key(account)
        messaging_log.info(f'Public key lookup for {account}')
        if isinstance(public_key, defer.Deferred):
            public_key.addCallback(lambda result: self._send_public_key(self.from_header.uri, self.to_header.uri, result))
            public_key.addErrback(lambda failure: messaging_log.warning(f'Public key lookup for {account} failed: {failure.getErrorMessage()}'))
        else:
            self._send_public_key(self.from_header.uri, self.to_header.uri, public_key)

    def _handle_conversation_read(self):
        from_account = f'{self.from_header.uri.user}@{self.from_header.uri.host}'
        notification_center = NotificationCenter()

        try:
            contact = json.loads(self.parsed_message.content)['contact']
        except Exception as e:
            messaging_log.warning(f"Can't process conversation read, parsing error {e}")
            return

        def mark_conversations_read(account):
            if account is None:
                return

            content = sylkrtc.AccountMarkConversationReadEventData(contact=contact)

            self.message_storage.mark_conversation_read(account.account, contact)
            self.message_storage.add(account=account.account,
                                     contact=contact,
                                     direction='',
                                     content=contact,
                                     content_type='application/sylk-conversation-read',
                                     timestamp=str(ISOTimestamp.now()),
                                     disposition_notification='',
                                     message_id=str(uuid.uuid4()))

            event = sylkrtc.AccountSyncEvent(account=account.account, type='conversation', action='read', content=content)
            self.outgoing_message(self.from_header.uri, json.dumps(content.__data__), 'application/sylk-conversation-read', str(self.from_header.uri))
            notification_center.post_notification(name='SIPApplicationGotConversationReadMessage', sender=account.account, data=event)

        account = defer.maybeDeferred(self.message_storage.get_account, from_account)
        account.addCallback(lambda result: mark_conversations_read(result))
        account.addErrback(storage_errback(messaging_log, f'Conversation read of {from_account} not processed'))

    def _handle_conversation_remove(self):
        from_account = f'{self.from_header.uri.user}@{self.from_header.uri.host}'

        try:
            json_data = json.loads(self.parsed_message.content)
        except Exception as e:
            messaging_log.warning(f"Can't remove conversation, parsing error {e}")
            return

        try:
            timestamp = json_data['timestamp']
        except KeyError:
            timestamp = str(ISOTimestamp.now())

        try:
            contact = json_data['contact']
        except KeyError:
            messaging_log.warning("Can't remove conversation, missing contact")
            return

        notification_center = NotificationCenter()

        def remove_conversation(account):
            if account is None:
                return

            content = sylkrtc.AccountConversationRemoveEventData(contact=contact, timestamp=timestamp)

            # Same as the websocket request (_RH_account_remove_conversation):
            # the stored conversation goes, and only the remove marker below
            # is kept for the journal. Without this a SIP client's removal was
            # relayed but the messages stayed on the server, and a device
            # syncing its history from scratch got them back.
            self.message_storage.removeChat(account=account.account, contact=contact)

            self.message_storage.add(account=account.account,
                                     contact=contact,
                                     direction='',
                                     content=contact,
                                     content_type='application/sylk-conversation-remove',
                                     timestamp=timestamp,
                                     disposition_notification='',
                                     message_id=str(uuid.uuid4()))

            event = sylkrtc.AccountSyncEvent(account=account.account, type='conversation', action='remove', content=content)
            self.outgoing_message(self.from_header.uri, json.dumps(content.__data__), 'application/sylk-conversation-remove', str(self.from_header.uri))
            notification_center.post_notification(name='SIPApplicationGotConversationRemoveMessage', sender=account.account, data=event)

        account = defer.maybeDeferred(self.message_storage.get_account, from_account)
        account.addCallback(lambda result: remove_conversation(result))
        account.addErrback(storage_errback(messaging_log, f'Conversation remove of {from_account} not processed'))

    # Requests a device sends to its own account, relayed to all its devices: the server journals the
    # payload under its own id, so offline devices get it at their next sync, and sends it live to every
    # device, the sender's included (which skips it by device_id). The payload is never interpreted here.
    # api content type: (what it is, for the log; content type relayed; the payload field with its id)
    OWN_DEVICE_REQUESTS = {
        'application/sylk-api-messages-bulk-delete': ('Bulk delete', 'application/sylk-messages-bulk-delete', 'bulk_delete_id'),
        # files removed from a device to free disk space, the messages kept (Blink docs/messaging/files-purge.md)
        'application/sylk-api-files-purge': ('Files purge', 'application/sylk-files-purge', 'files_purge_id'),
    }

    def _handle_own_device_request(self):
        """Store the criteria of a request to the account's own devices in the journal and relay them."""
        label = self.OWN_DEVICE_REQUESTS[self.parsed_message.content_type][0]
        account = f'{self.from_header.uri.user}@{self.from_header.uri.host}'
        target = f'{self.to_header.uri.user}@{self.to_header.uri.host}'
        if account != target:
            messaging_log.warning(f'{label} from {account} to {target} refused')
            return
        try:
            payload = json.loads(self.parsed_message.content)
        except (TypeError, ValueError) as e:
            messaging_log.warning(f'{label} from {account} refused, parsing error {e}')
            return
        self.relay_own_device_request(account, self.parsed_message.content_type, payload)

    def relay_bulk_delete(self, account, payload):
        self.relay_own_device_request(account, 'application/sylk-api-messages-bulk-delete', payload)

    def relay_files_purge(self, account, payload):
        self.relay_own_device_request(account, 'application/sylk-api-files-purge', payload)

    def relay_own_device_request(self, account, api_content_type, payload):
        label, content_type, id_field = self.OWN_DEVICE_REQUESTS[api_content_type]
        if isinstance(payload, dict):
            messaging_log.info(f'{label} request {payload.get(id_field)} received from {account} device {payload.get("device_id")}')
        if not isinstance(payload, dict) or not isinstance(payload.get('criteria'), dict):
            messaging_log.warning(f'{label} from {account} refused, it has no criteria')
            return
        content = json.dumps(payload)
        timestamp = payload.get('timestamp') or str(ISOTimestamp.now())
        message_id = str(payload.get(id_field) or uuid.uuid4())

        def relay(result):
            if result is None:
                return
            self.message_storage.add(account=account,
                                     contact=account,
                                     direction='',
                                     content=content,
                                     content_type=content_type,
                                     timestamp=timestamp,
                                     disposition_notification='',
                                     message_id=message_id)
            uri = f'sip:{account}'
            self.outgoing_message(uri, content, content_type, uri)
            event = sylkrtc.AccountMessageEvent(account=account,
                                                sender=sylkrtc.SIPIdentity(uri=account, display_name=''),
                                                content=content,
                                                content_type=content_type,
                                                timestamp=timestamp,
                                                disposition_notification=[],
                                                message_id=message_id)
            NotificationCenter().post_notification(name='SIPApplicationGotAccountMessage', sender=account, data=event)
            criteria = dict(payload['criteria'])
            if isinstance(criteria.get('ids'), list):
                criteria['ids'] = len(criteria['ids'])
            messaging_log.info(f'{label} {message_id} for {account}: {json.dumps(criteria)}')

        stored = defer.maybeDeferred(self.message_storage.get_account, account)
        stored.addCallback(relay)
        stored.addErrback(storage_errback(messaging_log, f'{label} of {account} not processed'))

    def _handle_message_remove(self):
        account = f'{self.from_header.uri.user}@{self.from_header.uri.host}'
        contact = f'{self.to_header.uri.user}@{self.to_header.uri.host}'
        message_id = self.parsed_message.content
        notification_center = NotificationCenter()

        def own_copy_removed(result):
            if not result:
                messaging_log.info(f'Message {message_id} deleted by {account} is not in its journal')

        def remove(chat_account):
            # an outside sender is not authenticated by the proxy, its From may be anyone's
            if chat_account is None:
                messaging_log.info(f'Message {message_id} not deleted: {account} has no account')
                return

            # the copy of the sender may not be stored yet: the others are removed all the same
            removed = defer.maybeDeferred(self.message_storage.removeMessage, account, message_id)
            removed.addCallback(own_copy_removed)
            removed.addErrback(storage_errback(messaging_log, f'Message {message_id} of {account} not removed'))

            content = sylkrtc.AccountMessageRemoveEventData(contact=contact, message_id=message_id)
            self.message_storage.add(account=account,
                                     contact=contact,
                                     direction='outgoing',
                                     content=json.dumps(content.__data__),
                                     content_type='application/sylk-message-remove',
                                     timestamp=str(ISOTimestamp.now()),
                                     disposition_notification='',
                                     message_id=str(uuid.uuid4()))

            event = sylkrtc.AccountSyncEvent(account=account, type='message', action='remove', content=content)
            self.outgoing_message(self.from_header.uri, json.dumps(content.__data__), 'application/sylk-message-remove', str(self.to_header.uri))
            notification_center.post_notification(name='SIPApplicationGotAccountRemoveMessage', sender=account, data=event)

            self.remove_from_recipient(account, contact, message_id)

        chat_account = defer.maybeDeferred(self.message_storage.wait_for_account, account, what=f'Delete of message {message_id} by {account}')
        chat_account.addCallback(remove)
        chat_account.addErrback(storage_errback(messaging_log, f'Message {message_id} of {account} not removed'))

    def remove_from_recipient(self, sender, recipient, message_id):
        """The sender deleted a message: delete it from the journal and the devices of its recipient.

        Only one the recipient got from this sender. The devices are told as when one of them deletes
        it: those connected here directly, the others and SIP through the proxy."""
        def remove(found):
            if not found:
                return
            removed = defer.maybeDeferred(self.message_storage.removeMessage, account=recipient, message_id=message_id)
            removed.addErrback(storage_errback(messaging_log, f'Message {message_id} not removed from the journal of {recipient}'))

            content = sylkrtc.AccountMessageRemoveEventData(contact=sender, message_id=message_id, direction="incoming")
            self.message_storage.add(account=recipient,
                                     contact=sender,
                                     direction='incoming',
                                     content=json.dumps(content.__data__),
                                     content_type='application/sylk-message-remove',
                                     timestamp=str(ISOTimestamp.now()),
                                     disposition_notification='',
                                     message_id=str(uuid.uuid4()))

            event = sylkrtc.AccountSyncEvent(account=recipient, type='message', action='remove', content=content)
            NotificationCenter().post_notification(name='SIPApplicationGotAccountRemoveMessage', sender=recipient, data=event)
            self.outgoing_message(f'sip:{recipient}', json.dumps(content.__data__), 'application/sylk-message-remove', f'sip:{sender}')
            messaging_log.info(f'Message {message_id} deleted by {sender} is removed from its recipient {recipient}')

        found = self.message_storage.find_message(recipient, message_id, contact=sender, direction='incoming')
        found.addCallback(remove)
        found.addErrback(storage_errback(messaging_log, f'Message {message_id} not removed from the journal of {recipient}'))

    # What a device of an account sends to the account itself about what it did. The other
    # devices get it as one of the messages the account sent, not as one it received.
    OWN_RECORD_CONTENT_TYPES = ('application/blink-call-detail-record',)

    @classmethod
    def is_own_record(cls, content_type, sender, recipient):
        return content_type in cls.OWN_RECORD_CONTENT_TYPES and sender == recipient

    def _outgoing_event(self, account):
        """What tells the clients of the account about a message it sent itself."""
        return sylkrtc.AccountSyncEvent(account=account.account,
                                        type='message',
                                        action='add',
                                        content=sylkrtc.AccountMessageRequest(
                                            transaction='1',
                                            account=account.account,
                                            uri=f'{self.to_header.uri.user}@{self.to_header.uri.host}',
                                            message_id=self.parsed_message.message_id,
                                            content=self.parsed_message.content,
                                            content_type=self.parsed_message.content_type,
                                            timestamp=str(self.parsed_message.timestamp),
                                            server_generated=True,
                                            metadata=self.parsed_message.metadata
                                        ))

    def _store_message_for_sender(self, account):
        ignored_content_types = ("application/im-iscomposing+xml", 'text/pgp-public-key', IMDNDocument.content_type, 'application/sylk-storage-changed')
        if self.parsed_message.content_type in ignored_content_types:
            return

        if account is None:
            messaging_log.info('not storing %s message from non-existent account %s to %s' % (self.parsed_message.content_type, self.from_header.uri, '%s@%s' % (self.to_header.uri.user, self.to_header.uri.host)))
            return

        messaging_log.debug(f"storage is enabled for originator {account.account}")

        message = None

        if self.skip_journal is not Null:
            messaging_log.debug('not storing {content_type} message {message_id} for account {originator} to {destination.uri} (skip journal set)'.format(content_type=self.parsed_message.content_type, message_id=self.parsed_message.message_id, originator=account.account, destination=self.parsed_message.destination))
        else:
            messaging_log.debug('storing {content_type} message {message_id} for account {originator} to {destination.uri}'.format(content_type=self.parsed_message.content_type, message_id=self.parsed_message.message_id, originator=account.account, destination=self.parsed_message.destination))
            self.message_storage.add(account=account.account,
                                     contact=f'{self.to_header.uri.user}@{self.to_header.uri.host}',
                                     direction="outgoing",
                                     content=self.parsed_message.content,
                                     content_type=self.parsed_message.content_type,
                                     timestamp=str(self.parsed_message.timestamp),
                                     disposition_notification=self.parsed_message.disposition,
                                     message_id=self.parsed_message.message_id,
                                     state='accepted',
                                     metadata=self.parsed_message.metadata)

        message = self._outgoing_event(account)

        notification_center = NotificationCenter()
        notification_center.post_notification(name='SIPApplicationGotOutgoingAccountMessage', sender=account.account, data=message)

    def _store_message_for_receiver(self, account):
        ignored_content_types = ("application/im-iscomposing+xml",)
        if self.parsed_message.content_type in ignored_content_types:
            return

        # Delivered live to the account's WebSocket clients (Sylk mobile,
        # sylk-desktop), never journalled: an offline device re-lists the
        # storage instead (docs/CONTACT-AVATARS.md in Blink). Returning early
        # here, as for is-composing, kept it from the WebSocket clients too.
        unjournaled_content_types = ('application/sylk-storage-changed',)

        if account is None:
            messaging_log.debug('not storing %s message from %s to non-existent account %s' % (self.parsed_message.content_type, self.from_header.uri, '%s@%s' % (self.to_header.uri.user, self.to_header.uri.host)))
            return

        messaging_log.debug(f'processing message for account {account.account} from {self.from_header.uri}')

        message = None
        notification_center = NotificationCenter()

        if self.parsed_message.content_type == IMDNDocument.content_type:
            document = IMDNDocument.parse(self.parsed_message.content)
            imdn_message_id = document.message_id.value
            imdn_status = document.notification.status.__str__()
            imdn_datetime = document.datetime.__str__()
            messaging_log.debug('storing IMDN {status} for message {message_id} from {originator.uri}'.format(status=imdn_status, message_id=imdn_message_id, originator=self.parsed_message.sender))
            self.message_storage.update(account=account.account,
                                        state=imdn_status,
                                        message_id=imdn_message_id)

            self.message_storage.update(account=str(self.parsed_message.sender.uri),
                                        state=imdn_status,
                                        message_id=imdn_message_id)

            message = sylkrtc.AccountDispositionNotificationEvent(account=account.account,
                                                                  state=imdn_status,
                                                                  message_id=imdn_message_id,
                                                                  message_timestamp=imdn_datetime,
                                                                  timestamp=str(self.parsed_message.timestamp),
                                                                  code=200,
                                                                  reason='')
            imdn_message_event = message.__data__
            # del imdn_message_event['account']
            ## Maybe prevent multiple imdn rows?
            self.message_storage.add(account=account.account,
                                     contact=self.parsed_message.sender.uri,
                                     direction="incoming",
                                     content=json.dumps(imdn_message_event),
                                     content_type='message/imdn',
                                     timestamp=str(self.parsed_message.timestamp),
                                     disposition_notification='',
                                     message_id=self.parsed_message.message_id,
                                     state='received')

            notification_center.post_notification(name='SIPApplicationGotAccountDispositionNotification',
                                                  sender=account.account,
                                                  data=NotificationData(message=message, sender=self.parsed_message.sender))
        else:
            own = self.is_own_record(self.parsed_message.content_type, str(self.parsed_message.sender.uri), account.account)
            if self.parsed_message.content_type in unjournaled_content_types:
                messaging_log.debug('not storing {content_type} message for account {account}'.format(content_type=self.parsed_message.content_type, account=account.account))
            elif self.skip_journal is not Null:
                messaging_log.debug('not storing {content_type} message {message_id} for account {account} from {originator.uri} (skip journal set)'.format(content_type=self.parsed_message.content_type, message_id=self.parsed_message.message_id, originator=self.parsed_message.sender, account=account.account))
            else:
                messaging_log.debug('storing {content_type} message {message_id} for account {account} from {originator.uri}'.format(content_type=self.parsed_message.content_type, message_id=self.parsed_message.message_id, originator=self.parsed_message.sender, account=account.account))
                self.message_storage.add(account=account.account,
                                         contact=str(self.parsed_message.sender.uri),
                                         direction='outgoing' if own else 'incoming',
                                         content=self.parsed_message.content,
                                         content_type=self.parsed_message.content_type,
                                         timestamp=str(self.parsed_message.timestamp),
                                         disposition_notification=self.parsed_message.disposition,
                                         message_id=self.parsed_message.message_id,
                                         state='accepted' if own else 'received',
                                         metadata=self.parsed_message.metadata)

            message = sylkrtc.AccountMessageEvent(account=account.account,
                                                  sender=self.parsed_message.sender,
                                                  content=self.parsed_message.content,
                                                  content_type=self.parsed_message.content_type,
                                                  timestamp=str(self.parsed_message.timestamp),
                                                  disposition_notification=self.parsed_message.disposition,
                                                  message_id=self.parsed_message.message_id,
                                                  metadata=self.parsed_message.metadata)

            if own:
                notification_center.post_notification(name='SIPApplicationGotOutgoingAccountMessage', sender=account.account, data=self._outgoing_event(account))
            else:
                notification_center.post_notification(name='SIPApplicationGotAccountMessage', sender=account.account, data=message)

            if self.parsed_message.content_type == 'application/sylk-request':
                push.message(originator=self.parsed_message.sender, destination=account.account, badge=1, call_id=self.parsed_message.message_id, message=self.parsed_message)
                return

            if self.parsed_message.content_type == LOCATION_CONTENT_TYPE:
                # Which ticks warrant a push is decided from the cleartext
                # lifecycle envelope. Where that envelope lives depends on the
                # payload version -- the message body up to version 1, the
                # metadata column from version 2 on -- so read it through
                # location_envelope, which handles both (see .location).
                _loc = location_envelope(self.parsed_message.content_type,
                                         self.parsed_message.content,
                                         self.parsed_message.metadata)
                if _loc:
                    _action = _loc.get('action')
                    _reason = _loc.get('reason')
                    _start = ('location_once', 'location_start')
                    _handshake = ('meeting_request', 'meeting_accept', 'location_request')
                    _stop = ('location_stop', 'meeting_end')
                    _suppress = (_action in _stop and _reason == 'expired')
                    if (_action in _start or _action in _handshake or _action in _stop) and not _suppress:
                        push.message(originator=self.parsed_message.sender, destination=account.account, badge=1, call_id=self.parsed_message.message_id, message=self.parsed_message)
                else:
                    # No readable envelope on either side: a version 2 tick
                    # whose metadata went missing, or a body we cannot parse.
                    # It cannot be classified, so it gets no push -- worth a
                    # line while clients are rolling over to version 2.
                    messaging_log.warning('no readable location envelope on message {message_id} for account {account} from {originator.uri} — no push sent'.format(message_id=self.parsed_message.message_id, account=account.account, originator=self.parsed_message.sender))
                return

            if self.parsed_message.content_type in ('text/plain', 'text/html', 'application/sylk-file-transfer'):
                def get_unread_messages(messages, originator):
                    unread = 1
                    for message in messages:
                        try:
                            if (message.content_type in ('text/plain', 'text/html', 'application/sylk-file-transfer')
                                    and message.direction == 'incoming' and message.contact != account.account
                                    and message.disposition and 'display' in message.disposition):
                                unread += 1
                        except AttributeError:
                            if (message['content_type'] in ('text/plain', 'text/html', 'application/sylk-file-transfer')
                                    and message['direction'] == 'incoming' and message['contact'] != account.account
                                    and message.get('disposition') and 'display' in message['disposition']):
                                unread += 1

                            # log.info(f'{message.disposition} {message.contact} {message.state}')
                    # log.info(f'there are {unread} messages')
                    push.message(originator=originator, destination=account.account,
                                 call_id=self.parsed_message.message_id,
                                 badge=unread, message=self.parsed_message)

                messages = self.message_storage[[account.account, '']]
                if isinstance(messages, defer.Deferred):
                    messages.addCallback(lambda result: get_unread_messages(messages=result, originator=message.sender))
                    def push_without_count(failure):
                        failure.trap(StorageError)
                        messaging_log.warning(f'Unread count of {account.account} unknown (message storage unavailable), push sent with badge 1')
                        get_unread_messages(messages=[], originator=message.sender)
                    messages.addErrback(push_without_count)
                else:
                    get_unread_messages(messages=messages, originator=message.sender)

    def incoming_message(self, data, content_type=None, answer=None):
        """answer(code, reason), when given, is told whether the message is kept for its recipient."""
        self.sip_headers = data.headers
        self.content_type = content_type if content_type is not None else data.headers.get('Content-Type', Null).content_type
        self.from_header = data.headers.get('From', Null)
        self.to_header = data.headers.get('To', Null)
        self.body = data.body
        self.from_sip = data.headers.get('X-Sylk-From-Sip', Null)
        self.skip_journal = data.headers.get('X-Sylk-Skip-Journal', Null)
        self.content_encoding = data.headers.get('Content-Encoding', Null).body;

        self.parsed_message = self._parse_message()
        if not self.parsed_message:
            return

        if self.parsed_message.content_type == 'application/sylk-api-token':
            self._handle_generate_token()
            return

        if self.parsed_message.content_type == 'application/sylk-api-pgp-key-lookup':
            self._handle_lookup_pgp_key()
            return

        if self.parsed_message.content_type == 'application/sylk-api-message-remove':
            self._handle_message_remove()
            return

        if self.parsed_message.content_type == 'application/sylk-api-conversation-read':
            self._handle_conversation_read()
            return

        if self.parsed_message.content_type == 'application/sylk-api-conversation-remove':
            self._handle_conversation_remove()
            return

        if self.parsed_message.content_type in self.OWN_DEVICE_REQUESTS:
            self._handle_own_device_request()
            return

        if self.parsed_message.content_type in ('application/im-iscomposing+xml', 'application/sylk-storage-changed'):
            find_account = self.message_storage.get_account  # of no use later
        else:
            find_account = partial(self.message_storage.wait_for_account, what=f'Message {self.parsed_message.message_id} from {self.from_header.uri} to {self.to_header.uri}')

        if self.from_sip is not Null:
            messaging_log.debug("message is originating from SIP endpoint")
            sender_account = find_account(f'{self.from_header.uri.user}@{self.from_header.uri.host}')
            if isinstance(sender_account, defer.Deferred):
                sender_account.addCallback(lambda result: self._store_message_for_sender(result))
                sender_account.addErrback(storage_errback(messaging_log, f'Message {self.parsed_message.message_id} not stored for the sender'))
            else:
                self._store_message_for_sender(sender_account)

        def receiver_found(account):
            if answer is not None:
                if account is None:
                    # not a user of ours, or one that never used Sylk. Only a device can have it:
                    # when one does, the proxy relays its 200 and not this
                    messaging_log.info(f'Message {self.parsed_message.message_id} from {self.from_header.uri} to {self.to_header.uri} refused with 480: not stored, the recipient has no account')
                    answer(480, 'Recipient has no message storage')
                else:
                    answer(200)
            self._store_message_for_receiver(account)

        account = find_account(f'{self.to_header.uri.user}@{self.to_header.uri.host}')
        if isinstance(account, defer.Deferred):
            def receiver_unknown(failure):
                failure.trap(StorageError)
                if answer is not None:
                    answer(500, 'Message storage unavailable')
                return failure
            account.addErrback(receiver_unknown)
            account.addCallback(receiver_found)
            account.addErrback(storage_errback(messaging_log, f'Message {self.parsed_message.message_id} not stored for the receiver'))
        else:
            receiver_found(account)

    @run_in_green_thread
    def _outgoing_message(self, to_uri, from_uri, content, content_type='text/plain', headers=[], route=None, message_type=Message, subscribe=True):
        if not route:
            return

        from_uri = SIPURI.parse('%s' % from_uri)
        to_uri = SIPURI.parse('%s' % to_uri)
        content = content if isinstance(content, bytes) else content.encode()

        message_request = message_type(FromHeader(from_uri),
                                       ToHeader(to_uri),
                                       RouteHeader(route.uri),
                                       content_type,
                                       content,
                                       extra_headers=headers)

        if subscribe:
            notification_center = NotificationCenter()
            notification_center.add_observer(self, sender=message_request)

        message_request.send()

    @run_in_green_thread
    def outgoing_message(self, uri, content, content_type='text/plain', identity=None, extra_headers=[]):
        route = self._lookup_sip_target_route(uri, sender=identity)
        if route:
            if identity is None:
                identity = f'sip:sylkserver@{SIPConfig.local_ip}'

            # Loop guard: refuse to send a message where From == To and the
            # sender is the local sylkserver identity — these are the messages
            # that come straight back to us and re-trigger the same handler.
            if str(identity) == str(uri) and 'sylkserver@' in str(identity):
                messaging_log.warning("refusing to send self-addressed %s message from '%s' to '%s' (loop suppression)" % (content_type, log_uri(identity), log_uri(uri)))
                return

            log_message = messaging_log.debug if content_type in QUIET_CONTENT_TYPES else messaging_log.info
            log_message("sending %s message from %s to %s via %s" % (content_type, log_uri(identity), log_uri(uri), log_uri(route)))
            headers = [Header('X-Sylk-To-Sip', 'yes')] + extra_headers
            self._outgoing_message(uri, identity, content, content_type, headers=headers, route=route)

    @run_in_green_thread
    def outgoing_message_to_self(self, uri, content, content_type='text/plain', identity=None, extra_headers=[]):
        route = Route(address=SIPConfig.local_ip, port=SIPConfig.local_tcp_port, transport='tcp')
        if route:
            if identity is None:
                identity = f'sip:sylkserver@{SIPConfig.local_ip}'

            messaging_log.debug("sending %s message from '%s' to '%s' to self %s" % (content_type, log_uri(identity), log_uri(uri), log_uri(route)))
            headers = [Header('X-Sylk-From-Sip', 'yes'), Header('X-Sylk-App', 'webrtcgateway')] + extra_headers
            self._outgoing_message(uri, identity, content, content_type, headers=headers, route=route, subscribe=False)

    @run_in_green_thread
    def outgoing_replicated_message(self, uri, content, content_type='text/plain', identity=None, extra_headers=[]):
        route = self._lookup_sip_target_route(identity)
        if route:
            if identity is None:
                identity = f'sip:sylkserver@{SIPConfig.local_ip}'

            messaging_log.info("sending replicated %s message from %s to %s via %s" % (content_type, log_uri(identity), log_uri(uri), log_uri(route)))
            headers = [Header('X-Sylk-To-Sip', 'yes'), Header('X-Replicated-Message', 'yes')] + extra_headers
            self._outgoing_message(uri, identity, content, content_type, headers=headers, route=route, message_type=ReplicatedMessage)

    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_SIPMessageDidSucceed(self, notification):
        notification_center = NotificationCenter()
        notification_center.remove_observer(self, sender=notification.sender)
        #log.info('outgoing message was accepted')

    def _NH_SIPMessageDidFail(self, notification):
        notification_center = NotificationCenter()
        notification_center.remove_observer(self, sender=notification.sender)
        data = notification.data
        reason = data.reason.decode() if isinstance(data.reason, bytes) else data.reason
        messaging_log.warning('could not deliver outgoing message %d %s' % (data.code, reason))


@implementer(IObserver)
class FileTransferHandler(object):
    def __init__(self):
        self.session = None
        self.stream = None
        self.handler = None
        self.direction = None

    def init_incoming(self, stream):
        self.direction = 'incoming'
        self.stream = stream
        self.session = stream.session
        self.handler = stream.handler
        notification_center = NotificationCenter()
        notification_center.add_observer(self, sender=self.stream)
        notification_center.add_observer(self, sender=self.handler)

    @run_in_green_thread
    def init_outgoing(self, destination, file):
        self.direction = 'outgoing'

    def _terminate(self, failure_reason=None):
        notification_center = NotificationCenter()
        notification_center.remove_observer(self, sender=self.stream)
        notification_center.remove_observer(self, sender=self.handler)

        if failure_reason is None:
            if self.direction == 'incoming' and self.stream.direction == 'recvonly':
                if not hasattr(self.session, 'transfer_data'):
                    return

                transfer_data = self.session.transfer_data
                metadata = sylkrtc.TransferredFile(**transfer_data.__dict__, hash=self.stream.file_selector.hash)
                meta_filepath = os.path.join(transfer_data.path, f'meta-{metadata.filename}')

                try:
                    with open(meta_filepath, 'w+') as output_file:
                        output_file.write(json.dumps(metadata.__data__))
                except (OSError, IOError):
                    unlink(meta_filepath)
                    file_transfers_log.warning('Could not save metadata %s' % meta_filepath)

                file_transfers_log.info('File transfer finished, saved to %s' % transfer_data.full_path)
                FileLocations().stored(metadata)

                message_handler = MessageHandler()
                cpim_payload = transfer_data.cpim_message_payload(metadata)
                message_handler.outgoing_message_to_self(f'sip:{metadata.receiver.uri}', cpim_payload, content_type='message/cpim', identity=f'sip:{metadata.sender.uri}')

                xml_payload = transfer_data.cpim_rcsfthttp_message_payload(metadata)
                message_handler.outgoing_message(f'sip:{metadata.receiver.uri}', xml_payload, content_type='message/cpim', identity=f'sip:{metadata.sender.uri}')
                message_handler.outgoing_replicated_message(f'sip:{metadata.receiver.uri}', xml_payload, content_type='message/cpim', identity=f'sip:{metadata.sender.uri}')

                if not metadata.filename.endswith('.asc'):
                    payload = transfer_data.message_payload
                    message_handler.outgoing_replicated_message(f'sip:{metadata.receiver.uri}', payload, identity=f'sip:{metadata.sender.uri}', extra_headers=[Header(SIP_ONLY_HEADER, 'yes')])
                    message_handler.outgoing_message(f'sip:{metadata.receiver.uri}', payload, identity=f'sip:{metadata.sender.uri}', extra_headers=[Header(SIP_ONLY_HEADER, 'yes')])
        else:
            pass

        self.session = None
        self.stream = None
        self.handler = None

    @run_in_twisted_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    def _NH_MediaStreamDidNotInitialize(self, notification):
        self._terminate(failure_reason=notification.data.reason)

    def _NH_FileTransferHandlerDidEnd(self, notification):
        if self.direction == 'incoming':
            if self.stream.direction == 'sendonly':
                reactor.callLater(3, self.session.end)
            else:
                reactor.callLater(1, self.session.end)
        else:
            self.session.end()
        self._terminate(failure_reason=notification.data.reason)
