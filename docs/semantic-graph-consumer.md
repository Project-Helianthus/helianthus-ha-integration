# Semantic graph consumer

The integration finds every promoted resource by itself. It reads the
gateway's resource graph, creates one Home Assistant device per equipment
resource, and creates one sensor per promoted element that a lens carries. No option selects
assets. The typed detail read is described in the
[semantic snapshot consumer](semantic-snapshot-consumer.md). The API contract
is in the [Helianthus docs](https://github.com/Project-Helianthus/helianthus-docs/tree/main/api).

## Reads of one update

| Read | GraphQL root | Use |
| --- | --- | --- |
| Resource listing | `semantic_resources` | Every page of one cut. Gives the resources, the member assets and the assets the cut does not include, each with its reason. |
| Element catalog | `semantic_element_catalog` | Read again only when the listing names another catalog digest. Gives the elements, resource kinds and lenses. |
| Equipment composition | `semantic_lens` with `lens.equipment_composition` | Gives the devices and the parent of each device. |
| Other lenses | `semantic_lens`, once for each lens of the catalog | Together with the composition, gives the facts that a lens admits. A lens carries only the facts of its own planes. |
| Asset detail | `semantic_snapshot` | The facts of the member assets, at most 32 assets in one request. |
| Native resource names | `ebusreg_view_ebusreg_query` | Only when the listing has a heating resource. Gives the `resource_id` of each native zone, circuit, cylinder, hot-water, system and boiler record; see [Heating](#heating). |

The listing, the catalog and the lenses of one read must name the same cut and
the same catalog digest. If they do not match, the update fails: the previous
state stays, and the entities are unavailable until the next successful update.

The detail of an asset must have the snapshot ID that the listing gives for
that asset. An asset that publishes during the read has another snapshot ID.
This does not fail the update:

- All other assets are admitted normally.
- For the assets that advanced, the integration repeats the listing, the lenses
  and the detail once in the same update.
- An asset that advances again, or whose second read fails, keeps the last cut
  admitted for it, with the readings and times of that cut, until the next
  update. The detail and the lens facts of an asset always come from one cut.
- A kept reading becomes unavailable when it is older than its own retention,
  `retain_for_ns`. Its age is its age in the kept cut plus the time since that
  cut was read.
- An asset that has no earlier cut, as on the first setup, is left out. The
  other assets load, and this asset gets its entities when it settles.

A resource that appears in a later cut gets its entities at that update,
without an option change and without a reload.

The decoders are strict. An unknown member, a wrong type, a duplicate ID or a
broken reference fails the document with an error that names the member. This
includes the members that the integration does not use. A lens that repeats a
fact, or that carries a fact without its subject resource, also fails. One malformed reading is
the exception; see [Admission](#admission). A lens
result without resources is valid. When the recorded schema omits one of the
four roots, the consumer is unsupported for this connection. It logs one
warning and stops polling.

An asset that the cut does not include has unavailable entities. Their
`unavailable_reason` attribute gives the reason from the listing or from the
detail read.

## Devices

One equipment resource is one device. The device identifier contains the config
entry ID and the resource ID. The model comes from the resource kind.

- A component, such as a phase, has no device. Its entities belong to the
  device of its equipment, and their names contain the slot of the component.
- `via_device` is the equipment that contains this equipment in the
  equipment-composition lens. Only a qualified, coherent `contains` relation
  counts. Equipment without exactly one such parent has no `via_device`.
- When a later update gives a device a parent or another parent, the device
  registry gets the new parent and the existing entities report it, without a
  reload.
- Equipment without a reading is still registered, so that its children can
  refer to it.
- A component whose equipment is not in the lens result gets no entity.

The PV and storage M2M entities use the same device identifiers. When the graph
serves the element of such an entity, the entity belongs to the device that the
equipment composition gives. An entity that Home Assistant added earlier moves
to that device in the entity registry. The EVSE M2M
entities keep the device of their configured asset.

Each M2M consumer accepts one reply form. The photovoltaic reply requests the
fourteen `projection.gateway.pv.*` items, with the outcomes `exact`,
`transformed` and `withheld`. The battery reply requests element IDs, with the
same three outcomes; only the operating state can be withheld. The charger reply
requests element IDs, all `exact`. No reply holds a selection. A consumer shows
only its own facts; the other elements of the reply have shared sensors.

## Entity identity

The unique ID contains, in this order: the config entry ID, the resource ID,
the element ID, and each qualifier ID with its typed value. The qualifiers are
sorted by ID. Each part is percent-escaped, and the parts are joined with `|`.

The pack version, the observing asset, the source, the value and the display
name are not part of the identity. Two sources that report the same element of
the same resource share one entity. A new pack version keeps the entity. A
replaced resource has a new resource ID and gets new entities.

The PV and storage M2M consumers use the same identity, so an element has one
entity even when both paths find it. When the M2M consumer has a descriptor of
the element, that consumer decides the value, the unit, the device class and
the state class. Otherwise the graph decides them. The graph decides the
admission and the device in both cases; see [Admission](#admission). If the graph created the
entity first, the entity changes to the M2M reading when the descriptor
appears. The order of discovery and a restart do not change the result.

The integration does not change old registry entries. An entity that an earlier
release created under another unique ID stays in the registry as unavailable
until it is removed or migrated outside the integration.

## Units and classes

The wire uses SI units. The element catalog gives the kind, unit, bounds and
symbols of an element when it publishes field declarations. Otherwise the
integration uses its static row of the element. When there is no static row
either, the catalog entry gives the kind and the symbols, and the first reading
gives the unit. `ha_class_map.py` contains only the display unit, device class
and state class of Home Assistant, and which heating values are ordinary.

A promoted element without a row in that table still gets a sensor, without a
device class or state class. Its wire unit decides the display unit, so a new
element with a unit of this table is converted too. A unit that is not in this
table is shown as it is on the wire.

| Wire | Display | Conversion |
| --- | --- | --- |
| Joule | kWh, or Wh for the PV M2M energy sensor | Divide by 3,600,000 or by 3,600 |
| Kelvin, for a temperature | °C | Subtract 273.15 |
| Kelvin, for a temperature difference | °C | None |
| Ratio | %, or no unit for a power factor with a row in the table | Multiply by 100, or none for that power factor |
| Pascal | bar | Divide by 100,000 |
| Cubic metre per second | L/min | Multiply by 60,000 |
| Reciprocal second | rpm | Multiply by 60 |
| Ampere, volt, watt, hertz, ampere-hour | The same unit | None |

The catalog gives kelvin for temperatures and for temperature differences. An
element is a difference when its ID ends in `_step`, `_offset`, `_delta`,
`_deadband` or `_amount`. A difference is shown in °C without the temperature
device class, so it is never treated as a temperature.

### Heating classes

A heating value that has no earlier entity gets these classes on its shared
sensor:

| Heating value | Unit | Device class | State class |
| --- | --- | --- | --- |
| Temperature reading | °C | `temperature` | `measurement` |
| Temperature setpoint, limit, rating, program or preset | °C | `temperature` | none, except a setpoint that no operation takes: `measurement` |
| Relative humidity | % | `humidity` | `measurement` |
| Other level or demand reading | % | none | `measurement` |
| Pressure reading | bar | `pressure` | `measurement` |
| Volume flow reading | L/min | `volume_flow_rate` | `measurement` |
| Power reading | W | `power` | `measurement` |
| Energy counter | kWh | `energy` | `total` |
| Pump running time | s | `duration` | `total` |

Pump and compressor speeds and air concentrations have `measurement` without a
device class. A power, pressure or volume flow rating, a store volume and a
configured duration have their device class without a state class. `tests/test_ha_class_map.py` lists every `thermal.*` element with
its unit and classes, or the reason why it has none.

A class applies only while the wire unit of the element gives that display
unit. As for every element, the argument of an operation has no state class, so
it has no long-term statistics. The classes are for sensors only. A control of
[Settings of shared devices](#settings-of-shared-devices) keeps its unit
without a heating class.

### Visibility

Every shared sensor is created enabled. The integration never disables one. It
creates these sensors hidden:

- Diagnostic: the catalog puts the element on the diagnostic plane.
- Advanced: the element has no row in `ha_class_map.py` and is not an ordinary
  heating value. Ordinary heating values are the readings, levels, demands,
  modes and states of daily use; limits, ratings, programs, presets,
  configuration values and temperature differences are advanced.
- Sparse: the element has no admitted reading when its sensor is created.

All other shared sensors are visible. Home Assistant uses this default only
when it registers the entity, so a later change by a person stays. The PV,
storage and EVSE M2M entities are visible.

A diagnostic element of every device family also has the diagnostic entity
category, so it is in the diagnostic section of its device. So do the
maintenance and overrun facts. A shared sensor that follows a PV or storage M2M
reading takes the category of that consumer, which has none.

### Declared losses

- A conversion result with no finite decimal form is rounded to 12 decimal
  places, half to even. All other results are exact.
- A time value is shown in microseconds. The wire value has nanoseconds.
- A list of symbols is shown as one text, joined with commas.
- A boolean value is shown as `true` or `false` in a sensor.
- A value of kind `records` has no entity. The typed detail read cannot select
  its members.
- Conflicting candidates are not shown. The entity is unavailable.
- Energy counters use the state class `total`, because the contract does not
  guarantee that a counter continues after a reset. The PV M2M energy sensor
  keeps `total_increasing` and Wh, as before.

## Admission

A shared entity shows a value only when a lens of the cut carries the fact
fresh, available and without conflict. The detail read alone never admits a
value. In the detail read, the fact must have one candidate and no conflict,
and the candidate is promoted, valid, fresh and available, and its
qualification is `qualified` or `candidate`. Its
source binding must be current. A shared entity takes its value only from the
home asset that the listing gives for its resource. When that source loses its
value, the entity becomes unavailable. It does not show the value of another
source. A stale PV or storage M2M reading also makes its entity unavailable.

An element gets its entity when a lens carries it and a source promotes it. A
first reading that is stale, conflicting or malformed gives an unavailable
entity, not a missing one. An element whose unit is not in the catalog or in a
static row waits for the first reading that names the unit.

A PV or storage M2M entity is also unavailable when a lens of the newest cut
carries its fact and the rules above refuse the reading, or when the cut does
not include the asset. When the graph read fails, or when no lens carries the
fact, the graph decides nothing and the M2M reading alone counts.

One invalid reading makes only its own entity unavailable. This includes a
reading with a missing or malformed member. The log names the element and the
reason once, and the entity recovers with the next valid reading. An element
whose first reading has a malformed quality gets its entity later, because the
quality tells whether the element is promoted. A malformed
candidate ID, key or revision still fails the document, because the reading
cannot be joined to its fact.

## Heating

A native eBUS record names its graph resource in its own `resource_id` member.
This member is the only join. The integration never derives a resource, a parent
or a join from a zone number, a slot, a group or a list position.

### Heating devices

- The device of a native record keeps its identifiers, name and model, and gains
  the identifier of the resource. The system record also joins the controller
  that the anchor of its thermal system names.
- When an earlier release registered a separate device for that resource, its
  entities and child devices move to the native device, and the separate device
  is removed. No entity is removed.
- The parent of a heating device is the thermal system that groups its resource
  in `lens.installation_hierarchy`. A resource that no system or more than one
  system groups gets no parent from the graph, and its device keeps the parent
  it has.
- A heating resource without a native record has a device of its own.

### Values

These entities keep their unique ID, unit, device class and state class. They
show the fact of the joined resource when the graph has one:

| Entity | Fact |
| --- | --- |
| Zone thermostat, room temperature | `thermal.measurement.air_temperature` |
| Zone thermostat, room humidity | `thermal.measurement.humidity` |
| Zone thermostat, HVAC mode (off, auto) | `thermal.mode.zone` |
| Zone thermostat, quick veto preset and `quick_veto` | `thermal.hold.state` |
| Zone thermostat, `quick_veto_setpoint_c` | `thermal.hold.setpoint` |
| Zone thermostat, `quick_veto_duration_h` | `thermal.hold.duration` |
| Hot water, target temperature | `thermal.setpoint.dhw_temperature_setpoint` |
| Circuit flow temperature | `thermal.measurement.circuit_flow_temperature` |
| Outdoor temperature | `thermal.measurement.outdoor_air_temperature` |
| System flow temperature | `thermal.measurement.system_flow_temperature` |
| Hot water, temperature | `thermal.measurement.dhw_temperature` |
| Hot water, operation mode | `thermal.mode.dhw` |
| Maintenance | `thermal.status.maintenance` |
| Hot-water overrun | `thermal.overrun.one_time_dhw` |
| Boiler flow maximum for heating and for hot water | `thermal.limit.heat_generator_heating_flow_temperature_maximum`, `thermal.limit.heat_generator_dhw_charging_flow_temperature_maximum` |

A fact that the rules of [Admission](#admission) refuse makes only its own
entity unavailable; the driver value does not replace it. A refused humidity
leaves the thermostat available without a humidity. A quantity without a fact,
and a record without a `resource_id`, keep the driver value.

The quick veto facts do not decide the availability of the thermostat. A refused
`thermal.hold.setpoint` or `thermal.hold.duration` leaves its attribute out. A
refused `thermal.hold.state` leaves out `quick_veto`; when the driver reports a
quick veto, the thermostat then has no preset, and a setting still goes where
the driver says the zone is.

The graph has no word for the manual zone mode. Without a zone mode fact, or
with a graph mode that the thermostat does not have, the thermostat shows the
driver mode. When the graph reports that no quick veto runs and the driver still
reports one, the preset is `manual` in the heat mode and `schedule` otherwise.

A fact that an existing entity shows gets no shared sensor. The other
maintenance and overrun facts are diagnostic entities. A source can withdraw an
overrun fact when the overrun ends; its entity is then unavailable.

### Weekly programs

The calendar of a zone or of hot water shows the program of its joined resource
when the graph states periods of that program. The time program is `heating` or
`dhw`. A period is the facts `thermal.program.entry_days`, `entry_start` and
`entry_end` (seconds from midnight) and, when stated,
`entry_heating_setpoint`, grouped by `thermal.dimension.program_entry` and
`thermal.dimension.time_program`. A period gives one event on each of its
weekdays. An `entry_days` value that is not a weekday gives no event.

- Without period facts of a program, the calendar reads the native schedule
  reply. This includes the cooling, circulation and silent calendars.
- A period fact that [Admission](#admission) refuses, or a period without days,
  start or end, makes only that calendar unavailable. The native reply does not
  replace it. A calendar whose program neither source states is unavailable.
- A period without a temperature fact takes the temperature of the native period
  with the same weekday, start and end. This is how a hot-water period keeps its
  temperature: the graph has none.
- Every other resource with a weekly program gets its own calendar on the device
  of the resource, when the program appears. No option and no reload is needed.
  Its unique ID contains the config entry ID, the resource ID,
  `thermal.program` and the time program. Such a calendar has no events when the
  resource states only `thermal.program.maximum_entries_per_day`; it is
  unavailable when the resource states neither.
- A resource that the native zone or hot-water record names keeps the unique ID
  and device of that record's calendar, also when the native reply lacks the
  program. While the native resource names are not known, the graph adds no
  calendar.
- The period facts get no shared sensor.

The integration has no action that writes a time program. The driver methods
`set_zone_time_program` and `set_dhw_time_program` write it; the calendar shows
what the driver read back and published.

### Settings

Every setting of the thermostat, the water heater and the other heating entities
uses one of these paths. A shared operation is used when the joined resource has
its capability; otherwise the driver method is used.

| Setting | Path |
| --- | --- |
| Zone temperature outside quick veto (the manual setpoint) | `thermal.operation.set_temperature` |
| Zone temperature during quick veto | `thermal.operation.set_hold`: state `on` and the setpoint |
| Zone mode off or auto: HVAC mode `off` or `auto`, preset `schedule` | `thermal.operation.set_zone_mode` |
| Zone mode manual: preset `manual`, HVAC mode `heat`, `cool` or `heat_cool` | Driver method; the graph has no word for this mode |
| Start of a quick veto: preset `quickveto` | `thermal.operation.set_hold`: state `on`, the setpoint and, for a zone with a duration fact, the duration |
| End of a quick veto: preset `schedule` or `manual` during a quick veto | `thermal.operation.set_hold`: state `off`, after the zone mode. Without the capability, the zone mode write alone, as before |
| Holiday: preset `away`, and its cancellation by preset `schedule` or `manual` | Driver method; there is no shared operation |
| Hot-water operation mode | `thermal.operation.set_dhw_mode` |
| Hot-water target temperature | `thermal.operation.set_dhw_temperature` |
| Boiler flow maximum for heating | `thermal.operation.set_heat_generator_heating_flow_temperature_maximum` |
| Boiler flow maximum for hot water, partial load powers, installer texts and menu code | Driver method |
| Circuit numbers, room temperature control and cooling switch | Driver method |
| System numbers, maintenance date and installer texts | Driver method |
| Schedule helpers that switch a zone or hot water to the auto mode | Driver method |
| Cylinder numbers and solar switches | Read-only; no write |

The integration reads the snapshot of the asset just before it sends a setting.
When the joined resource has the capability in that snapshot, it sends one
`semantic_operation` with the revisions of the snapshot. When it does not, the
integration uses the driver method. The driver method is never used after an
operation was sent.

- A revision conflict before dispatch causes one new read and one new request.
- `protocol_ack` and `readback_confirmed` complete the action.
- A refusal, a failure, a timeout, or a result that confirms nothing is
  reported as an error of the action, and nothing more is sent.
- One action can change two settings: a holiday cancellation or a zone mode, and
  then the end of a quick veto. The driver writes come first. The end of the
  quick veto is sent only after the zone mode succeeded.

### Quantities that stay native

- The cooling, circulation and silent programs, and the temperature of a
  hot-water period; see [Weekly programs](#weekly-programs).
- Error and service history (B503).
- The zone setpoint. The graph has the manual zone setpoint, not the effective
  one that the thermostat shows.
- The holiday, the manual zone mode and the end time of a quick veto.
- The zone valve position. Its fact belongs to a terminal unit, and no published
  relation or `resource_id` joins that resource to the zone record.
- Every quantity without a semantic fact.

### Gateway and adapter values

These values stay native because the graph has no element for them:

| Value | Read by |
| --- | --- |
| Daemon status: status, firmware version, updates available, initiator address, admission and source selection | `coordinator_status.py` |
| Adapter status: status, firmware version, updates available | `coordinator_status.py` |
| Adapter hardware: temperature, supply voltage, minimum and maximum eBUS voltage, restart count, reset cause, Wi-Fi signal | `coordinator_adapter_info.py` |
| Current boiler error | `vaillant_b503.py` |

The `equipment.*` elements of the catalog describe equipment resources of the
graph. No published fact or relation joins one of them to these values.

## Settings of shared devices

Each capability of a snapshot that allows a catalog operation gets one control
on the device that the shared sensors of its resource use. The catalog entry of
the operation gives the argument, and the argument gives the control:

| Argument | Control |
| --- | --- |
| Quantity with a unit | Number |
| Symbol with declared symbols | Select |
| Boolean | Switch |

- The control is created enabled, under the unique ID of the resource and the
  operation. Without a reported value it is created hidden.
- The control shows the value that the device reports for the argument element,
  and never the requested value. A value that the rules of
  [Admission](#admission) refuse shows as unknown; the control can still be used.
- The control is unavailable while the resource does not have the capability,
  or its availability is not `available` or `degraded`.
- A change sends one `semantic_operation`, as [Settings](#settings) describes.
  A resource without the capability has no other write path.
- A setting that an existing heating entity offers gets no second control. The
  quick veto is the exception: a zone with that capability also has a select for
  `thermal.hold.state`.
- A quantity is shown in the unit of [Units and classes](#units-and-classes)
  and sent in the wire unit.
- Only the argument of the operation is sent. A device that needs a further
  parameter of the operation refuses the request, and the action reports it.

### Limits

For each bound, the first source that states it counts:

1. The `bounds` of the driver method with the name of the operation, in the
   driver namespace (`tree_list`). No published member joins a method to a
   resource, so a bound counts only while every instance that serves the method
   states the same bounds, in the unit of the argument.
2. The bounds that the catalog declares for the argument.

The allocated charger current also has the installed maximum,
`evse.limit.configured_current` of the connector or of what contains it, when
that is lower. Where no source states a bound, the number has none on that
side, and the device decides.

### Release

A catalog operation can name the argument value that ends a limit. Such a limit
has a switch beside its number. Off sends the release value. On sends the
reported limit again; without a reported value, set the number. No published
fact states whether a limit is in force: the switch is on while the device
reports a limit value, and unknown otherwise.

## Actions

Four actions return the served graph records. They write nothing and return a
response only. Each one needs `config_entry_id`.

| Action | Required fields | Optional fields |
| --- | --- | --- |
| `helianthus.list_resources` | – | `kind`, `plane`, `cut_id`, `page_token` |
| `helianthus.traverse` | `entry`, `direction`, `depth` | `lens`, `planes`, `definitions`, `cut_id`, `page_token` |
| `helianthus.get_lens` | `lens`, `entry`, `direction`, `depth` | `cut_id`, `page_token` |
| `helianthus.get_element_catalog` | – | – |

Each call reads one page. To read the next page, give the `cut_id` and the page
token of the reply. This example reads the equipment composition:

```yaml
action: helianthus.get_lens
data:
  config_entry_id: "0123456789abcdef"
  lens: lens.equipment_composition
  entry:
    kind: lens_roots
  direction: both
  depth: 8
response_variable: composition
```

The response is the served record without a change. A refused read returns
`{"error": {"code": "..."}}` instead:

| Code | Meaning |
| --- | --- |
| A gateway code | The gateway refused the read with this code. |
| `INVALID_REPLY` | The reply did not pass the strict decoder. |
| `UNAVAILABLE` | The gateway did not answer, or gave no code. |

An entry that is not loaded raises a validation error.

## Diagnostics download

The `semantic_graph` section contains the newest cut ID, its completeness, the
assets that it does not include with their reasons, the catalog digest, and the
number of resources that each served lens reaches in that cut. It lists the relay
relations of `lens.communication` as `relays` only when the reply contains them.
A lens read that
fails shows its error code. An entry without a cut shows `no cut`.

## Current limits

- Thermal and EVSE resources get entities when the gateway serves their graph.
- A reply accounts for at most 32 facts of one element for one asset, and a
  reply with more is refused. Weekly programs have one fact of an element for
  each period. What the gateway serves for longer programs is Unknown.
- Heating entities use the graph only as [Heating](#heating) describes. An
  installation without a published heating resource keeps its driver values,
  settings and devices.
- The behavior with a physical installation is Unknown. The tests use recorded
  replies of the gateway and synthetic data.
