
from cassandra.cqlengine import columns
from cassandra.cqlengine.models import Model


class PushTokens(Model):
    __table_name__   = 'push_tokens'
    username         = columns.Text(partition_key=True)
    domain           = columns.Text(partition_key=True)
    device_id        = columns.Text(primary_key=True)
    app_id           = columns.Text(primary_key=True)
    background_token = columns.Text(required=False)
    device_token     = columns.Text()
    platform         = columns.Text()
    silent           = columns.Text()
    user_agent       = columns.Text(required=False)


class ChatMessage(Model):
    __table_name__  = 'chat_messages_by_timestamp'
    __options__     = {'default_time_to_live': '31536000',
                       'gc_grace_seconds': '345600'}
    account         = columns.Text(partition_key=True)
    contact         = columns.Text()
    created_at      = columns.DateTime(primary_key=True)
    direction       = columns.Text()
    message_id      = columns.Text(primary_key=True)
    content         = columns.Text()
    content_type    = columns.Text()
    disposition     = columns.List(value_type=columns.Text, required=False)
    state           = columns.Text()
    msg_timestamp   = columns.DateTime()
    metadata        = columns.Text()


class ChatMessageIdMapping(Model):
    __table_name__  = 'chat_message_created_at_by_id'
    __options__     = {'default_time_to_live': '31536000',
                       'gc_grace_seconds': '345600'}
    message_id      = columns.Text(partition_key=True)
    created_at      = columns.DateTime()


class PublicKey(Model):
    __table_name__   = 'public_key_by_account'
    public_key       = columns.Text()
    account          = columns.Text(partition_key=True)
    created_at       = columns.DateTime()


class ChatAccount(Model):
    __table_name__   = 'chat_accounts'
    account          = columns.Text(partition_key=True)
    api_token        = columns.Text()
    last_login       = columns.DateTime()


class MetricsDaily(Model):
    __table_name__   = 'metrics_daily'
    metric           = columns.Text(partition_key=True)
    day              = columns.Text(primary_key=True)
    value            = columns.Counter()


class MetricsDailySeen(Model):
    __table_name__   = 'metrics_daily_seen'
    __options__      = {'default_time_to_live': 7776000}
    metric           = columns.Text(partition_key=True)
    day              = columns.Text(partition_key=True)
    item             = columns.Text(primary_key=True)


class AccountObject(Model):
    __table_name__   = 'account_storage'
    account          = columns.Text(partition_key=True)
    namespace        = columns.Text(primary_key=True)
    object_id        = columns.Text(primary_key=True)
    etag             = columns.Text()
    size             = columns.Integer()
    content_type     = columns.Text()
    modified         = columns.BigInt()
    device_id        = columns.Text(required=False)    # X-Sylk-Device-Id of the uploader
    device_name      = columns.Text(required=False)    # X-Sylk-Device-Name of the uploader, for humans
    data             = columns.Blob()


class CallLink(Model):
    __table_name__   = 'call_links_by_account'
    account          = columns.Text(partition_key=True)
    link_id          = columns.Text(primary_key=True)
    token            = columns.Text()
    name             = columns.Text()
    created          = columns.BigInt()
    expires          = columns.BigInt()
    device_id        = columns.Text(required=False)
    device_name      = columns.Text(required=False)
    calls            = columns.Integer(required=False)
    last_call        = columns.BigInt(required=False)


class CallLinkToken(Model):
    __table_name__   = 'call_links_by_token'
    token            = columns.Text(partition_key=True)
    account          = columns.Text()
    link_id          = columns.Text()
    expires          = columns.BigInt()


class CallPolicy(Model):
    __table_name__      = 'call_policies'
    account             = columns.Text(partition_key=True)
    reject_anonymous    = columns.Boolean(required=False)
    updated             = columns.BigInt()


class FileTransferLocation(Model):
    # Which webrtcgateway nodes of a SIP Thor network hold the files of a
    # transfer, see docs/MULTI-NODE-FILE-TRANSFERS.md. Every write sets a TTL
    # matching the life of the file on disk (see file_locations.py).
    __table_name__   = 'file_transfer_locations'
    transfer_id      = columns.Text(partition_key=True)
    folder           = columns.Text(primary_key=True)     # <H[0]>/<top>/<sub>/<transfer_id>, relative to file_transfer_dir
    nodes            = columns.Set(columns.Text)          # IPs of the nodes holding a copy
    filename         = columns.Text()
    sender           = columns.Text(required=False)
    receiver         = columns.Text(required=False)
    size             = columns.BigInt(required=False)
    content_type     = columns.Text(required=False)
    hash             = columns.Text(required=False)
    created_at       = columns.DateTime(required=False)
