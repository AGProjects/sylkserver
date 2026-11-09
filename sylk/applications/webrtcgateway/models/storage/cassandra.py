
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


class _CallRecordColumns(Model):
    # The columns every call record table has besides its keys: one row per
    # leg of a call (per node, per device that took part), see cdr.py.
    __abstract__     = True
    __options__      = {'default_time_to_live': '31536000',
                        'gc_grace_seconds': '345600'}
    node             = columns.Text()                          # SIP Thor IP of the node that handled the leg
    kind             = columns.Text()                          # call / videoroom / conference / chat / bridge
    app              = columns.Text(required=False)            # the SylkServer application: webrtc / echo / playback / conference
    direction        = columns.Text(required=False)            # incoming / outgoing
    remote           = columns.Text(required=False)            # the other party (AoR)
    remote_display   = columns.Text(required=False)
    room             = columns.Text(required=False)            # conference / video room URI
    answered_at      = columns.DateTime(required=False)
    ended_at         = columns.DateTime(required=False)
    duration         = columns.Integer(required=False)         # seconds from answer to end
    status           = columns.Integer(required=False)         # SIP status code it ended with, when it came from SIP
    reason           = columns.Text(required=False)
    media            = columns.Set(columns.Text, required=False)
    remote_rtp       = columns.Map(columns.Text, columns.Text, required=False)  # media -> RTP ip:port: Janus's for a webrtc leg, the caller's for a SIP session leg
    local_rtp        = columns.Map(columns.Text, columns.Text, required=False)  # media -> this server's RTP ip:port, for a SIP session leg
    encryption       = columns.Map(columns.Text, columns.Text, required=False)  # media -> DTLS / SDES / ZRTP; absent: not encrypted
    loss_pct         = columns.Map(columns.Text, columns.Float, required=False) # media -> % of the packets lost on receive (SIP session legs, updated during the call)
    client_ip        = columns.Text(required=False)
    user_agent       = columns.Text(required=False)
    relayed_by       = columns.Text(required=False)            # the node relaying the client's video room requests
    sip_backend      = columns.Text(required=False)
    call_link        = columns.Text(required=False)
    remote_user_agent = columns.Text(required=False)           # the far end's User-Agent / Server, on the SIP side of a webrtc leg
    sip_local_rtp    = columns.Map(columns.Text, columns.Text, required=False)  # media -> our RTP ip:port on the SIP side of a webrtc leg
    sip_remote_rtp   = columns.Map(columns.Text, columns.Text, required=False)  # media -> the far end's RTP ip:port, as its SDP has it (often a media relay)
    from_tag         = columns.Text(required=False)            # the SIP dialog's From and To tags
    to_tag           = columns.Text(required=False)
    # from the sylk-qos-server of the node, when it captured the leg
    qos_evaluation   = columns.Text(required=False)            # ok / ...
    qos_media_ok     = columns.Boolean(required=False)
    qos_loss_pct     = columns.Float(required=False)
    qos_packets_in   = columns.BigInt(required=False)          # client -> server
    qos_packets_out  = columns.BigInt(required=False)          # server -> client
    qos_conclusion   = columns.Text(required=False)
    # a webrtc leg's media as Janus reported it over the call (janus_events.py), written at its end
    quality          = columns.Text(required=False)            # good / medium / bad: the E-model grade
    quality_r        = columns.Float(required=False)           # E-model R factor, 0..100
    quality_mos      = columns.Float(required=False)           # its MOS, 1..4.5
    loss_out_pct     = columns.Map(columns.Text, columns.Float, required=False) # media -> % lost server -> client, as the client reported it
    rtt_ms           = columns.Map(columns.Text, columns.Float, required=False) # media -> average RTT Janus <-> client
    jitter_ms        = columns.Map(columns.Text, columns.Float, required=False) # media -> average jitter of what the client sends
    kbps_in          = columns.Map(columns.Text, columns.Float, required=False) # media -> average kbit/s client -> server
    kbps_out         = columns.Map(columns.Text, columns.Float, required=False) # media -> average kbit/s server -> client


class CallRecord(_CallRecordColumns):
    __table_name__   = 'call_records'
    call_id          = columns.Text(partition_key=True)
    leg              = columns.Text(primary_key=True)          # <node>/<kind>/<direction>/<account>/<client ip:port>
    account          = columns.Text(required=False)
    started_at       = columns.DateTime()
    qos_summary      = columns.Text(required=False)            # the QoS server's whole summary.json (only here: the listing tables keep rows small)
    quality_summary  = columns.Text(required=False)            # the whole quality report of the leg's Janus media, JSON (only here)


class CallRecordByAccount(_CallRecordColumns):
    __table_name__   = 'call_records_by_account'
    account          = columns.Text(partition_key=True)
    month            = columns.Text(partition_key=True)        # YYYY-MM (UTC) of started_at
    started_at       = columns.DateTime(primary_key=True, clustering_order='DESC')
    call_id          = columns.Text(primary_key=True)
    leg              = columns.Text(primary_key=True)


class CallRecordByMonth(_CallRecordColumns):
    __table_name__   = 'call_records_by_month'
    month            = columns.Text(partition_key=True)        # YYYY-MM (UTC) of started_at
    started_at       = columns.DateTime(primary_key=True, clustering_order='DESC')
    call_id          = columns.Text(primary_key=True)
    leg              = columns.Text(primary_key=True)
    account          = columns.Text(required=False)


class CallRecordByDay(_CallRecordColumns):
    __table_name__   = 'call_records_by_day'
    day              = columns.Text(partition_key=True)        # YYYY-MM-DD (UTC) of started_at
    started_at       = columns.DateTime(primary_key=True, clustering_order='DESC')
    call_id          = columns.Text(primary_key=True)
    leg              = columns.Text(primary_key=True)
    account          = columns.Text(required=False)
