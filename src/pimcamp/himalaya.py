"""Himalaya 2.1 mail-operations adapter.

The lower JSON shapes follow the reviewed Himalaya source at commit
bbdfb09b8b8841a509df463a80066531fb81af04 and its locked pimalaya-cli 0.2.4
printer. Parser fixtures must still come from a real credentialed capture.
"""

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, getaddresses, make_msgid, parsedate_to_datetime
import json
import os
import re
import signal
import subprocess
import time
from typing import Any

from .config import HimalayaConfig
from .dovecot import DovecotIdentity, decode_handle
from .diagnostics import emit
from .errors import NotSubmittedError, PimcampError, unavailable
from .jsonio import loads_one
from .identity import validate_identity_evidence


_MESSAGE_ID = re.compile(r"<[^<>\s]+>")


class HimalayaOperationsAdapter:
    adapter_class = "himalaya"

    def __init__(self, config: HimalayaConfig):
        self.config = config

    def call(
        self,
        operation: str,
        payload: dict[str, Any],
        deadline: float,
        *,
        mutation: bool = False,
    ) -> Any:
        if operation == "list_folders":
            return self._list_folders(deadline)
        if operation == "search":
            return self._search(payload, deadline)
        if operation == "move":
            return self._move(payload, deadline)
        if operation == "list":
            if payload.get("include_identity_evidence") and self.config.backend == "dovecot":
                return self._dovecot_list(payload, deadline)
            result = self._list(payload, deadline)
            observed_folder = result.pop("_folder", payload.get("folder", self.config.inbox))
            if payload.get("include_identity_evidence") and self.config.backend == "gmail":
                result = {**result, "messages": [
                    {**item, "identity_evidence": {
                        "namespace": "gmail-message-v1", "key": item["adapter_id"],
                        "continuity": "native", "backend": "gmail",
                        "folder": observed_folder, "generation": None,
                    }} for item in result["messages"]
                ]}
            return result
        if operation == "resolve_identity":
            return self._resolve_identity(payload, deadline)
        if operation == "read":
            if self.config.backend == "dovecot":
                folder, uid, guid = decode_handle(payload["adapter_id"])
                raw = DovecotIdentity(self._run_json).read(folder, uid, guid, deadline)
                return self._parse_message(raw)
            return self._read(payload, deadline)
        if operation == "send":
            return self._send(payload, deadline)
        if operation == "junk_capabilities":
            return {
                "report_spam": False,
                "move_to_junk": self.config.junk_mailbox is not None,
            }
        if operation == "report_spam":
            raise PimcampError("unsupported", "Himalaya has no proved spam-reporting call.")
        if operation == "move_to_junk":
            return self._move_to_junk(payload, deadline)
        raise PimcampError("unsupported", "The Himalaya operation is unsupported.")

    def _list_folders(self, deadline: float) -> dict[str, Any]:
        if self.config.backend == "dovecot":
            return {"folders": DovecotIdentity(self._run_json).folder_entries(deadline)}
        if self.config.backend != "gmail":
            raise PimcampError("unsupported", "Folder selection requires a configured backend.")
        output = self._run_json(["gmail", "labels", "list"], None, deadline)
        if not isinstance(output, dict) or not isinstance(output.get("labels"), list):
            raise unavailable("Himalaya returned invalid Gmail labels.")
        folders = []
        for label in output["labels"]:
            if (not isinstance(label, dict) or not isinstance(label.get("id"), str)
                    or not isinstance(label.get("name"), str)):
                raise unavailable("Himalaya returned invalid Gmail label metadata.")
            folders.append({"folder": label["id"], "name": label["name"]})
        return {"folders": folders}

    def _folder(self, payload: dict[str, Any], deadline: float) -> str:
        # Default names/aliases retain the original lower account resolution.
        # Explicit Gmail selectors bypass the shared alias resolver entirely.
        return payload.get("folder", self.config.inbox)

    def _move(self, payload: dict[str, Any], deadline: float) -> dict[str, str]:
        destination = payload["destination_folder"]
        if self.config.backend == "dovecot":
            return DovecotIdentity(self._run_json).move(
                payload["adapter_id"], payload["source_folder"], destination, deadline)
        if self.config.backend != "gmail":
            raise PimcampError("unsupported", "Moving requires a configured backend.")
        source = payload["source_folder"]
        identifier = payload["adapter_id"]
        labels = self._native_message_labels(identifier, deadline)
        if source not in labels:
            if destination in labels:
                return {"status": "moved"}
            raise PimcampError("conflict", "The message is no longer in the selected source folder.")
        if source == destination:
            return {"status": "moved"}
        output = self._run_json(
            ["gmail", "messages", "modify", identifier,
             "--add-label", destination, "--remove-label", source],
            None, deadline, mutation=True, folder_move=True)
        if output != {"message": f"Gmail message `{identifier}` successfully modified"}:
            raise PimcampError("outcome_unknown", "The Gmail move outcome is unknown.")
        return {"status": "moved"}

    def _dovecot_list(self, payload: dict[str, Any], deadline: float) -> dict[str, Any]:
        records, more = DovecotIdentity(self._run_json).list_page(
            payload.get("folder", self.config.inbox), _page(payload.get("cursor")), payload["limit"], deadline
        )
        messages = [{**record, "received_at": _iso_time(record["received_at"])} for record in records]
        return {"messages": messages, "next_cursor":
                f"page:{_page(payload.get('cursor')) + 1}" if more else None}

    def _search(self, payload: dict[str, Any], deadline: float) -> dict[str, Any]:
        if self.config.backend == "dovecot":
            return self._dovecot_search(payload, deadline)
        if self.config.backend == "gmail":
            return self._gmail_native_search(payload, deadline)
        return self._generic_search(payload, deadline)

    def _dovecot_search(self, payload: dict[str, Any], deadline: float) -> dict[str, Any]:
        page = _page(payload.get("cursor"))
        criteria = {
            k: payload[k]
            for k in ("query", "from", "to", "subject", "body", "after", "before", "unread")
            if k in payload
        }
        records, more = DovecotIdentity(self._run_json).search_page(
            payload.get("folder"),
            criteria,
            payload.get("sort", "date_desc"),
            page,
            payload["limit"],
            deadline,
        )
        messages = [{**record, "received_at": _iso_time(record["received_at"])} for record in records]
        return {
            "messages": messages,
            "next_cursor": f"page:{page + 1}" if more else None,
        }

    def _gmail_native_search_ids(
        self,
        folder: str | None,
        query: str | None,
        limit: int,
        token: str | None,
        deadline: float,
    ) -> tuple[list[str], str | None]:
        args = ["gmail", "messages", "list", f"--max-results={limit}"]
        if query:
            args.append(f"--query={query}")
        if folder is not None:
            args.append(f"--label={folder}")
            if folder in {"SPAM", "TRASH"}:
                args.append("--include-spam-trash")
        if token is not None:
            args.append(f"--page-token={token}")
        output = self._run_json(args, None, deadline)
        if not isinstance(output, dict) or not isinstance(output.get("ids"), list):
            raise unavailable("Himalaya returned invalid Gmail message IDs.")
        ids = []
        for item in output["ids"]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                raise unavailable("Himalaya returned invalid Gmail message ID metadata.")
            ids.append(item["id"])
        next_token = output.get("next_page")
        if next_token is not None and not isinstance(next_token, str):
            raise unavailable("Himalaya returned an invalid Gmail page token.")
        return ids, next_token

    def _gmail_native_search(self, payload: dict[str, Any], deadline: float) -> dict[str, Any]:
        limit = payload["limit"]
        folder = payload.get("folder")
        sort = payload.get("sort", "date_desc")
        query = _gmail_search_query(payload)
        if sort == "date_asc":
            all_ids: list[str] = []
            seen_tokens: set[str] = set()
            token: str | None = None
            while True:
                batch, token = self._gmail_native_search_ids(folder, query, 500, token, deadline)
                all_ids.extend(batch)
                if token is None:
                    break
                if token in seen_tokens:
                    raise unavailable("Himalaya returned a repeating Gmail page token.")
                seen_tokens.add(token)
            all_ids.reverse()
            page = _page(payload.get("cursor"))
            start = (page - 1) * limit
            page_ids = all_ids[start:start + limit]
            next_cursor: str | None = f"page:{page + 1}" if start + limit < len(all_ids) else None
        else:
            page_ids, next_cursor = self._gmail_native_search_ids(
                folder, query, limit, payload.get("cursor"), deadline
            )
        with ThreadPoolExecutor(max_workers=4) as workers:
            messages = list(workers.map(
                lambda identifier: self._gmail_native_summary(
                    identifier, deadline, include_folder=True, requested_folder=folder
                ),
                page_ids,
            ))
        if payload.get("include_identity_evidence"):
            messages = [
                {
                    **item,
                    "identity_evidence": {
                        "namespace": "gmail-message-v1",
                        "key": item["adapter_id"],
                        "continuity": "native",
                        "backend": "gmail",
                        "folder": item["folder"],
                        "generation": None,
                    },
                }
                for item in messages
            ]
        return {"messages": messages, "next_cursor": next_cursor}

    def _generic_search(self, payload: dict[str, Any], deadline: float) -> dict[str, Any]:
        page = _page(payload.get("cursor"))
        limit = payload["limit"]
        sort = payload.get("sort", "date_desc")
        query_expr = _himalaya_search_query(payload)
        if "folder" in payload:
            folder = payload["folder"]
            args = [
                "envelope",
                "search",
                f"--mailbox={folder}",
                "--page",
                str(page),
                "--page-size",
                str(limit),
                "--",
                query_expr,
            ]
            output = self._run_json(args, None, deadline)
            if not isinstance(output, dict) or set(output) != {"envelopes"} or not isinstance(output["envelopes"], list):
                raise unavailable("Himalaya returned an unknown envelope-search shape.")
            messages = [{**_summary(item), "folder": folder} for item in output["envelopes"]]
            next_cursor = f"page:{page + 1}" if len(messages) == limit else None
            return {"messages": messages, "next_cursor": next_cursor}

        mailboxes_output = self._run_json(["mailbox", "list"], None, deadline)
        if not isinstance(mailboxes_output, dict) or not isinstance(mailboxes_output.get("mailboxes"), list):
            raise unavailable("Himalaya returned an unknown mailbox-list shape.")
        folder_entries: list[tuple[str, str]] = []
        seen_selectors: set[str] = set()
        for entry in mailboxes_output["mailboxes"]:
            if not isinstance(entry, dict):
                raise unavailable("Himalaya returned an invalid mailbox entry.")
            selector = entry.get("id")
            name = entry.get("name")
            if not isinstance(selector, str) or not selector or not isinstance(name, str) or not name:
                raise unavailable("Himalaya returned an invalid mailbox entry.")
            if selector in seen_selectors:
                continue
            seen_selectors.add(selector)
            public_folder = name if selector.startswith("/") else selector
            folder_entries.append((selector, public_folder))
        if not folder_entries:
            raise unavailable("No selectable mailboxes were returned.")
        collected: list[dict[str, Any]] = []
        per_folder_size = max(limit * page, 100)
        any_folder_truncated = False
        for selector, public_folder in folder_entries:
            args = [
                "envelope",
                "search",
                f"--mailbox={selector}",
                "--page",
                "1",
                "--page-size",
                str(per_folder_size),
                "--",
                query_expr,
            ]
            output = self._run_json(args, None, deadline)
            if not isinstance(output, dict) or set(output) != {"envelopes"} or not isinstance(output["envelopes"], list):
                raise unavailable("Himalaya returned an unknown envelope-search shape.")
            envelopes = output["envelopes"]
            if len(envelopes) == per_folder_size:
                any_folder_truncated = True
            for item in envelopes:
                collected.append({**_summary(item), "folder": public_folder})
        reverse = sort != "date_asc"
        dated = [item for item in collected if item["received_at"] is not None]
        undated = [item for item in collected if item["received_at"] is None]
        dated.sort(key=lambda item: (item["received_at"], item["folder"], item["adapter_id"]), reverse=reverse)
        undated.sort(key=lambda item: (item["folder"], item["adapter_id"]))
        ordered = dated + undated
        start = (page - 1) * limit
        has_more = start + limit < len(ordered) or (any_folder_truncated and len(ordered[start:start + limit]) == limit)
        return {
            "messages": ordered[start:start + limit],
            "next_cursor": f"page:{page + 1}" if has_more else None,
        }

    def _resolve_identity(self, payload: dict[str, Any], deadline: float) -> dict[str, Any]:
        if self.config.backend == "dovecot":
            return DovecotIdentity(self._run_json).resolve(payload.get("identity_evidence"), deadline)
        if self.config.backend != "gmail":
            raise PimcampError("unsupported", "Stable identity requires the explicit Gmail backend.")
        evidence = validate_identity_evidence(payload.get("identity_evidence"))
        if evidence is None or any(evidence[key] != value for key, value in {
            "namespace": "gmail-message-v1", "continuity": "native",
            "backend": "gmail", "generation": None,
        }.items()):
            raise PimcampError("unsupported", "The native identity context is unsupported.")
        adapter_id = self._native_message_id(evidence["key"], deadline)
        if adapter_id != evidence["key"]:
            raise PimcampError("conflict", "The native message identity did not match.")
        return {"matches": [{"adapter_id": adapter_id}]}

    def _native_message_id(self, key: str, deadline: float) -> str:
        # Direct lookup is account-wide; the issuing folder is only an observation.
        # Without evidenced lower error classification, a failed lookup stays
        # unavailable rather than being guessed to mean deletion.
        output = self._run_json(
            ["gmail", "messages", "get", key, "--format", "metadata"], None, deadline
        )
        if not isinstance(output, dict) or not isinstance(output.get("id"), str) or not output["id"]:
            raise unavailable("Himalaya returned invalid native message metadata.")
        return output["id"]

    def _native_message_labels(self, key: str, deadline: float) -> set[str]:
        # ca88bee src/gmail/messages/get.rs serializes label_ids as label-ids
        # (kebab-case), rather than the Gmail REST resource's labelIds.
        output = self._run_json(
            ["gmail", "messages", "get", key, "--format", "metadata"], None, deadline
        )
        if not isinstance(output, dict) or output.get("id") != key:
            raise PimcampError("conflict", "The native message identity did not match.")
        labels = output.get("label-ids")
        if not isinstance(labels, list) or any(not isinstance(label, str) for label in labels):
            raise unavailable("Himalaya returned invalid native message labels.")
        return set(labels)

    def _list(self, payload: dict[str, Any], deadline: float) -> dict[str, Any]:
        if self.config.backend == "gmail" and "folder" in payload:
            return self._gmail_native_list(payload, deadline)
        page = _page(payload.get("cursor"))
        folder = self._folder(payload, deadline)
        output = self._run_json(
            [
                "envelope",
                "list",
                "--mailbox",
                folder,
                "--page",
                str(page),
                "--page-size",
                str(payload["limit"]),
            ],
            None,
            deadline,
        )
        if not isinstance(output, dict) or set(output) != {"envelopes"}:
            raise unavailable("Himalaya returned an unknown envelope-list shape.")
        envelopes = output["envelopes"]
        if not isinstance(envelopes, list):
            raise unavailable("Himalaya returned an unknown envelope-list shape.")
        messages = [_summary(item) for item in envelopes]
        next_cursor = f"page:{page + 1}" if len(messages) == payload["limit"] else None
        return {"messages": messages, "next_cursor": next_cursor, "_folder": folder}

    def _gmail_native_ids(self, folder: str, limit: int, token: str | None, deadline: float):
        args = ["gmail", "messages", "list", "--label", folder, "--max-results", str(limit)]
        if folder in {"SPAM", "TRASH"}:
            args.append("--include-spam-trash")
        if token is not None:
            args.extend(["--page-token", token])
        output = self._run_json(args, None, deadline)
        if not isinstance(output, dict) or not isinstance(output.get("ids"), list):
            raise unavailable("Himalaya returned invalid Gmail message IDs.")
        ids = []
        for item in output["ids"]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                raise unavailable("Himalaya returned invalid Gmail message ID metadata.")
            ids.append(item["id"])
        token = output.get("next_page")
        if token is not None and not isinstance(token, str):
            raise unavailable("Himalaya returned an invalid Gmail page token.")
        return ids, token

    def _gmail_native_summary(
        self,
        identifier: str,
        deadline: float,
        *,
        include_folder: bool = False,
        requested_folder: str | None = None,
    ):
        output = self._run_json(
            ["gmail", "messages", "get", identifier, "--format", "metadata"], None, deadline)
        if not isinstance(output, dict) or output.get("id") != identifier:
            raise unavailable("Himalaya returned invalid Gmail message metadata.")
        headers, labels = output.get("headers"), output.get("label-ids")
        if (not isinstance(headers, list) or not isinstance(labels, list)
                or any(not isinstance(label, str) for label in labels)):
            raise unavailable("Himalaya returned invalid Gmail summary metadata.")
        fields = {}
        for header in headers:
            if (not isinstance(header, dict) or not isinstance(header.get("name"), str)
                    or not isinstance(header.get("value"), str)):
                raise unavailable("Himalaya returned invalid Gmail message headers.")
            fields.setdefault(header["name"].lower(), header["value"])
        # Match the shared Gmail backend's envelope_from: first headers,
        # Date (rather than internal-date), and UNREAD label membership.
        summary: dict[str, Any] = {
            "adapter_id": identifier,
            "from": _gmail_addresses(fields.get("from", "")),
            "subject": fields.get("subject", ""),
            "received_at": _mail_time(fields.get("date")),
            "unread": "UNREAD" in labels,
        }
        if include_folder:
            summary["folder"] = _gmail_native_folder(labels, requested_folder)
        return summary

    def _gmail_native_list(self, payload: dict[str, Any], deadline: float):
        limit, folder = payload["limit"], payload["folder"]
        ids, token = self._gmail_native_ids(folder, limit, payload.get("cursor"), deadline)
        # Pinned CLI offers individual metadata gets, not batch get. Keep a
        # modest private fan-out, ordered results and one absolute deadline.
        with ThreadPoolExecutor(max_workers=4) as workers:
            messages = list(workers.map(
                lambda identifier: self._gmail_native_summary(identifier, deadline), ids))
        return {"messages": messages, "next_cursor": token, "_folder": folder}

    def _read(self, payload: dict[str, Any], deadline: float) -> dict[str, Any]:
        output = self._run_json(
            [
                "message",
                "read",
                payload["adapter_id"],
                "--mailbox",
                self.config.inbox,
                "--raw",
            ],
            None,
            deadline,
            missing_is_not_found=True,
        )
        if not isinstance(output, dict) or set(output) != {"message"}:
            raise unavailable("Himalaya returned an unknown raw-message shape.")
        raw = output["message"]
        if not isinstance(raw, str):
            raise unavailable("Himalaya returned an unknown raw-message shape.")
        return self._parse_message(raw.encode("utf-8"))

    @staticmethod
    def _parse_message(raw: bytes) -> dict[str, Any]:
        try:
            message = BytesParser(policy=policy.default).parsebytes(raw)
        except Exception as exc:
            raise unavailable("Himalaya returned an invalid RFC 5322 message.") from exc
        body_parts: list[dict[str, str]] = []
        for part in message.walk():
            media_type = part.get_content_type()
            if part.is_multipart() or media_type not in {"text/plain", "text/html"}:
                continue
            if part.get_content_disposition() == "attachment":
                continue
            try:
                content = part.get_content()
            except Exception as exc:
                raise unavailable("Himalaya returned an undecodable message body.") from exc
            if not isinstance(content, str):
                raise unavailable("Himalaya returned an undecodable message body.")
            body_parts.append({"media_type": media_type, "content_utf8": content})
        message_id = _one_message_id(message.get("Message-ID"))
        references = _message_ids(" ".join(message.get_all("References", [])))
        return {
            "from": _addresses(message.get_all("From", [])),
            "to": _addresses(message.get_all("To", [])),
            "cc": _addresses(message.get_all("Cc", [])),
            "reply_to": _addresses(message.get_all("Reply-To", [])),
            "subject": str(message.get("Subject", "")),
            "sent_at": _mail_time(message.get("Date")),
            "body_parts": body_parts,
            "threading": {"message_id": message_id, "references": references},
        }

    def _send(self, payload: dict[str, Any], deadline: float) -> dict[str, str]:
        composition = payload["composition"]
        sender = payload.get("sender", self.config.sender)
        try:
            raw = self._message(
                composition, payload["threading"], sender, payload.get("attachments", [])
            )
        except PimcampError:
            raise
        except Exception as exc:
            raise unavailable("Pimcamp could not build the RFC 5322 message.") from exc
        recipients = [
            item["address"]
            for field in ("to", "cc", "bcc")
            for item in composition[field]
        ]
        args = ["smtp", "send", "--mail-from", sender["address"]]
        for recipient in recipients:
            args.extend(("--rcpt-to", recipient))
        output = self._run_json(
            args,
            raw,
            deadline,
            mutation=True,
            pre_submission_retry_safe=payload.get("_pimcamp_browser_reply") is True,
        )
        if output != {"message": "Message successfully sent"}:
            raise PimcampError("outcome_unknown", "The Himalaya send outcome is unknown.")
        return {"status": "sent"}

    def _move_to_junk(
        self, payload: dict[str, Any], deadline: float
    ) -> dict[str, bool]:
        junk = self.config.junk_mailbox
        if junk is None:
            raise PimcampError("unsupported", "No configured junk mailbox is available.")
        output = self._run_json(
            [
                "message",
                "move",
                "--from",
                self.config.inbox,
                "--to",
                junk,
                payload["adapter_id"],
            ],
            None,
            deadline,
            mutation=True,
        )
        return {"filed": output == {"message": "1 message successfully moved"}}

    def _message(
        self,
        composition: dict[str, Any],
        threading_context: dict[str, Any] | None,
        sender: dict[str, str | None] | None = None,
        attachments: list[dict[str, str]] | None = None,
    ) -> bytes:
        message = EmailMessage(policy=policy.SMTP)
        sender = sender or self.config.sender
        message["From"] = str(
            Address(display_name=sender["name"] or "", addr_spec=sender["address"])
        )
        for header, field in (("To", "to"), ("Cc", "cc")):
            addresses = composition[field]
            if addresses:
                message[header] = ", ".join(_render_address(item) for item in addresses)
        message["Subject"] = composition["subject"]
        message["Date"] = format_datetime(datetime.now(timezone.utc))
        message["Message-ID"] = make_msgid()
        if composition["kind"] == "reply":
            if not isinstance(threading_context, dict) or set(threading_context) != {
                "message_id",
                "references",
            }:
                raise unavailable("The reply threading context is invalid.")
            source_id = threading_context["message_id"]
            references = threading_context["references"]
            if source_id is not None and not isinstance(source_id, str):
                raise unavailable("The reply threading context is invalid.")
            if not isinstance(references, list) or any(
                not isinstance(item, str) for item in references
            ):
                raise unavailable("The reply threading context is invalid.")
            if source_id is not None:
                message["In-Reply-To"] = source_id
                message["References"] = " ".join([*references, source_id])
        message.set_content(composition["body_text"])
        for attachment in attachments or []:
            maintype, _, subtype = attachment["content_type"].partition("/")
            message.add_attachment(
                base64.b64decode(attachment["content_base64"], validate=True),
                maintype=maintype,
                subtype=subtype,
                filename=attachment["filename"],
            )
        return message.as_bytes()

    def _run_json(
        self,
        args: list[str],
        input_bytes: bytes | None,
        deadline: float,
        *,
        mutation: bool = False,
        missing_is_not_found: bool = False,
        pre_submission_retry_safe: bool = False,
        folder_move: bool = False,
    ) -> Any:
        command = self._base_command() + args
        try:
            timeout = _remaining(deadline)
        except PimcampError as exc:
            if folder_move:
                raise NotSubmittedError("Himalaya did not start the folder move.") from exc
            if pre_submission_retry_safe:
                raise NotSubmittedError("Himalaya did not start the reply submission.") from exc
            raise _after_attempt(mutation, "Himalaya exceeded its wait bound.") from exc
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            raise NotSubmittedError("Himalaya could not start.") from exc
        try:
            stdout, _ = process.communicate(input_bytes, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _kill(process)
            emit(adapter_class=self.adapter_class, forced_termination=True)
            raise _after_attempt(mutation, "Himalaya exceeded its wait bound.") from exc
        if process.returncode != 0:
            if missing_is_not_found and _is_not_found(stdout):
                raise PimcampError("not_found", "The message no longer exists.")
            raise _after_attempt(mutation, "Himalaya returned a normalized failure.")
        try:
            return loads_one(stdout)
        except PimcampError as exc:
            raise _after_attempt(mutation, "Himalaya returned invalid JSON.") from exc

    def _base_command(self) -> list[str]:
        command = [
            self.config.executable,
            "--json",
            "--account",
            self.config.account,
        ]
        if self.config.config_paths:
            command.extend(("--config", ":".join(self.config.config_paths)))
        if self.config.backend is not None:
            command.extend(("--backend", "imap" if self.config.backend == "dovecot" else self.config.backend))
        return command


_GMAIL_ATTRIBUTE_LABELS = frozenset({
    "UNREAD",
    "STARRED",
    "IMPORTANT",
    "CATEGORY_PERSONAL",
    "CATEGORY_SOCIAL",
    "CATEGORY_PROMOTIONS",
    "CATEGORY_UPDATES",
    "CATEGORY_FORUMS",
})


def _gmail_native_folder(labels: list[str], requested_folder: str | None) -> str:
    if requested_folder is not None:
        return requested_folder
    if "INBOX" in labels:
        return "INBOX"
    for label in labels:
        if label and label not in _GMAIL_ATTRIBUTE_LABELS:
            return label
    return "ALL"


def _gmail_quote(value: str, *, always: bool = False) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    if always or any(ch.isspace() or ch in '()"' for ch in value):
        return f'"{escaped}"'
    return escaped


def _gmail_search_query(payload: dict[str, Any]) -> str | None:
    parts: list[str] = []
    if "query" in payload:
        parts.append(payload["query"])
    for field in ("from", "to", "subject"):
        if field in payload:
            parts.append(f"{field}:{_gmail_quote(payload[field])}")
    if "body" in payload:
        parts.append(_gmail_quote(payload["body"], always=True))
    if "after" in payload:
        parts.append(f"after:{payload['after'].replace('-', '/')}")
    if "before" in payload:
        parts.append(f"before:{payload['before'].replace('-', '/')}")
    if "unread" in payload:
        parts.append("is:unread" if payload["unread"] else "is:read")
    return " ".join(parts) if parts else None


def _himalaya_term(value: str) -> str:
    # Himalaya 2.1's envelope search DSL uses backslash escapes only for \, space, (, and ).
    # Surrounding double quotes are treated as literal characters.
    return "".join("\\" + ch if ch in ("\\", " ", "(", ")") else ch for ch in value)


def _himalaya_search_query(payload: dict[str, Any]) -> str:
    clauses: list[str] = []
    if "query" in payload:
        term = _himalaya_term(payload["query"])
        clauses.append(f"(from {term} or to {term} or subject {term} or body {term})")
    for field in ("from", "to", "subject", "body"):
        if field in payload:
            clauses.append(f"{field} {_himalaya_term(payload[field])}")
    if "after" in payload:
        day = payload["after"]
        clauses.append(f"(date {day} or after {day})")
    if "before" in payload:
        day = payload["before"]
        clauses.append(f"(not date {day} and not after {day})")
    if "unread" in payload:
        clauses.append("not flag seen" if payload["unread"] else "flag seen")
    direction = "asc" if payload.get("sort") == "date_asc" else "desc"
    order_clause = f"order by date {direction}"
    if clauses:
        return " and ".join(clauses) + " " + order_clause
    return order_clause


def _gmail_addresses(raw: str):
    # Preserve pinned GmailBackend.parse_addresses/parse_address summary rules.
    result = []
    for part in (value.strip() for value in raw.split(",")):
        if not part:
            continue
        opening = part.rfind("<")
        ending = part.find(">", opening) if opening >= 0 else -1
        if ending >= 0:
            name = part[:opening].strip().strip('"').strip()
            result.append({"name": name or None, "address": part[opening + 1:ending].strip()})
        else:
            result.append({"name": None, "address": part})
    return result


def _page(value: Any) -> int:
    if value is None:
        return 1
    if not isinstance(value, str) or not value.startswith("page:"):
        raise PimcampError("invalid_request", "The Himalaya page cursor is invalid.")
    try:
        page = int(value.removeprefix("page:"))
    except ValueError as exc:
        raise PimcampError("invalid_request", "The Himalaya page cursor is invalid.") from exc
    if page < 1:
        raise PimcampError("invalid_request", "The Himalaya page cursor is invalid.")
    return page


def _summary(value: Any) -> dict[str, Any]:
    expected = {
        "id",
        "message-id",
        "in-reply-to",
        "flags",
        "subject",
        "from",
        "to",
        "date",
        "size",
        "has-attachment",
    }
    if not isinstance(value, dict) or set(value) != expected:
        raise unavailable("Himalaya returned an unknown envelope shape.")
    if not isinstance(value["id"], str) or not isinstance(value["subject"], str):
        raise unavailable("Himalaya returned an unknown envelope shape.")
    flags = value["flags"]
    if not isinstance(flags, list) or any(
        not isinstance(flag, dict)
        or set(flag) != {"raw", "iana"}
        or not isinstance(flag["raw"], str)
        or flag["iana"] is not None
        and not isinstance(flag["iana"], str)
        for flag in flags
    ):
        raise unavailable("Himalaya returned an unknown flag shape.")
    return {
        "adapter_id": value["id"],
        "from": _lower_addresses(value["from"]),
        "subject": value["subject"],
        "received_at": _iso_time(value["date"]),
        "unread": not any(flag["iana"] == "seen" for flag in flags),
    }


def _lower_addresses(value: Any) -> list[dict[str, str | None]]:
    if not isinstance(value, list):
        raise unavailable("Himalaya returned an unknown address shape.")
    result = []
    for item in value:
        if (
            not isinstance(item, dict)
            or set(item) != {"name", "email"}
            or (
                item["name"] is not None
                and not isinstance(item["name"], str)
            )
            or not isinstance(item["email"], str)
        ):
            raise unavailable("Himalaya returned an unknown address shape.")
        result.append({"name": item["name"], "address": item["email"]})
    return result


def _addresses(headers: list[Any]) -> list[dict[str, str | None]]:
    return [
        {"name": name or None, "address": address}
        for name, address in getaddresses([str(header) for header in headers])
        if address
    ]


def _iso_time(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise unavailable("Himalaya returned an invalid message time.")
    try:
        parsed = (
            parsedate_to_datetime(value)
            if "," in value
            else datetime.fromisoformat(value.replace("Z", "+00:00"))
        )
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError):
        return None


def _mail_time(value: Any) -> str | None:
    if value is None:
        return None
    try:
        parsed = parsedate_to_datetime(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _message_ids(value: str) -> list[str]:
    return _MESSAGE_ID.findall(value)


def _one_message_id(value: Any) -> str | None:
    matches = _message_ids(str(value or ""))
    return matches[0] if matches else None


def _render_address(value: dict[str, Any]) -> str:
    return str(Address(display_name=value["name"] or "", addr_spec=value["address"]))


def _is_not_found(raw: bytes) -> bool:
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(value, dict) or set(value) != {"error", "sources", "backtrace"}:
        return False
    error = value["error"]
    return isinstance(error, str) and "message" in error.lower() and "not found" in error.lower()


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise unavailable("Himalaya exceeded its wait bound.")
    return remaining


def _after_attempt(mutation: bool, message: str) -> PimcampError:
    if mutation:
        return PimcampError("outcome_unknown", "The Himalaya mutation outcome is unknown.")
    return unavailable(message)


def _kill(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass
