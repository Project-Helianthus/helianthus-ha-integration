# HA shared semantic snapshot consumer

This is the documentation slice for [issue #358](https://github.com/Project-Helianthus/helianthus-ha-integration/issues/358),
Refs Project #2 INT-15; it does not close the parent. The authoritative API is
[M07 shared snapshot read](https://github.com/Project-Helianthus/helianthus-docs/blob/main/api/semantic-snapshot-read.md).
M07 specifies a target contract, not evidence that either surface is implemented.
This page specifies consumption of that contract without defining new API fields
or native semantics.

## Capability and rollout boundary

| Layer | Present capability or required next step |
| --- | --- |
| Implemented client | The [ordinary GraphQL client](https://github.com/Project-Helianthus/helianthus-ha-integration/blob/main/custom_components/helianthus/graphql.py) sends queries and variables, returns `data`, and raises on GraphQL errors. It does not validate SemReg records or implement a shared-snapshot coordinator. |
| Existing pack consumers | [PV](https://github.com/Project-Helianthus/helianthus-ha-integration/blob/main/custom_components/helianthus/pv_m2m.py), [Storage](https://github.com/Project-Helianthus/helianthus-ha-integration/blob/main/custom_components/helianthus/storage_m2m.py) and [EVSE](https://github.com/Project-Helianthus/helianthus-ha-integration/blob/main/custom_components/helianthus/evse_m2m.py) consume separate fixed machine-to-machine projections. Their parsers, endpoint configuration and selection rules are not the ordinary M07 contract. |
| Initial shared-path rollout | Read-only PV, Storage, Infrastructure and EVSE sensors are created from the shared snapshot through a static descriptor table. They attach to the entry-owned coordinator through a deferred hook, are created only after a first admitted reading, and are enabled only for entries that configure `semantic_asset_ids`; an absent selection creates nothing. A fact already exposed by the existing PV, Storage or EVSE consumer creates no entity here only for the one asset that consumer is bound to; every other selected asset gets full descriptor coverage. Focused acceptance covers the sensors; the production gateway answers unavailable until its provider wiring lands. |
| Full INT-15 | All-five-pack decoding, coherent refresh, recovery and integration acceptance remain pending; persistent identity is implemented for the three sensor packs. Existing pack tests are not shared-snapshot runtime parity evidence. |

In the existing PV and Storage projections, a qualified fact whose candidate value
is missing, malformed, or in a different wire unit produces an unavailable sensor.
A warning identifies the fact and the reason. The sensor retains its identity and
display metadata and resumes reporting when a valid value arrives. Valid sibling
facts in the same response remain available. Snapshot, candidate identity, and
projection accounting must still validate before any readings are published.

The new path uses only ordinary `semanticSnapshot(assetIds: [ID!]!)`. It must
not fall back to MCP, machine-to-machine pack roots, legacy eBUS tools, native
probes or native decoding when this root is absent, fails or withholds data. A
gateway lacking the root is handled as in [Older gateways](#older-gateways).
Existing consumers remain independently owned until their explicit migration;
they are not fallback sources for a failed shared read. Keep legacy eBUS MCP
names, envelopes and behavior compatible. GraphQL/MCP data parity is a gateway
acceptance obligation; HA does not call MCP to establish it. All MCP namespaces
remain pre-stable; this page makes no stability promise before 1.0 and adds no
consumer authorization gate before 0.11, when authentication and
authorization frameworks arrive. Existing qualification and source trust
safeguards continue to apply independently of user authorization.

The entry-owned coordinator uses the entry's `scan_interval` option (default
60 seconds, minimum one second). Its public `supported` state is `None` before
support is established, `True` after a valid response, and `False` when the
recorded schema omits the snapshot root. An unsupported root stops polling and
explicit refresh requests. A new setup reads the schema again. Refresh failures
retain the original exception for diagnostics and log once per support/health
transition.

## One detached update

1. Select 1–32 distinct opaque asset IDs, at most 256 UTF-8 bytes each, according
   to M07. Preserve bytes: no trimming, case folding, locator interpretation or
   model-based discovery. Select all five packs through the same root; pack
   applicability comes from captured definitions, not the device family name.
2. Issue one operation for a refresh batch. The server captures once, including
   the bounded union of aliases. Do not assemble one update from independent
   requests, pages or retries: each retry is a new complete attempt. A deployment
   needing more assets uses independent refresh groups without a global revision
   or cross-group atomicity claim. The complete shared view has M07's 4 MiB bound;
   overflow is a whole-request failure, never a truncated success.
3. Decode into detached immutable client state before publishing any entity
   update. Each selected asset must appear once, with either the complete
   readable wrapper or the explicit unavailable shape. Reject duplicate assets,
   missing selected assets and inconsistent wrappers; never default missing
   required arrays or quality axes. Server array order is canonical, not request
   order; joins use identities rather than positions.
4. For every readable asset, require snapshot and every native binding `assetId`
   to match its wrapper `assetId`. Each identity link must belong to that asset
   and reference a binding in its snapshot, regardless of link state. Reject
   duplicate `bindingId` values and duplicate source identity pairs
   (`sourceId`, `sourceEpochId`) before constructing lookup collections. Every
   binding in the active snapshot must resolve its complete source identity pair
   against that snapshot's source descriptors, even when no active candidate
   references it. Active
   candidates' non-null source epochs must resolve in the snapshot. Non-null
   candidate binding IDs must resolve there with a matching source and epoch;
   any declared candidate epoch and driver generation must match that binding.
   Service and capability `instanceId` values must each be unique within their
   own collection. Every service `bindingId` must resolve to a binding, with
   equal `sourceEpochId` and `driverGeneration`. Every capability
   `serviceInstance` must resolve to a service and match that service's
   `bindingId`, `sourceEpochId` and `driverGeneration`; instance asset ownership
   is checked independently.
   This check does not require historical retained observations to resolve against
   active descriptors. Require
   the same `snapshotId` and complete revision vector in `snapshot`, `evaluation`
   and `projection`. The vector is
   `semantic`, `identity`, `facts`, `services`, `capabilities`, all decimal
   strings. Different assets may have different vectors: there is no global
   SemReg revision. Join evaluations using both `candidateId` and
   `candidateRevision` against candidate `candidateId` and `revision`. Retained
   evaluations must account for each retained snapshot observation exactly once,
   joining by candidate identity and revision and preserving the complete original
   observation; their evaluated freshness remains separate from source quality.
   Both retained arrays must use
   `helianthus.semantic.retained-observation/v1` on every observation before
   joining, even when two unsupported records otherwise match exactly.
   Retained observations remain separate from active candidates. Validate
   selections, if consumed, with contract `helianthus.semantic.selection/v1`
   against the same snapshot, vector, candidate,
   evaluation context/digest and policy version; they are presentation-only.
5. Require the projection manifest's `targetId` to be
   `target:semantic-snapshot-read`, `targetVersion` and `mappingRevision` to be
   `"1"`, and `kernelVersion` to match the snapshot's supported
   `helianthus.semantic.kernel/v1` contract. A mismatch rejects the whole attempt,
   preserving prior detached state and leaving the supplied input unchanged.
   Validate accounting against the captured pack versions. Manifest
   `(id, version)` pairs must be unique and include every active fact, service
   and capability pack reference. This is a subset check: a captured pack with
   no live instance, such as one with only an accounted withheld operation,
   remains valid. A missing instance pack or mismatched pack version rejects
   the whole attempt. Every fact and capability definition present in the
   snapshot must appear in `requested` and have a matching disposition.
   `unsupported`, like `withheld`, `unrepresentable` and `unknown`, requires a
   nonempty reason; absence alone cannot establish non-support. Retain all declared
   item kinds: `fact`, `relation`, `capability` and `operation`. Each requested
   `(kind, itemId)` needs exactly one disposition, with complete `sourceKeys`,
   `outcome`, `loss` and optional `reason`. Do not drop unknown, withheld,
   unsupported or unrepresentable siblings. `exact` with empty loss means exact
   representation, not qualification or admission. Alternatives and conflicts
   must not be silently collapsed into a chosen value. If no existing explicit
   presentation policy resolves candidates, expose no chosen sensor reading.
6. Commit the validated refresh atomically. On a root already known to be
   supported, a mixed identity/vector, malformed scalar, unresolved reference,
   GraphQL `errors` (including a missing sub-field), null root, transport
   failure, `CONFLICT`, `RESOURCE_EXHAUSTED` or `UNAVAILABLE` rejects the whole
   attempt. A recorded schema that omits the snapshot root is the separate
   unsupported case below. A rejected field on an offered root fails that read
   and polling continues.
   Keep the previous accepted detached state for diagnostics and recovery, mark
   affected live sensors unavailable, and never synthesize zero. Do not present
   a cache from a failed request as a new successful read.

### Older gateways

`fetch_semantic_snapshot` propagates `GraphQLResponseError` with its structured
`errors` intact for caller classification; its exception message remains bounded.
Malformed successful responses raise `SemanticSnapshotError`. The client never
retries with a reduced selection or another root.

The consumer reads the snapshot root when the recorded schema offers it, and
when no schema was recorded. A recorded schema that omits `semantic_snapshot`
leaves the consumer unsupported for this connection:

- The update does not send the snapshot query. One warning names the path. A
  later poll does not warn again and does not send the query.
- No shared-path entities are created. Polling stays stopped until a new setup.
  That state does not touch the existing PV, Storage and EVSE owners.
- A rejected field, including a missing sub-field on a root the recorded schema
  offers, fails that read. Polling continues. The first successful read marks
  an unknown consumer supported. A transport error keeps the current support
  state. There is no thinner query.
- A missing sub-field on a root already known to be supported is a whole-attempt
  failure under rule 6, not an unsupported verdict.

A successful response may explicitly mark one asset unavailable while preserving
readable siblings. Commit that result: retain the failed asset's descriptors and
last-known-good audit state, but do not serve it as current. A server lifecycle
read gate cannot be bypassed by cached state. M07 partial publication retains
omitted facts with their original aging policy; the consumer neither invents a
deletion from a sparse transport selection nor refreshes retained evidence's age.
A rejected publication does not change accepted source state. Fences, source
retirement tombstones and historical `retainedObservations` remain audit state;
they never become current facts, capability admission or write authority.

## Fields and exact scalar conversion

GraphQL recursively camelCases SemReg member names; code strings, definition IDs
and units keep their original values. In particular, `assetId`, `snapshotId`,
`candidateId`, `candidateRevision`, `packId`, `packVersion`, `factId`,
`effectiveAvailability`, `unavailableReason`, `sourceKeys` and
`retainedObservations` are GraphQL names. Candidate records use `revision`, not
`candidateRevision`. Do not expect an MCP `meta`/`data`/`error` wrapper under the
GraphQL root.

The production selection must include the full identity and dimensions, all
admitted `Value` arms, source quality, original times/freshness policy, evaluation
context/digest and evaluated facts, projection manifest/request accounting,
dispositions/losses, and selections when used. Choose typed fields from M07 and
the public SemReg contracts. An identity-only query or a selection omitting
quality is not sufficient for measurement admission. A partial GraphQL selection
is not canonical kernel JSON: never recompute source snapshot IDs or digests
from selected fields or the GraphQL envelope.

| Scalar / presence | Consumer rule |
| --- | --- |
| Quantity | Discriminate with `value.kind`. Build the exact decimal from string `quantity.number.coefficient` and integer `exponent10`: coefficient × ten to that exponent, using a decimal tuple or equivalent exact construction without ambient-context rounding. Validate canonical coefficient and exponent range -18 through 18. No binary float intermediate or implicit unit conversion. Preserve the definition-ID `unit`; map to an HA unit only through a reviewed exact mapping. If an HA boundary cannot represent it exactly, retain the exact source and withhold that reading pending an explicit loss policy. |
| Integer, revision, time | Decode `Uint64`, `Int64`, revisions, generations, nanoseconds and uncertainty from decimal strings with their declared bounds. Preserve `clockId` and monotonic `clockEpochId`; do not substitute receipt time or RFC3339 strings inside SemReg records. |
| Boolean / text | Present `false` and empty text are values where the pack permits them, not missing data. Do not turn status symbols into booleans. |
| Symbol / symbols | Preserve namespace, token and `known`, including `known: false` when public-safe. A symbols value has 1–64 entries; an empty symbols value is invalid. Required record arrays may legitimately be `[]`. |
| Missing value | A selected nullable GraphQL `value: null` is absent, not zero, false, empty text or unsupported. A field omitted from the query is unselected, not evidence of absence. SemReg optional JSON fields are omitted, not explicit JSON null; this differs from GraphQL nullable-field semantics. |

All following examples are synthetic fragments, not complete accepted readings.
This GraphQL variables object selects five opaque assets, not native addresses:

```json
{
  "assetIds": ["asset:evse", "asset:infrastructure", "asset:pv", "asset:storage", "asset:thermal"]
}
```

Every revision component remains a string, even when unchanged:

```json
{"semantic":"7","identity":"2","facts":"5","services":"1","capabilities":"1"}
```

Present exact zero, false and empty text are distinct from an absent value:

```json
[
  {"kind":"quantity","quantity":{"number":{"coefficient":"0","exponent10":0},"unit":"unit.watt"}},
  {"kind":"boolean","boolean":false},
  {"kind":"text","text":""}
]
```

A synthetic successful GraphQL envelope for an explicitly unknown selected asset
uses nullable fields, not an empty snapshot or a fabricated reading:

```json
{
  "data": {
    "semanticSnapshot": {
      "assets": [{
        "assetId": "asset:missing",
        "snapshot": null,
        "evaluation": null,
        "projection": null,
        "selections": [],
        "unavailableReason": "semantic.read.reason.asset_unknown"
      }]
    }
  }
}
```

## Availability, identity and qualification

Request and retain all independent quality axes: `assertion`, `qualification`,
`promotion`, `validity`, `availability`, `freshness` and `reasons`. Keep source
candidate quality/times/freshness policy immutable. Current freshness and
availability come from the matching evaluated candidate's `freshness` and
`effectiveAvailability`, not the original candidate alone. Freshness can change
without a publication revision changing; preserve evaluation context, digest and
deadlines and never make stale evidence fresh by resetting receipt time.
Incomparable clocks retain the owner's conservative unknown result.

An initially enabled sensor needs a present pack-valid value, a supported exact
HA mapping, current evaluated availability/freshness and the existing reviewed
qualification, promotion, validity and source-admission policy. Unknown policy
or missing evidence fails closed. Withheld/unavailable/withdrawn or stale/unknown
freshness does not yield a current measurement. Keep reasons and original last
value for diagnostics without publishing that value as current. No-readable-entry
reasons include `semantic.read.reason.asset_unknown`, `snapshot_unavailable`,
`source_unavailable` and `publication_withheld` under the same prefix. A connected
transport or readable candidate proves neither support nor admission.

The sensor platform defers shared-snapshot discovery until entry setup publishes
its coordinator after platform forwarding. Only a currently admitted reading
creates a new sensor; later loss retains that entity and makes it unavailable.
Display names include the asset and dimension ID/value. The PV active-power and
export-power limit argument fields have no measurement state class.

New semantic entity identity is scoped by the existing HA config entry and opaque
`assetId`, plus the complete semantic fact key: `packId`, `packVersion`, `factId`
and every typed dimension ID/value in canonical order. Never join by label,
array position, native binding/locator or family name. Candidate/source IDs,
`snapshotId`, revision vector, evaluation digest, value, quality and availability
are refresh provenance, not entity identity. Preserve one persisted descriptor
and unique ID through unknown, unavailable, withheld and recovered transitions,
reloads and candidate replacement for the same semantic key. Distinct dimensions
or assets must remain distinct entities. A pack-version change needs an explicit
compatibility/migration decision, not silent rekeying.

Existing `build_pv_unique_id`, `build_storage_unique_id` and
`build_evse_unique_id` hash an ordered JSON tuple of asset reference, fact ID,
dimension kind and dimension value, with the entry and pack family in the prefix.
Their persisted descriptor IDs must remain unchanged. Their single-dimension
legacy mapping is not a general serializer for a complete M07 `FactKey`. A
future shared adapter must explicitly reconcile existing descriptors before
creating entities, preserve approved IDs and reject ambiguous migration matches;
no new hash format or duplicate replacement entities are authorized here.
The shared sensors implement this identity for PV, Storage, Infrastructure and
EVSE:
the entry ID, opaque asset ID, pack ID, pack version, fact ID and every typed
dimension ID/value in canonical order are each escaped and joined with a fixed
separator. Label and position never contribute. Facts already exposed by the
legacy PV, Storage and EVSE consumers are flagged legacy-covered in the descriptor
table. Suppression is per asset and per pack: a flagged PV fact is skipped only
for the asset equal to the legacy PV consumer's configured asset reference, and
a flagged Storage fact only for the legacy Storage consumer's asset, and a
flagged EVSE fact only for the EVSE consumer's asset. Every other
asset, including further inverters, batteries and meters of a multi-asset
installation, creates entities for all mapped facts. Unflagged facts of the
bound asset are also created. Until the explicit migration the bound asset's
flagged facts remain with the legacy owner.

### Devices and asset selection

Each selected asset is one HA device, identified by the entry ID and a hash of
the opaque asset ID; entity unique IDs are unaffected. The device model comes
from the packs of the asset's mapped facts, never from a family name: PV facts
give `Inverter`, Storage facts `Battery`, EVSE facts `EV charger`, and Infrastructure facts `Meter` (meter
dimension present) or `Grid connection`. An asset with no mapped fact is
`Semantic asset`.

An asset that the PV, Storage or EVSE consumer also binds uses that consumer's
device instead: its identifier, model and name. When several of these consumers
bind the same asset, the first of PV, Storage, EVSE owns the device; this fixed
order never depends on the order in which the consumers were set up. When the
owning consumer is turned off and the entry reloads, the asset's entities report
the device of the next consumer in that order; turning it back on moves them
back. Every
entity of the asset, from each consumer and from the shared path, reports that
one device's identifier, model and name, so one asset is one HA device. Entity
unique IDs are unaffected, and so are the device of an asset that only the
shared path shows and the device a consumer reports when it binds the asset
alone.

For an asset reached through two or more of these paths, the moved entities
take the owning device's name in their displayed name and the owning device's
area. A custom name, area or labels given to the device they leave do not carry
over. Entity IDs and unique IDs do not change. On an installation that already
had several devices for one asset, the entities move to the owning device, and
the device they leave (a second consumer's device, or the shared device of an
asset that the EVSE consumer binds) stays in the device registry without
entities. Removing it is an operator action outside the integration.

Selection stays at 1–32 distinct opaque IDs per entry; more than 32 is rejected
at configuration. Operators find the published asset IDs in the gateway's
status tool or the Portal and enter them verbatim in the options flow. There is
no fallback to MCP, native probes or machine-to-machine roots, and no discovery
by device family. Descriptor coverage targets the public PV (phase and input
dimensions), Storage, Infrastructure (meter and grid connection) and EVSE (EVSE,
connector, phase, session and meter dimensions) fact sets.
A withheld, stale or unavailable fact makes its entity unavailable, never zero.
This is read-only; no writes or controls are added. Behavior against a live
multi-asset installation is Unknown until gateway publication and per-site
bring-up.

Documentary **Proven**, **Hypothesis** and **Unknown** describe evidence strength,
separately from machine qualification. M07 defines the required contract; this
page supplies no Proven runtime or physical result. Shared-path behavior is a
Hypothesis until implemented and exercised; live behavior remains Unknown.
Native interpretation requires its public native documentation first. Preserve
native evidence references and redaction/access markers without dereferencing
private evidence. In particular, `eebus-inbound` remains unknown pending STD-01;
retain `unknown_pending_normative_source`, candidate/unknown, unpromoted and non-actionable
state. No readable snapshot, profile match or transport establishes native
qualification or write permission.

## Pack scope and explicit later migrations

| Pack / device family | Shared contract capability | Initial entity rollout / later owner |
| --- | --- | --- |
| `helianthus.pack.pv` / PV-inverter | Decode complete snapshot, evaluation and accounting. | Read-only sensors for every selected asset; legacy-covered facts are skipped only for the asset bound to the legacy PV consumer until the explicit migration, which must keep current descriptor IDs. |
| `helianthus.pack.storage` / Storage-BMS | Same read contract, exact quantities and missing-value semantics. | Read-only sensors for every selected asset; legacy-covered facts are skipped only for the asset bound to the legacy Storage consumer until the explicit migration. No battery operation dispatch. |
| `helianthus.pack.infrastructure` / Infrastructure | Same read contract and independent asset revisions. | Read-only sensors with persistent identity and retained-unavailable behavior; no lifecycle writes. |
| `helianthus.pack.evse` / EVSE | Same read contract, exact quantities and missing-value semantics. | Read-only sensors for every selected asset; the configured and allocated current limits are skipped only for the asset bound to the EVSE consumer, which keeps its descriptor ownership and controls. |
| `helianthus.pack.thermal` / Thermal-HVAC | Decode and account without replacing existing semantic owners. | Zone/climate, DHW/water-heater, demand/status/valve and schedule migrations are later work. Keep existing coordinators, IDs, stale grace and guarded writes. |

Lifecycle, source admission, discovery/config-entry setup, unload/retry cleanup,
subscriptions and existing entity enable/disable owners also remain in place.
Their shared-path migrations require separately reviewed ownership, identity and
recovery changes. See the [offline consumer acceptance boundary](https://github.com/Project-Helianthus/helianthus-ha-integration/blob/main/docs/offline-consumer-acceptance-boundary.md)
for existing behavior; it is not evidence that the new path inherits that behavior.

Full INT-15 still needs synthetic all-five-pack adapter tests, every revision
component varied independently, exact scalar/presence cases, complete typed
identity/dimension variation, candidate joins, unavailable siblings, partial
last-known-good preservation, stale/unknown evaluation, mixed-revision rejection,
private-data withholding, restart/recovery and no-fallback assertions. Gateway
parity additionally needs the same detached read through both real adapters,
including aliases and concurrent publication isolation, plus legacy eBUS MCP
regressions. These are pending runtime acceptance, not results of this document.
The public documentation gate, full committed-head CI and independent review
remain separate. Real HA smoke is optional supplemental evidence; no hardware,
deployment, transport conformance or release claim follows from offline checks.
