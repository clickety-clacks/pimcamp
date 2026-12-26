# Offline product journeys

Every pull request and push builds a fresh harness from the tested Git revision
and runs the native suites in a disposable Linux job. Use Python 3.12+,
Node 24+, Chromium and OpenSSL. The log identifies the revision, individual test outcomes
and each skip reason.

| Subproject | Journey and existing coverage |
| --- | --- |
| v1 process CLI and agent skill | Python discovery runs test_process_boundary through the public executable with isolated operations and observation subprocesses. Adapter, receipt and identity suites exercise its backing runtime. The skill is a client guide for the same executable. |
| v2 account mail CLI, HTTP service and reader/composer | Python discovery exercises mail operations and HTTP sessions. Node fixture checks cover drafts, reply/forward and explicit submission. Chromium follows a CLI-issued message link to the local HTTPS service, reads the fixture message, reviews and submits a reply, and the fixture adapter records exactly one threaded send. |
| Setup service, installer and credential helpers | Python discovery exercises prefix installation, configuration, helper calls, HTTP and private credential storage. The isolated vault test reports a skip when its system packages are absent. |
| Onboarding web client | onboarding_transport.mjs exercises cancellation, retry and setup recovery. Chromium follows the local launch handoff and saves and lists a synthetic account through the real HTTP service with fixture credential and protocol adapters. |

Run `scripts/test-journeys linux` from an Ops runner client with
`ORG_E2E_RUNNER` set to the shared bootstrap path.
The command bundles tracked files at HEAD, invokes the shared scaffold, and
submits the journey and inputs to the shared Linux runner. Ops owns reservation,
guest reset, log retention and cleanup. On a disposable CI worker,
`scripts/test-journeys ci` builds and executes the same payload locally.

Tests get a fresh home and temporary directory. The credentialed adapter,
IMAP APPEND and onboarding release tests retain their documented opt-ins for
authorized owners. Report their skips separately from offline passes. The
optional onboarding design gallery remains available as described in the README.

For every code change the delivery owner assigns a separate E2E modifier the
original request, readable PR and revision, relevant subproject and journey
command. The modifier exercises the change in an existing or new journey and
reports the tested revision, passes, skips and gaps before landing.
