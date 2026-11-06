# File transfers on multiple SylkServer nodes

Status: proposal, implemented in stages (see the end).

Applies only to a SIP Thor deployment (`[ThorNetwork] enabled`) with the
Cassandra storage backend. Without both, file transfers behave as they always
did: stored and served by the one node.

## The problem

Calls and messaging already work on several webrtcgateway nodes: the accounts
are spread over them and all state lives in Cassandra. File transfers do not:
a file is written to the local `file_transfer_dir` of the node that received
it, while the download URL (`[WebServer] hostname`, shared by all nodes) can
land on any node, which answers 404 when the file is not on its own disk.

## How it works today

- Upload: HTTP `POST /webrtcgateway/filetransfer/<s>/<r>/<id>/<file>`
  (`web.py` `_accept_upload`) or an MSRP push (`__init__.py`
  `_handle_lookup_result`, finished in `sip_handlers.FileTransferHandler`).
  Both write `file_transfer_dir/<H[0]>/<top>/<sub>/<transfer_id>/<file>` and a
  `meta-<file>` sidecar, and announce the transfer by message, with a URL built
  from `server.url`.
- Download: `GET` on the same URL serves the local file, else 404; an MSRP pull
  (`_handle_pull_transfer`) also reads only the local disk.
- Node-local code: `release_transfer_files` / `transfer_folders` (storage.py),
  the hourly housekeeper `clean_filetransfers`, the admin endpoints (delete one,
  purge missing, delete orphans, account PURGE, `/media`, transfer listings
  with their on-disk checks, `/transfers/summary`), and `cancel_upload`, which
  finds the upload in the in-memory `TrackedUploadHTTPChannel.active_uploads`.
- SIP Thor: `ConferenceNode.handle_event` keeps `networks['webrtc_gateway']`,
  the IPs of the live nodes, and posts `ThorNetworkGotUpdate`. A node is known
  by `[SIP] local_ip`, the address its ThorEntity advertises.

## Design

Files stay on the node that received them; no replication. A Cassandra table
says which nodes hold a copy of each transfer, SIP Thor membership says which
of them are alive. Nodes are identified by IP only, nothing per node in DNS.

### Location table

    file_transfer_locations
      transfer_id   text        partition key: in every URL and message row
      folder        text        clustering key: "<H[0]>/<top>/<sub>/<transfer_id>",
                                relative to file_transfer_dir
      nodes         set<text>   IPs of the nodes that hold a copy
      filename, sender, receiver, size, content_type, hash, created_at

- Clustering on `folder` covers both orientations and the legacy plain and
  hashed folder names (see `transfer_folders`), and keeps two accounts that
  reuse a client-chosen transfer id apart.
- `nodes` is a set: a node adds itself with `nodes = nodes + {ip}`, no read
  first, and a transfer can live on more than one node (a restored backup
  while the original node comes back).
- Every write carries a TTL that ends a day after the housekeeper removes the
  file at the latest (file mtime + 2 * `filetransfer_expire_days` + 1 day).

### Writing locations

- When an upload (HTTP or MSRP) is stored, the node adds itself to the row.
- Reconcile: each node walks its own tree and claims every transfer folder it
  has not claimed since it started. It runs at startup (backfilling the
  transfers stored before this existed) and after every hourly housekeeper
  run (picking up files copied in from a backup, or after an IP change).
  Writes go to Cassandra in chunks, one chunk at a time, so the backfill does
  not delay message storage lookups queued behind it.

### Reading (GET)

