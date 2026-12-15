# Lower adapter subfolder evidence

The private folder selectors are Gmail label IDs and IMAP LIST mailbox names.
Nested names are preserved. An omitted folder uses the configured inbox.
This document records source inspection, not credentialed acceptance.

Himalaya source pinned at ca88bee08ad2e92127b46dc6200d1e8201885156:

- src/gmail/labels/list.rs serializes labels with native id and display name.
- src/gmail/backend.rs passes mailbox IDs to messages.list. Its get_message
  performs account-global message_get; the mailbox does not constrain reading.
- src/gmail/messages/modify.rs accepts add-label/remove-label and returns the
  successful-modification message. These operations retain all other labels.
- src/imap/raw.rs sends tagged commands on a newly opened authenticated session
  and returns tagged failures as data. Every completion must be checked.

Dovecot source inspected at 82c8c11ac9c81845297a58b1df911049da32912c:

- src/imap/imap-search.c implements RETURN (SAVE).
- src/imap/imap-search-args.c resolves the SEARCHRES dollar set.
- src/imap/cmd-copy.c implements UID MOVE with that resolved set.

Dovecot moves re-resolve X-GUID account-wide, then select the current mailbox,
save a fresh X-GUID search and move that saved set in one fresh connection.
They never issue MOVE against the stale UID in a handle. A retry re-resolves
the identity and succeeds without mutation when already at the destination.
A post-move account-wide resolution verifies the destination.

Offline normalized-port tests exercise nested folders, stale locations,
ambiguous identities and retries. They are not real lower-tool evidence.
No isolated Dovecot daemon or Rust build toolchain was available during this
change, so an offline real lower-adapter journey was unavailable. Real Gmail
label listing/moves and Dovecot SEARCHRES/X-GUID moves still need permitted
credentialed captures, including reconnects, nested/non-ASCII mailbox names,
and viewer reads after moves. No live mail, credentials or installed adapter
configuration was accessed.
