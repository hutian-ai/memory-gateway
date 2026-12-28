# Curation on dedicated Hindsight banks

This optional adapter targets Hindsight API 1.4.1 in single-worker mode. It uses the HTTP extension point and a request-local copy of the engine. The two private engine dependencies for configuration and model calls are version-sensitive. Check both against the running release before upgrading. Normal retain, recall, worker settings and the default inference provider stay unchanged.

1. Mount `bank_consolidation.py` as a read-only module in the Hindsight container, for example at `/app/api/hindsight_api/bank_consolidation.py`. Set `HINDSIGHT_API_HTTP_EXTENSION=hindsight_api.bank_consolidation:BankConsolidation` and `HINDSIGHT_API_HTTP_BANK` to the canonical bank ID. The extension requires the existing tenant API key and checks the selected bank. Start one API worker.
2. In the gateway set `MEMORY_CURATION_RESOURCE` to the existing scoped resource ID and `MEMORY_CURATION_BANK` to that exact canonical bank. Only an operator-bound local Hindsight connection in verbatim mode qualifies. Leave these unset to disable this feature. Use a dedicated bank with one short verbatim fact per document. Do not share it with unrelated notes.
3. Call `POST /v2/resources/{resource_id}/curation` with the existing scoped credential. The read-only `state` action returns valid facts, their content hashes, consolidation state and native observation links. Partial snapshots and mismatched document hashes are rejected. The limit is 1000 rows including observations. Use the source ID and SHA-256 digest to check original text again at delivery.
4. A writer starts `consolidate` without a step. Send each returned message list and schema to the authorized model and return the JSON object as `answer` with the matching one-time `step`. A round expires in 105 seconds and the job in 230 seconds. Never switch models on a timeout. On interruption inspect the same bank and pending operation before resuming. Native counters can be zero on 1.4.1. Check the actual observation IDs, source links and consolidation status.
5. A writer may use `invalidate` with exact `revisions` containing fact UUID, source ID and version digest. This changes native visibility and preserves documents. Verify every result, then check the remaining facts for a required consolidation pass. Restoration is an operator action in Hindsight. Recheck the affected source versions and workbench binding before resuming admission.

The adapter only transports native requests and verified evidence. The application owns the choice of model and the decision to revoke a rule. The gateway does not publish the tenant credential, an inference URL or an arbitrary upstream route.

## Multiple banks

For more than one member, replace the single-bank settings in steps 1 and 2 with these environment variables. The sample names stand for existing resource IDs and canonical bank IDs.

```sh
HINDSIGHT_API_HTTP_BANKS='["bank-a","bank-b"]'
MEMORY_CURATION_BINDINGS='[["resource-a","bank-a"],["resource-b","bank-b"]]'
```

Each variable takes precedence over the corresponding legacy settings. An empty list disables that side. The gateway rejects ambiguous assignments, including a bank bound to two resources. Its normal resource permissions still apply. The extension validates its bank list at startup. Make changes while reviews are idle and restart the two services with matching lists.

One API worker can hold one live consolidation per authorized bank. A reply must match a pending step in that bank. Different banks can run concurrently. Keep the same paired model and bank throughout a job. Check each resource's native state and observation links separately after a run.

## Workspace member defaults

Operators can also authorize a dedicated namespace for role experience. On both the gateway and the extension, set `HUTIAN_CURATION_ROLE_NAMESPACES` to the same comma-separated SHA-256 hex digests of approved UTF-8 namespace strings. Omit the setting to keep only explicit bank bindings. Enroll only the dedicated experience namespace. Never enroll the ordinary resource namespace.

For a derived bank, send `role_scope` with the exact namespace string and the role UUID in `id` on each curation request. The existing resource credential is still required. Both services derive the canonical ID from the compact JSON array of the namespace and the role scope, using the workbench scoped key algorithm. The gateway requires the resource and bank IDs to coincide and excludes collisions with explicit assignments. The extension checks the tenant key and the derived ID before opening a consolidation step. Capability discovery without a role scope only advertises explicit assignments. Verify derived access using a scoped `state` request.

For a newly provisioned resource with no native bank, an authorized writer can issue `prepare` to run the provider's raw-storage checks and initialize the empty bank. A read never provisions a bank. Keep the same source IDs, credentials and namespace when updating a deployment.