1. File on local disk: served as now.
2. Else read the rows, keep the nodes that are live members of
   `webrtc_gateway`, minus self. None left: 404, logged as stored on an
   unreachable node (acceptable: a dead node's files are unavailable).
3. Else fetch it from a live holder:
   - proxy (default): stream it from an internal endpoint on that node,
     passing `Range` / `Content-Range` / `Content-Type` / `Content-Disposition`
     through, with producer/consumer flow control (files run to hundreds of
     MB). Works for every client, keeps one public hostname and certificate.
   - redirect (optional): 307 to the holder. Not to a bare IP over HTTPS
     (certificate). Needs a wildcard zone mapping names to IPs
     (`10-0-0-5.ft.example` -> 10.0.0.5, synthesized by the DNS server, so
     still nothing per node) and a wildcard certificate.
4. Transitional: no row at all -> HEAD the live nodes in parallel. Removed once
   every node has reconciled.

### Internal endpoint

`GET|HEAD|DELETE /webrtcgateway/internal/filetransfer/<folder>/<filename>`,
answered only to source IPs that are live `webrtc_gateway` members (as
`push_proxy.authorize_source` does with `thor_network`). Nodes connect to
`https://<ip>:<local_port>`. The certificate is not verified by default;
with `[General] filetransfer_proxy_verify_tls` enabled it is verified against
`[WebServer] hostname` with the system trust store. Mutual TLS with the Thor
certificate is the stronger alternative. The source IP of a node is
the address its outgoing connections use, which must be its `[SIP] local_ip`.

### MSRP pull, deletes, cancel, housekeeper

- MSRP pull of a file held elsewhere: a 180 is sent, the file and its `meta-`
  sidecar are copied from a live holder into the same folder here, keeping the
  modification time (so it expires with the original), this node claims it and
  becomes a second holder, and the session is accepted. A copy that outlasts
  the INVITE (the client gave up) is kept for the next pull.
- Deletes (`release_transfer_files`, admin delete / orphans / PURGE): look up
  the rows, internal DELETE on each live holder (best effort), delete the rows.
- Housekeeper: when it removes a transfer, it removes its IP from the row, and
  the row when no node is left.
- Cancel: a transfer id not in the local `active_uploads` is fanned out to the
  live nodes.

### Migration and restore

`tools/sylk-file-locations` (dry run unless `--apply`):

- Restore: copy the backed up tree into `file_transfer_dir` of any node,
  keeping relative paths and modification times (`rsync -a`), then run
  `sylk-file-locations claim --apply` there; without it, the next hourly
  reconcile does the same. The dead IP left in the rows is ignored, not being
  live.
- `move-node OLD NEW`: the whole tree of OLD was copied to NEW; replaces OLD by
  NEW in every row, keeping the TTL each row has left.
- `sync [NODE ...]`: rsyncs this node's tree to the given nodes, or to every
  other live `webrtc_gateway` node (asked from the local SylkServer at
  `/webrtcgateway/internal/nodes`), and claims the copies for each node
  reached; nothing is removed there.
- `forget-node IP`: removes a decommissioned node from every row.
- `show <transfer_id>`, `nodes`: inspect one transfer, or the transfers and
  bytes per node.

### Admin pages

`/media` disk usage stays per node, labelled with its IP. The on-disk and
missing checks (transfer listings, purge of missing files, transfers summary)
must use the table and liveness instead of `os.path.exists`, otherwise a file
on another node is reported missing and purge-missing deletes the message
rows of files that exist. Fixed in the same stage as the deletes.

## Open risks

- Upload authorisation: a POST without `Authorization: Apikey` is accepted
  only when a WebSocket of the sender, from the same IP, is on the node that
  receives the POST. Behind a non-sticky balancer, a client that does not
  send the token is refused intermittently. Independent of storage; clients
  should always send the token.
- `GET` is unauthenticated; the internal endpoint must not widen that.
- Conference `/filesharing` assumes room and participants on one node; out of
  scope.
- A transfer deleted while a node holding it is down stays on that node until
  it expires there; when the node comes back, its reconcile claims it again, so
  the file is downloadable by URL until then (its messages are gone).
- `/transfers/summary/<account>` and `/media` count this node's disk only
  (`/media` says which node). The admin transfer listing and purge of missing
  files do use the location table: a file on another node shows as stored
  `on <node>`, and is never purged as missing, even when that node is down.

## Stages

1. Location table, writes on upload, reconcile / backfill. No behaviour change.
2. GET via proxy, internal endpoint, transitional HEAD fallback.
3. Deletes, housekeeper, cancel fan-out, admin on-disk logic.
4. MSRP pull fetch-through, migration tool (`--forget-node`, on-demand claim).
5. Optional redirect mode.
