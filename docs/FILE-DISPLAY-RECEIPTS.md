# Display receipts of files read on several devices

Status: open, for later analysis. Nothing in "Proposed change" is implemented.
Written 2026-12-15.

## Problem

An account has devices A and B. Somebody sends it a file.

1. A receives the file but cannot show it (no disk space, download or
   decryption failure). It may send an `error` IMDN.
2. A, or any other device, announces that the conversation was read.
3. B downloads the file and shows it, but sends no `displayed` IMDN, because the
   conversation was already read.

The sender is left with `error` (or `delivered`, when A reported nothing) for a
file that was displayed.

Seen on 2026-12-15 with four pictures: A sent `error` for each and announced the
conversation read within the same seconds. B started two minutes later, got the
files from the journal, showed them and sent nothing. The sender's row stayed at
state `error`, disposition `['display']`: no `displayed` was ever received.

## How it works today

Both storage backends, `sylk/applications/webrtcgateway/storage.py`:

- The sender's row starts at `accepted` and takes the state of each IMDN.
- The recipient's row is stored as `received` and `update()` never changes that
  state. An `error` sent by one of the recipient's devices leaves no trace in it.
- `update()` removes `positive-delivery` from the disposition on `delivered` and
  empties it on `displayed`. `error` leaves it alone.
- `mark_conversation_read()` empties the disposition of every message of the
  conversation, whether or not a `displayed` was sent for it.
- Clients take a journal entry without `display` in its disposition as already
  confirmed by another device. After step 2 this is wrong.

`mark_conversation_read()` is reached from `_RH_account_mark_conversation_read`
(handler.py) and `_handle_conversation_read` (sip_handlers.py).

Already changed on 2026-12-15: `displayed` is the final state in `update()`,
nothing replaces it. `error` can still replace `delivered`. This does not solve
the problem, as no `displayed` is sent.

## Why not a rule based on `error`

The first idea was: if a message has already failed and this device can display
it, it must still send `displayed`. The goal is right, but as a rule for files:

- B cannot know that A failed. The recipient's row does not record it, and the
  receipts an account sends are not journaled for its own devices.
- Order matters. A device that already has the message does not get its entry
  again, so it would need a live event, and would have to send `displayed` on
  whichever comes last: the error, or the file being shown.
- There may be no `error` at all. A device without disk space may just not
  download the file and still announce the conversation as read.

## Proposed change

For files, reading the conversation only clears the badge. Only a `displayed`
settles the receipt.

### Server

1. `mark_conversation_read()` keeps `display` in the disposition of
   `application/sylk-file-transfer` messages. `update()` already removes it when
   `displayed` arrives. Both backends.
2. The unread count sent with a push (`get_unread_messages` in sip_handlers.py)
   counts messages that have `display` in their disposition, so files that were
   read but never shown would stay in the badge. Count only what is newer than
   the last `application/sylk-conversation-read` entry of the conversation.
   Check the other users of the disposition too, e.g. `unread_text` in web.py.

### Clients

1. Send `displayed` when a received file is actually shown, if `display` was
   requested and no `displayed` is known to have been sent. A conversation read
   on another device does not cancel it. Same rule live and from the journal.
2. "Shown" means downloaded, decrypted and opened or rendered, not that the
   conversation is on screen: `displayed` is final, a false one cannot be undone.
3. Do not announce the conversation as read while received files could not be
   shown, including for lack of disk space.
4. Send `error` only when the file itself cannot be opened (e.g. wrong key), not
   for a local problem such as a missing file or no disk space.

Two devices may both send `displayed` for the same file. That is harmless.

## To analyse

- Read receipts switched off: if that is set on one device only, another device
  could now send the receipt. The setting must hold for the whole account.
- Old messages: no late receipts for an old history opened on a new device. Set
  an age limit, for instance relative to the first sync of the device.
- Deployment order: what current clients do with a journal entry that still has
  `display` followed by a conversation-read entry (badge, notifications, early
  `displayed` before the file is downloaded).
- Rows whose disposition was already emptied stay as they are.
- `update()` reads the row and then saves it. Two receipts handled at the same
  time, e.g. on two nodes, can still overwrite each other, including a
  `displayed`. Closing this needs a conditional update in Cassandra.

## Text messages

A text that A cannot decrypt and B can has the same problem. Keeping `display` on
every text until a `displayed` arrives would send many duplicate receipts, so
here the rule based on `error` fits better. It needs:

- `update()` recording `error` and `displayed` on the recipient's row, with
  `displayed` final, so that a late `error` does not reopen a settled message;
- a way to tell the account's other devices that are online, or already have the
  message. Do not reuse `message/imdn` for this without checking the clients:
  they may apply it to the received message as if it had been sent.

Second step, after files.

## Test cases

| Sequence | Sender must end at |
|---|---|
| A `error`, conversation read, B shows the file | `displayed` |
| Conversation read, A `error`, B shows the file | `displayed` |
| A has no disk space and sends nothing, conversation read, B shows the file | `displayed` |
| B shows the file, then A `error` | `displayed` |
| B online and already has the message, A `error`, B shows the file later | `displayed` |
| A `error`, conversation read, nobody shows the file | `error` |
| Conversation read, nobody downloads the file | `delivered` |
| Read receipts off for the account, B shows the file | not `displayed` |

In all of them the badge must be clear on every device after the conversation
was read.
