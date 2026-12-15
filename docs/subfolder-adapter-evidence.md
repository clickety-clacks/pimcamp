# Lower adapter subfolder evidence

The private folder selectors are Gmail label IDs and IMAP LIST mailbox names.
Nested names are preserved. An omitted listing folder uses the configured inbox.
Moves require explicit source and destination selectors from list_folders;
neither selector is derived from the issuing identity evidence.
This document records source inspection, not credentialed acceptance.

Himalaya source pinned at ca88bee08ad2e92127b46dc6200d1e8201885156:

- src/gmail/labels/list.rs serializes labels with native id and display name.
- src/shared/mailbox/arg.rs resolves configured default mailbox aliases
  case-insensitively; default listing forwards the configured value unchanged
  to shared envelope list, retaining aliases even when display names differ.
- Explicit Gmail selections use src/gmail/messages/list.rs native `--label`,
  `--max-results`, `--page-token` and src/gmail/messages/get.rs metadata,
  avoiding shared alias remapping even when an alias collides with a label ID.
  The source serializes `ids`, optional `next_page`, `headers`, and `label-ids`.
  The adapter preserves page:N walking/full-page continuation and backend
  envelope summary rules (first headers, Date, sender parsing, UNREAD).
  Default evidence folder is an observation, not a move source.
- src/gmail/backend.rs passes mailbox IDs to messages.list. Its get_message
  performs account-global message_get; the mailbox does not constrain reading.
- src/gmail/messages/get.rs serializes metadata label_ids as `label-ids`
  (kebab-case), distinct from the REST spelling `labelIds`. Before modifying,
  the adapter checks source membership. Source absent plus destination present
  is a successful retry; both absent is a conflict. Explicit source selectors
  are label IDs and are never reinterpreted as configured display names.
- src/gmail/messages/modify.rs accepts add-label/remove-label and returns the
  successful-modification message. These operations retain all other labels.
- src/imap/raw.rs sends tagged commands on a newly opened authenticated session
  and returns tagged failures as data. Every completion must be checked.

Dovecot source inspected at 82c8c11ac9c81845297a58b1df911049da32912c:

- src/imap/imap-search.c implements RETURN (SAVE).
- src/lib-storage/mail-search-register-imap.c registers UID and X-GUID
  criteria; mail-search-build.c combines adjacent keys as an AND (SEARCH_SUB).
- src/imap/imap-search-args.c resolves the SEARCHRES dollar set.
- src/imap/cmd-copy.c implements UID MOVE with that resolved set.

Dovecot moves re-resolve X-GUID account-wide, require that the current mailbox
is the explicit source (or succeed when already at the destination), then
select the current mailbox,
save a fresh `UID SEARCH RETURN (SAVE) UID <resolved-uid> X-GUID <guid>`
intersection and move that saved set in one fresh connection. This set has
at most one UID. A new same-GUID copy at a different UID is excluded, even
when it arrives after preliminary lookup. A changed UID identity matches
nothing. Postverification can still report ambiguity after a copy, but the
mutation itself cannot move both UIDs.
They never issue MOVE against the stale UID in a handle. A retry re-resolves
the identity and succeeds without mutation when already at the destination.
A post-move account-wide resolution verifies the destination.

IMAP display names decode modified UTF-7, retaining the exact LIST wire name
as selector. Each lower raw invocation opens a fresh session. Pinned Himalaya
src/imap/client.rs and locked io-imap 0.5.0 session.rs do not enable UTF8=ACCEPT
or IMAP4rev2. CAPABILITY plus LIST in that same session therefore selects
rev1 decoding unless UTF8=ONLY applies. Ordinary Unicode names remain intact.
The io-imap crate checksum was verified against Cargo.lock:
`a836d408ba02ccbf3579cf725b6b6758da8a580f2ecd8badff9a4cf11cd1d076`.

Offline normalized-port tests exercise aliases and colliding native selectors,
page continuation/exhaustion, modified UTF-7 display, the duplicate-after-lookup
UID intersection, nested folders, stale locations,
ambiguous identities and retries. They are not real lower-tool evidence.
No isolated Dovecot daemon or Rust build toolchain was available during this
change, so an offline real lower-adapter journey was unavailable. Real Gmail
label listing/moves and Dovecot SEARCHRES/X-GUID moves still need permitted
credentialed captures, including reconnects, nested/non-ASCII mailbox names,
and viewer reads after moves. No live mail, credentials or installed adapter
configuration was accessed.
