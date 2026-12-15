#!/usr/bin/env python3
"""Deterministic Pimcamp operations-port implementation for contract tests.

This is not a Himalaya response fixture. It implements Pimcamp's private port
directly, so it contains no invented lower-adapter syntax.
"""

import json
import os
from pathlib import Path
import sys
import time


def main() -> int:
    if len(sys.argv) != 4:
        return 2
    state_path = Path(sys.argv[1])
    calls_path = Path(sys.argv[2])
    operation = sys.argv[3]
    state = json.loads(state_path.read_text())
    behavior = state.get("behavior", {})
    if behavior.get(operation) == "nonreading_hang":
        with calls_path.open("a", encoding="utf-8") as calls:
            calls.write(json.dumps({"operation": operation}, separators=(",", ":")) + "\n")
        hang()
    request = json.loads(sys.stdin.read())
    call = {"operation": operation}
    if operation == "send":
        call["threading_present"] = request.get("threading") is not None
        call["sender"] = request.get("sender")
        if state.get("capture_send"):
            call["composition"] = request["composition"]
            call["threading"] = request["threading"]
    if operation == "move":
        call.update(source_folder=request["source_folder"], destination_folder=request["destination_folder"])
    if operation == "read":
        call["adapter_id"] = request["adapter_id"]
    with calls_path.open("a", encoding="utf-8") as calls:
        calls.write(json.dumps(call, separators=(",", ":")) + "\n")

    if behavior.get(operation) == "exited_leader_open_writer":
        helper = os.fork()
        if helper == 0:
            time.sleep(30)
            os._exit(0)
        Path(state["helper_pid_file"]).write_text(str(helper))
        sys.stdout.write(state["port_responses"][operation])
        sys.stdout.flush()
        os._exit(0)
    if operation in state.get("port_responses", {}):
        # Deterministic private-port output after consuming and recording the request.
        sys.stdout.write(state["port_responses"][operation])
        sys.stdout.flush()
        return 0
    if operation == "list_folders" and "folders" in state:
        return output({"ok": {"folders": state["folders"]}})
    if operation == "list":
        if behavior.get("list") == "hang":
            hang()
        if behavior.get("list") == "private_violation":
            return output({"private": state["private_operations_sentinel"]})
        cursor = request.get("cursor")
        try:
            offset = 0 if cursor is None else int(cursor.removeprefix("page:"))
        except ValueError:
            return output({"error": {"code": "invalid_request"}})
        limit = request["limit"]
        collection = state["messages"]
        if "folders" in state:
            folder = request.get("folder", "INBOX")
            collection = [
                message for message in collection if message["identity_evidence"]["folder"] == folder
            ]
        messages = collection[offset : offset + limit]
        summaries = []
        for message in messages:
            summary = {
                "adapter_id": message["adapter_id"],
                "from": message["from"],
                "subject": message["subject"],
                "received_at": message["received_at"],
                "unread": message["unread"],
            }
            if request.get("include_identity_evidence") and "identity_evidence" in message:
                summary["identity_evidence"] = message["identity_evidence"]
            summaries.append(summary)
        next_offset = offset + len(messages)
        next_cursor = f"page:{next_offset}" if next_offset < len(collection) else None
        value = {"ok": {"messages": summaries, "next_cursor": next_cursor}}
        if behavior.get("list") == "cleanup_hang":
            output(value)
            hang()
        return output(value)
    if operation == "resolve_identity":
        evidence = request["identity_evidence"]
        matches = [
            {"adapter_id": message["adapter_id"]}
            for message in state["messages"]
            if identity_matches(message.get("identity_evidence"), evidence)
        ]
        return output({"ok": {"matches": matches}})
    if operation == "move" and "folders" in state:
        destination = request["destination_folder"]
        if destination not in {folder["folder"] for folder in state["folders"]}:
            return output({"error": {"code": "not_found"}})
        for message in state["messages"]:
            if message["adapter_id"] == request["adapter_id"]:
                evidence = message["identity_evidence"]
                if evidence["folder"] != request["source_folder"]:
                    if evidence["folder"] == destination:
                        return output({"ok": {"status": "moved"}})
                    return output({"error": {"code": "conflict"}})
                evidence["folder"] = destination
                message["adapter_id"] = "moved-" + message["adapter_id"]
                state_path.write_text(json.dumps(state))
                return output({"ok": {"status": "moved"}})
        return output({"error": {"code": "not_found"}})
    if operation == "read":
        for message in state["messages"]:
            if message["adapter_id"] == request["adapter_id"]:
                return output(
                    {
                        "ok": {
                            "from": message["from"],
                            "to": message["to"],
                            "cc": message["cc"],
                            "reply_to": message["reply_to"],
                            "subject": message["subject"],
                            "sent_at": message["sent_at"],
                            "body_parts": message["body_parts"],
                            "threading": message["threading"],
                        }
                    }
                )
        return output({"error": {"code": "not_found"}})
    if operation == "send":
        selected = behavior.get("send", "success")
        if selected == "success":
            return output({"ok": {"status": "sent"}})
        if selected == "lost_response":
            return 0
        if selected == "accepted_then_timeout":
            # Controlled fixture transport acceptance is recorded before its
            # reply stalls; the application cannot infer this private fact.
            state["accepted_submissions"] = state.get("accepted_submissions", 0) + 1
            state_path.write_text(json.dumps(state))
            hang()
        if selected == "hang":
            hang()
        if selected in {"pause_success", "crash_pause"}:
            pause_file = Path(state["pause_file"])
            while not pause_file.exists():
                if selected == "crash_pause" and os.getppid() == 1:
                    return 0
                time.sleep(0.005)
            return output({"ok": {"status": "sent"}})
    if operation == "junk_capabilities":
        capabilities = state.get(
            "junk_capabilities", {"report_spam": False, "move_to_junk": False}
        )
        return output({"ok": capabilities})
    if operation in {"report_spam", "move_to_junk"}:
        if behavior.get(operation) == "lost_response":
            return 0
        adapter_id = request["adapter_id"]
        state["messages"] = [
            message for message in state["messages"] if message["adapter_id"] != adapter_id
        ]
        state_path.write_text(json.dumps(state))
        return output({"ok": {"filed": True}})
    return output({"error": {"code": "unsupported"}})


def identity_matches(current: object, issued: dict) -> bool:
    if isinstance(current, dict) and current.get("continuity") == issued.get("continuity") == "native":
        # Fixture-owned native identity survives label changes. All other
        # identity context, including the fixture account incarnation, must match.
        return {k: v for k, v in current.items() if k != "folder"} == {
            k: v for k, v in issued.items() if k != "folder"
        }
    return current == issued


def output(value: object) -> int:
    print(json.dumps(value, ensure_ascii=False, separators=(",", ":")), flush=True)
    return 0


def hang() -> None:
    while True:
        time.sleep(1)


if __name__ == "__main__":
    raise SystemExit(main())
