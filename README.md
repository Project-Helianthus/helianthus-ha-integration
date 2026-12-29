# helianthus-ha-integration

## Coordinated public name adoption

The integration consumes the gateway's snake_case GraphQL fields, including
`semantic_snapshot`, its nested identity/provenance members, `bus_summary`,
and the PV, storage and EVSE M2M roots. Zone room readings use
`zone_room_temperature` and `zone_room_humidity`; DHW readings keep their
separate published keys. `target_temp_c` remains provisional: the gateway's
manual/heating/cooling source selection still needs a public naming decision.

Circuit setters use their full canonical register names. The published circuit
read keys remain distinct from the setter keys. Renamed writable entities use
new canonical unique-ID components and are recreated; there is no unique-ID or
entity-registry migration, alias or old/new entity pair. Unrelated IDs remain.

The writable Frost Protection number is withdrawn, and the circuit query no
longer reads the field; no replacement special-function entity is published
pending the public value table. This change performs no
installed-state deletion or live registry operation.

This changes shipped artifacts (evidence class S). Affected security, hardware
and release-candidate evidence must be renewed before release. Synthetic tests
do not establish native qualification or physical validation. The coordinated
release remains subject to the public documentation gate.

`helianthus-ha-integration` is the Home Assistant custom integration for Helianthus GraphQL endpoints. It maps Helianthus runtime data to HA devices and entities (diagnostics, climate, DHW, energy).

## Purpose and Scope

### What belongs in this repository

- Home Assistant config flow and options flow (`custom_components/helianthus/config_flow.py`, `options_flow.py`).
- GraphQL client/discovery handling for endpoint consumption (`graphql.py`, `discovery.py`).
- Entity modeling for diagnostics, climate, water heater, and energy (`sensor.py`, `climate.py`, `water_heater.py`, `energy.py`).
- Device-scoped entity names are English translation strings: `custom_components/helianthus/strings.json` holds the entity section, and `scripts/generate_entity_translations.py` writes that section into `custom_components/helianthus/translations/en.json` from the descriptor tables.
- Local operator smoke profile tooling (`scripts/smoke_profile.py`, `scripts/run-ha-dual-topology-smoke.sh`).

### What does not belong in this repository

- eBUS transport/protocol implementations (handled in `helianthus-ebusgo`).
- Device/plane registry semantics (handled in `helianthus-ebusreg`).
- Gateway runtime/API serving (handled in `helianthus-gateway`).

## Status and Maturity

- Active integration with CI and unit tests.
- Suitable for onboarding contributors and validating operator workflows.
- Supports polling by default and optional subscriptions with polling fallback.

## Stable Instance Identity

- Helianthus discovery now treats `instance_guid` as the canonical installation identity.
- Config entries bind `unique_id` to the verified GraphQL value from `gatewayIdentity.instanceGuid`, not to `host:port`.
- `host`, `port`, `path`, and `transport` remain mutable transport coordinates and may be rewritten on verified rediscovery.
- Legacy reachable entries migrate in place on setup by fetching the stable GUID from the configured gateway endpoint.

## Helianthus Dependency Chain

```text
helianthus-ebusgo -> helianthus-ebusreg -> helianthus-gateway -> helianthus-ha-integration -> Home Assistant automations
  (transport)        (registry/schema)     (GraphQL/MCP runtime)      (HA integration layer)
```

## SemReg M2M TLS configuration

The optional PV, Storage, and EVSE consumers use the dedicated HTTPS M2M route.
Each enabled consumer requires an endpoint, an asset reference, and a server CA
certificate file. Server certificate verification and hostname checks remain
required. Client certificate and key file references are optional; leave both
blank to connect without a client certificate, or configure both to present one.
Only file paths are stored, never certificate or private-key contents.

This follows the [0.7 gateway M2M decision](https://github.com/Project-Helianthus/helianthus-gateway/issues/1127).
Protocol-native SHIP pairing, SKI allow-lists, SPINE bindings, and Matter ACLs
remain unchanged.

## SemReg electrical storage

The optional Storage boundary consumes only the server-verified HTTPS
`SemanticStorageCurrent` operation with
`PUBLIC_GRAPHQL_SEMANTIC_STORAGE_V1`. It accepts the fixed
`helianthus.pack.storage@1.1.0` projection after checking the configured asset,
SemReg source/binding/link identity, revisions, evaluation digest, manifest,
projection dispositions, losses, provenance, quality, availability, and
freshness. It creates stable entities for SOC, pack voltage/current/temperature,
cumulative charge/discharge Ah, and operating state.

`soft_starting` withdraws only operating state. Rejected reports retain the last
accepted coordinator state, while expired facts are unavailable. Cumulative Ah
remains Ah without a `total_increasing` state class: SemReg explicitly retains
counter reset/wrap continuity as native evidence. This integration has no
native Modbus/Growatt query, fallback, dual publication, control, or write path.

## Semantic resource discovery

The integration lists the resources that the gateway promotes and creates their
devices and read-only sensors without any selection in the options. One
equipment resource is one device, and the equipment that contains it is its
parent device. A resource that appears later gets its entities at the next
update.

For a listed battery pack on the energy plane that the rooted energy reads
miss, the integration reads `lens.electrical` at depth zero from the pack's
resource ID, pinned to the listing's cut. Its facts follow the same admission
rules as the rooted reads. The equipment composition still determines whether
the pack has a parent device.

A sensor is created when a lens carries the fact and a source promotes it, and
is then kept. It is unavailable until its first admitted reading. Its unique ID
contains the config entry, the resource, the element and the typed qualifiers.
Units are converted once from SI to the display unit. A withheld or invalid
reading makes only its own entity unavailable. Zero and false are real values.
There is no native fallback, control or write on this path.

See [docs/semantic-graph-consumer.md](docs/semantic-graph-consumer.md) for the
reads, devices, identities and conversions.

## Semantic graph actions

Four actions return what the gateway serves, as a response only:

- `helianthus.list_resources`: the resources of one cut.
- `helianthus.traverse`: the relations from an entry point.
- `helianthus.get_lens`: the resources and facts of one lens.
- `helianthus.get_element_catalog`: the elements, resource kinds and lenses.

Each action needs `config_entry_id`. A refused read returns an `error` object
with a stable code. See [the actions](docs/semantic-graph-consumer.md#actions)
for the fields and an example.

## SemReg EVSE current limits

The optional EVSE boundary uses server-verified HTTPS and only `SemanticEVSECurrent` with
`PUBLIC_GRAPHQL_SEMANTIC_EVSE_V1`. It accepts the fixed
`helianthus.pack.evse@1.0.0` projection after validating the configured asset,
source/binding/link identity, revision vector, evaluation digest, manifest,
selection, disposition, explicit loss, provenance, quality, availability, and
freshness. It creates stable read-only entities for configured current and,
when independently promoted, allocated current.

Missing, malformed, inhibited, correlation-mismatched, zero-timeout, or expired
provisional evidence withholds allocated current while retaining an independently
valid configured current. There is no native Tesla/Modbus query, fallback,
shadow, dual publication, charging-state inference, topology inference, control,
or write path. Gateway https://github.com/Project-Helianthus/helianthus-gateway/issues/965
owns one Tesla production-acquisition producer; it does not constrain this
protocol-neutral consumer's SemReg lifecycle or loss policy. This consumer
does not perform acquisition, credential, device, or Home Assistant actions.

## Diagnostics download

The config entry offers Home Assistant's diagnostics download. On request it
sends one GraphQL read per served semantic lens and one read for the gateway's bus observability summary
(`bus_summary`: status, counters and bounded-list counts), `watch_summary`,
`fm5_interpretation`, `vaillant_regulator_capability`, `daemon_status` and
`adapter_status`, and adds each coordinator's last update state (success and
the error type, never its message). The `semantic_graph` section gives the
newest cut, its completeness, the assets it does not include with their reasons,
the catalog digest and the number of resources of each lens. Bus message items, periodicity items and
identification evidence are never requested; the download polls nothing,
creates no entity and triggers no reload. A failed read appears as an error
entry. The host, host aliases, instance GUID, serial numbers, MAC addresses
and the M2M endpoints, asset references and certificate or key file paths are
redacted.

## Quickstart (copy/paste)

### 0) Prerequisites

- Python `3.11+`
- Home Assistant instance for integration install
- Reachable Helianthus gateway GraphQL endpoint (`host`, `port`, `path`, `transport`)

### 1) Clone and run local checks

```bash
git clone https://github.com/Project-Helianthus/helianthus-ha-integration.git
cd helianthus-ha-integration
./scripts/ci_local.sh
```

### 2) Focused test runs

```bash
python3 -m pytest tests/test_graphql.py
python3 -m pytest tests/test_device_ids.py
python3 -m pytest tests/test_smoke_profile.py
```

### 3) Install in Home Assistant

```bash
cp -R custom_components/helianthus /path/to/home-assistant/config/custom_components/
```

Restart Home Assistant, then add integration **Helianthus** from **Settings → Devices & Services**.

## Zone Device Model

Helianthus now attaches zone entities directly to physical room-control devices instead of creating virtual
zone devices in the Home Assistant device registry.

- `roomTemperatureZoneMapping=1` attaches the zone directly to the regulator room device (`VRC720`-class).
- `roomTemperatureZoneMapping=2/3/4` attaches the zone directly to the matching remote thermostat device
  (`VR92`-class and siblings).
- `roomTemperatureZoneMapping=0` or an absent mapping falls back to the physical regulator device.

If a mapped zone does not yet have a resolvable physical parent after the initial coordinator refresh, the
integration will not create a provisional zone device. Setup is retried instead.

## Zone and DHW freshness

Zone and DHW entities wait for their first positive semantic inventory. After creation, a short missing, empty, or
transport window retains positive last-known-good readings for two coordinator updates. Retained values stay
available for dashboards and automations and expose `is_stale: true`; entity writes are blocked until fresh semantic
data returns. A third consecutive gap expires the grace window.

The current public query provides no completeness, tombstone, or generation signal. The consumer therefore cannot
distinguish cold discovery, partial failure, and native removal from `zones: []` or `dhw: null` alone. Those values use
the same bounded grace instead of asserting immediate removal, and never preserve stale values indefinitely.
Retained values are in memory only and do not survive config-entry reloads or identity generations. Fresh positive
polling restores each observed zone, while a zone subscription restores only the zone named by that event. An omitted
sibling keeps its own grace counter, `is_stale` state, and write block. DHW freshness advances independently from all
zone counters. When grace expires, an existing entity stays registered but unavailable rather than being dynamically
removed. A first positive delayed inventory reloads the config entry once so platform setup creates the entity with
its stable ID.

Subscription notifications preserve the existing periodic full-poll deadline, so frequent updates from one zone
cannot postpone missing-sibling expiry. Entity controls and configured schedule helpers require fresh current
semantic data, a successful coordinator state, and trusted source admission before sending a write.

All zone/DHW semantic entities, including demand, status, valve, overrun, and schedule sensors, expose retained
freshness consistently. Expired targets become unavailable and do not synthesize zero or `off` states.

Physical-device display names remain friendly product labels. The separate technical model includes the public part
number when present, for example `VUW (part: 0012345678; eBUS: BAI00)`. Missing or blank part numbers are omitted;
this metadata does not alter HA device identifiers or entity unique IDs.
Recognized terminal annotations such as `VUW (eBUS: BAI00)` are normalized to include
an available part number once. Malformed annotations and annotations followed by
additional model text are preserved as source text before the canonical suffix.
This display-only edge case remains P3 under
[metadata issue #104](https://github.com/Project-Helianthus/helianthus-ha-integration/issues/104):
the available evidence supplies no grammar for safely removing or rewriting that text.
A future normalization rule needs documented input examples and expected formatting;
friendly names and stable identity helpers remain separate. The supplied issue handoff
also leaves physical HA smoke unverified; offline tests do not establish physical acceptance.

## Clean Reset Required For Zone Model Changes

The direct-attach zone model is intentionally rolled out without a registry migration layer. When adopting this
change on an existing Home Assistant instance, reset only the Helianthus integration:

1. Deploy the updated `helianthus` custom component.
2. Remove the **Helianthus** config entry from Home Assistant.
3. Verify that no `platform=helianthus` devices or entities remain in the HA registry.
4. Re-add the **Helianthus** integration from scratch.

This reset procedure is strictly internal to Helianthus. Other integrations are out of scope for this rollout.

### 4) Config flow and options examples

Config flow fields (fresh manual setup; discovery can prefill these values):

| Form | Field | Presence | Fresh default |
|---|---|---|---|
| `config/user` | `host` | required | `""` |
| `config/user` | `port` | required | `80` |
| `config/user` | `path` | optional | `"/graphql"` |
| `config/user` | `transport` | optional | `"http"` |
| `config/user` | `version` | optional | `""` |

The following values are examples, not defaults:

```yaml
host: "203.0.113.10"
port: 8080
path: "/graphql"
transport: "http"     # http | https
version: "optional"
```

Manual setup verifies `gatewayIdentity.instanceGuid` before the entry is created. Zeroconf rediscovery only rebinding when TXT `instance_guid` and GraphQL `gatewayIdentity.instanceGuid` match.

Options flow fields. Saved options prefill the form; these defaults apply to a fresh
entry. Required fields have defaults; optional fields may be omitted.

| Form | Field | Presence | Fresh default |
|---|---|---|---|
| `options/settings` | `scan_interval` | required | `60` |
| `options/settings` | `use_subscriptions` | required | `true` |
| `options/settings` | `zone_schedule_helpers` | optional | `""` |
| `options/settings` | `dhw_schedule_helper` | optional | `""` |
| `options/settings` | `pv_m2m_enabled` | required | `false` |
| `options/settings` | `pv_m2m_endpoint` | optional | `""` |
| `options/settings` | `pv_m2m_asset_ref` | optional | `""` |
| `options/settings` | `pv_m2m_ca_cert_file` | optional | `""` |
| `options/settings` | `pv_m2m_client_cert_file` | optional | `""` |
| `options/settings` | `pv_m2m_client_key_file` | optional | `""` |
| `options/settings` | `storage_m2m_enabled` | required | `false` |
| `options/settings` | `storage_m2m_endpoint` | optional | `""` |
| `options/settings` | `storage_m2m_asset_ref` | optional | `""` |
| `options/settings` | `storage_m2m_ca_cert_file` | optional | `""` |
| `options/settings` | `storage_m2m_client_cert_file` | optional | `""` |
| `options/settings` | `storage_m2m_client_key_file` | optional | `""` |
| `options/settings` | `evse_m2m_enabled` | required | `false` |
| `options/settings` | `evse_m2m_endpoint` | optional | `""` |
| `options/settings` | `evse_m2m_asset_ref` | optional | `""` |
| `options/settings` | `evse_m2m_ca_cert_file` | optional | `""` |
| `options/settings` | `evse_m2m_client_cert_file` | optional | `""` |
| `options/settings` | `evse_m2m_client_key_file` | optional | `""` |

The M2M descriptor keys `pv_m2m_descriptors`, `storage_m2m_descriptors` and
`evse_m2m_descriptors` are retained internal state, not editable form fields.
Schedule helpers default to empty strings; M2M consumers default to disabled.

eeBUS pairing uses separate action forms, not persisted settings. A `—` means
there is no default:

| Form | Field | Presence | Fresh default |
|---|---|---|---|
| `options/eebus_open_window` | `duration_seconds` | required | `120` |
| `options/eebus_close_window` | `confirm` | required | `false` |
| `options/eebus_discovered` | `observation_id` | required | `—` |
| `options/eebus_compare_observation` | `expected_ski` | required | `—` |
| `options/eebus_connect` | `pin` | optional | `—` |
| `options/eebus_confirm_candidate` | `expected_ski` | required | `—` |
| `options/eebus_cancel_candidate` | `confirm` | required | `false` |
| `options/eebus_trusted` | `partner_id` | required | `—` |
| `options/eebus_untrust` | `confirm` | required | `false` |

Options example (a subset, not a full settings payload):

```yaml
scan_interval: 60
use_subscriptions: true
```

## Offline adversarial consumer harness

Issue #105 adds a deterministic, fixture-only consumer gate for the accepted
`adversarial-runtime-report-v1` contract at
[helianthus-docs](https://github.com/Project-Helianthus/helianthus-docs).
The four gateway inputs are copied byte-for-byte from
[helianthus-gateway](https://github.com/Project-Helianthus/helianthus-gateway).
It is an offline regression gate; it does not contact a gateway, start Home
Assistant, sleep, parse cache bytes, or establish physical acceptance.

Run all pinned fixtures locally:

```bash
python3 scripts/ha_adversarial_harness.py --verify-fixtures
```

From a clean, committed checkout, publish a locally generated HA wrapper for a
single report:

```bash
python3 scripts/ha_adversarial_harness.py \
  --input-gateway-report tests/fixtures/adversarial-runtime/v1/gateway/offline-all-pass.json \
  --output /tmp/helianthus-ha-adversarial-report.json
```

The reader accepts only one regular, non-symlink UTF-8 input no larger than 1 MiB,
rejects duplicate keys, floating/non-finite numbers, unknown shapes, unpinned
provenance, and prior HA wrappers before probing. Its generated v1 wrapper preserves
the gateway evidence verbatim and replaces only producer provenance with the clean
HA commit, source-artifact digest, and exact input SHA-256. After in-memory wrapper
validation, output is created directly at an initially absent destination with a
mode-0600 `O_CREAT|O_EXCL|O_NOFOLLOW` descriptor. The harness performs bounded
writes, `fsync`, and an output-path inode check before it returns success. The path
can be visible before that final success check; existing paths are refused and never
unlinked or overwritten. Only exit 0, followed by the public report validation,
is successful evidence. `fail` and `blocked-infra` remain unchanged and return
nonzero.

The replay checks the canonical 180000 ms windows, 90000/120000 ms recovery limits,
the 60000 ms partition, and 1000 ms timing uncertainty. It exercises HA admission,
two-gap semantic grace/expiry, delayed single reload, and the production entity
availability properties. Fresh trusted inventory is available; degraded admission
and expired/missing inventory are unavailable; retained stale values remain visible
and marked stale but still fail the production write fences. A real HA restart,
adapter reset, partition, or corrupt-cache smoke remains a separately authorized
live procedure.

## Local Smoke-Test Configuration Examples

The operator CLI now runs as `python3 -m scripts.smoke_profile` from the
repository checkout. It replaces `python3 -m custom_components.helianthus.smoke_profile`;
the old invocation has no alias or forwarding module. The installed
`custom_components/helianthus` directory no longer includes the smoke CLI.
Options, exit codes, JSON verdicts, deadlines, response bounds, and dual-topology
checks are unchanged.

Standard smoke check against local gateway:

```bash
python3 -m scripts.smoke_profile \
  --host 203.0.113.10 \
  --port 8080 \
  --path /graphql
```

JSON output mode:

```bash
python3 -m scripts.smoke_profile \
  --url http://203.0.113.10:8080/graphql \
  --json
```

Dual-topology path mode (`ebusd` + adapter-proxy):

```bash
python3 -m scripts.smoke_profile \
  --host 203.0.113.10 \
  --port 8080 \
  --path /graphql \
  --dual-topology \
  --ebusd-host 203.0.113.10 \
  --ebusd-port 8888 \
  --proxy-profile enh \
  --proxy-host 203.0.113.10 \
  --proxy-port 19001
```

Shortcut wrapper:

```bash
./scripts/run-ha-dual-topology-smoke.sh --proxy-profile enh --proxy-port 19001
```

### Startup spotcheck v2 operator procedure

The v2 profile is a two-phase, read-only acceptance procedure. Phase A always
checks connection, schema, inventory, service status and source admission. It
reads the gateway-owned `vaillant_regulator_capability` value (`PRESENT`, `NONE`,
or `UNKNOWN`); it never infers a regulator from BASV/VRC identifiers, names, or
roles. Strict semantic and energy checks run only for `PRESENT`; `NONE` and
`UNKNOWN` record those checks as `SKIPPED`. Phase B samples
`busSummary.status.transportClass` and the full source-selection admission state,
requiring one admitted source to remain trusted for 120 continuous seconds before
the monotonic 300-second deadline. The CLI fixes those acceptance values; shorter
durations are available only to automated tests through the Python function.
The narrowly recognized older-schema fallback for the missing additive regulator
field uses the legacy startup-status query throughout both phases. Any other
Phase B GraphQL/schema failure is a required semantic failure. Phase A accepts
only the published healthy daemon `running` and adapter `ok` states; missing,
offline, failed, or other values cannot certify the run.

Phase B trusts the protocol-neutral canonical source-selection predicate: active
state, `active_probe_passed` outcome, and a valid selected source. It adds the
consumer checks `retryable=false`, no failed source, and a non-boolean integer
source in `0..255`. Transport names and an optional `active_probe` object are
bounded evidence only; neither is an acceptance condition. The artifact records
bounded structured Phase B samples for transport class, source selection, retry,
failed-source, and probe evidence. It retains at most eight samples and eight transitions. Endpoint
user-info, query, and fragment data are removed during artifact serialization;
every endpoint and evidence string is capped at 320 characters. Embedded HTTP(S)
URLs are redacted case-insensitively. Every production Phase A and Phase B
GraphQL request runs the maintained
`urlopen` client in a killable subprocess. This preserves configured proxy and redirect behavior
while the parent applies the per-operation monotonic budget,
terminates and joins a worker that exceeds it, and prevents request work from
outliving the result. The worker rejects ambiguous framing and limits the final
response to 16 KiB of headers and 256 KiB of JSON body. `urlopen` owns proxy
routing, redirects, DNS, connection, TLS, and HTTP response handling; the custom
direct socket parser is not part of this production request path.

Topology endpoint probes separately use a bounded resolver subprocess, then
connect to the returned TCP addresses within the same monotonic timeout. The
same-port endpoint-identity comparison also uses bounded resolution. Literal IP
probe hosts avoid DNS, and every probe socket and resolver worker is closed or
joined before the topology check returns.

The artifact uses this precedence: a transport or deadline failure is
`DEGRADED_TRANSPORT`; a required schema or semantic mismatch is `FAIL_SEMANTIC`;
otherwise `NONE`/`UNKNOWN` is `WARN_NO_REGULATOR`; otherwise it is `OK`.

Run this only in an operator-authorized Home Assistant deployment window, after
recording the deployment revision and choosing a redacted artifact location. It
performs GraphQL reads only; do not provide credentials on the command line or
include endpoint-specific output in public issue/PR text.

```bash
python3 -m scripts.smoke_profile \
  --startup-spotcheck-v2 \
  --url http://203.0.113.10:8080/graphql \
  --json > /tmp/helianthus-startup-spotcheck-v2.json
```

Interpret the captured artifact before any follow-up action: `OK` completes the
software procedure, `DEGRADED_TRANSPORT` requires transport investigation,
`FAIL_SEMANTIC` requires a public API/consumer diagnosis, and
`WARN_NO_REGULATOR` records that strict semantic acceptance was intentionally
skipped. This command does not install, deploy, reload, or write Home Assistant,
the gateway, or any connected device.

Home Assistant inventory verifier:

```bash
python3 scripts/ha_inventory_verifier.py \
  --base-url http://127.0.0.1:8123 \
  --token-env HA_TOKEN \
  --output /tmp/helianthus-ha-inventory.json
```

## Validation Commands

| Area | Command |
|---|---|
| terminology gate (CI parity) | `if git grep -nIwiE 'm[a]ster|s[l]ave'; then echo "Found legacy terminology."; exit 1; fi` |
| all tests (CI parity) | `python3 -m pytest` |
| GraphQL client tests | `python3 -m pytest tests/test_graphql.py` |
| device identity tests | `python3 -m pytest tests/test_device_ids.py` |
| smoke profile tests | `python3 -m pytest tests/test_smoke_profile.py` |
| parity gate tests | `python3 -m pytest tests/test_parity_gate.py` |
| post-parity adoption tests | `python3 -m pytest tests/test_post_parity_adoption_checks.py` |
| gateway parity guardrail check | `python3 scripts/check_gateway_parity_gate.py --artifact tests/fixtures/gateway_parity_artifact_pass.json` |
| guarded post-parity adoption run | `python3 scripts/run_post_parity_adoption_checks.py --artifact tests/fixtures/gateway_parity_artifact_pass.json` |
| HA inventory verifier tests | `python3 -m pytest tests/test_ha_inventory_verifier.py` |
| smoke CLI help | `python3 -m scripts.smoke_profile --help` |
| HA inventory verifier CLI help | `python3 scripts/ha_inventory_verifier.py --help` |
| dual-topology wrapper help | `./scripts/run-ha-dual-topology-smoke.sh --help` |

## Link Map

### Local docs in this repo

- Architecture baseline: [ARCHITECTURE.md](ARCHITECTURE.md)
- MCP-first rollout guardrails: [MCP_FIRST_ROLLOUT_GUARDRAILS.md](MCP_FIRST_ROLLOUT_GUARDRAILS.md)
- Working conventions: [CONVENTIONS.md](CONVENTIONS.md)
- Agent workflow instructions: [AGENTS.md](AGENTS.md)

### Documentation pages

- [adversarial runtime contract](docs/adversarial-runtime-contract.md)
- [dhw bound reprobe](docs/dhw-bound-reprobe.md)
- [entry runtime mapping and lifecycle](docs/entry-runtime-lifecycle.md)
- [freshness availability contract](docs/freshness-availability-contract.md)
- [gateway capability discovery](docs/gateway-capability-discovery.md)
- [legacy sensor shared migration](docs/legacy-sensor-shared-migration.md)
- [offline consumer acceptance boundary](docs/offline-consumer-acceptance-boundary.md)
- [parity artifact metadata](docs/parity-artifact-metadata.md)
- [physical model metadata contract](docs/physical-model-metadata-contract.md)
- [releasing](docs/releasing.md)
- [semantic graph consumer](docs/semantic-graph-consumer.md)
- [semantic migration plan](docs/semantic-migration-plan.md)
- [semantic migration transaction](docs/semantic-migration-transaction.md)
- [semantic snapshot consumer](docs/semantic-snapshot-consumer.md)
- [startup verdict contract](docs/startup-verdict-contract.md)
- [zone dhw lifecycle contract](docs/zone-dhw-lifecycle-contract.md)

Relative link targets are checked offline; remote URL reachability is unverified.

### Related Helianthus repos/docs

- Gateway runtime/API: https://github.com/Project-Helianthus/helianthus-gateway
- Registry layer: https://github.com/Project-Helianthus/helianthus-ebusreg
- eBUS core transport/protocol: https://github.com/Project-Helianthus/helianthus-ebusgo
- Architecture docs: https://github.com/Project-Helianthus/helianthus-docs
- eBUS protocol docs: https://github.com/Project-Helianthus/helianthus-docs-ebus

### Issue workflow conventions

- Use one issue-focused branch per change (example: `issue/60-readme-refresh`).
- Keep PR scope aligned to issue acceptance criteria.
- Include closing keyword in PR body (example: `Fixes #60`).
