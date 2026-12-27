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
  it has. A grouped zone that shares a device with its system or another zone
  gets its own device. The existing zone entities move to it with their registry
  identities and history.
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

### Heating read inventory

Paths in the tables are relative to the native heating view. Native record
keys and resource IDs identify records. They do not carry a heating value.

#### Graph-only quantities

The native heating view has no field for these quantities. The graph provides
the status, while the driver still provides the current error code and service
details.

| Graph element | Native field name excluded | Distinction |
| --- | --- | --- |
| `thermal.status.fault` | `fault` | Thermal system aggregate; it belongs to the system device. |
| `thermal.status.heat_generator_fault` | `heat_generator_fault` | The generator's own `present` or `clear` state. The fact's `thermal.dimension.heat_generator` subject must name the same heat generator as `boiler_status.resource_id` to share the native boiler device. A controller fault only contributes to the system aggregate. |
| `thermal.overrun.party` | `party` | A system or zone overrun described by the graph. |

#### Resource-bound conditional quantities

The listed native fields remain selected for installations without a matching
fact. Once a fact is present, admission decides the presented value. A stale
or refused fact is unavailable. A partial cut keeps the last known join for
an omitted resource so its native value does not replace a known graph fact.

The hot-water setpoint mapping is Proven for its declared controller families
and bound hot-water resources. The room temperature, humidity, hot-water
temperature and circuit flow temperature mappings are Hypothesis in the
declared families. These grades describe the mapping. The integration uses
the qualification and freshness of the served fact to decide availability.

| Native selection | Graph element | Missing coverage |
| --- | --- | --- |
| `zones.state.zone_room_temperature` | `thermal.measurement.air_temperature` | Qualified room readings on every controller family and on controllerless paths. |
| `zones.state.zone_room_humidity` | `thermal.measurement.humidity` | Qualified humidity on every family serving native zone humidity. |
| `zones.config.operating_mode` | `thermal.mode.zone` | Manual mode has no graph symbol. |
| `zones.config.quick_veto` | `thermal.hold.state` | A hold fact on every zone that reports quick veto. |
| `zones.config.zone_room_temperature_setpoint_at_quick_veto` | `thermal.hold.setpoint` | A hold setpoint on every native quick-veto zone. |
| `zones.config.zone_quick_veto_time` | `thermal.hold.duration` | A hold duration on every native quick-veto zone. |
| `dhw.config.dhw_temperature_setpoint` | `thermal.setpoint.dhw_temperature_setpoint` | The known family mappings require a bound hot-water resource. |
| `dhw.state.dhw_temperature` | `thermal.measurement.dhw_temperature` | Equivalent qualified temperature on every bound and unbound hot-water function. |
| `dhw.config.dhw_operating_mode` | `thermal.mode.dhw` | Equivalent qualified mode on every bound and unbound hot-water function. |
| `dhw.state.overrun_active` | `thermal.overrun.one_time_dhw` | A joined system-level overrun fact on every path that serves the native hot-water state. |
| `circuits.state.circuit_flow_temperature` | `thermal.measurement.circuit_flow_temperature` | Qualified circuit temperature for every managing-device path. |
| `system.state.outdoor_temperature` | `thermal.measurement.outdoor_air_temperature` | A bound system fact for every outdoor sensor source. |
| `system.state.flow_temperature` | `thermal.measurement.system_flow_temperature` | A bound system fact for every system flow source. |
| `system.state.maintenance_active` | `thermal.status.maintenance` | A maintenance fact on every system serving the native flag. |
| `boiler_status.config.maximum_heating_flow_temperature_setpoint` | `thermal.limit.heat_generator_heating_flow_temperature_maximum` | A bound generator heating limit on every boiler that serves it. |
| `boiler_status.config.maximum_dhw_flow_temperature_setpoint` | `thermal.limit.heat_generator_dhw_charging_flow_temperature_maximum` | A bound generator hot-water limit on every boiler that serves it. |
| `schedules.programs.days.slots.end_hour`, `schedules.programs.days.slots.end_minute`, `schedules.programs.days.slots.start_hour`, `schedules.programs.days.slots.start_minute`, `schedules.programs.days.slots.temperature_c`, `schedules.programs.days.weekday` | `thermal.program.entry_days` / `thermal.program.entry_start` / `thermal.program.entry_end` / `thermal.program.entry_heating_setpoint` | Cooling, circulation and silent programs, hot-water period temperature, and weekly programs without graph period facts. |

#### Quantities and metadata served by the native view

| Native selection | Missing graph element or coverage |
| --- | --- |
| `boiler_status.config.central_heating_pump_mode`, `boiler_status.config.dhw_partial_load_power`, `boiler_status.config.heating_partial_load_power`, `boiler_status.config.installer_phone_number`, `boiler_status.config.service_time_remaining` | The graph has no equivalent native boiler partial-load, pump mode or installer and service details. |
| `boiler_status.diagnostics.central_heating_operating_time`, `boiler_status.diagnostics.central_heating_start_count`, `boiler_status.diagnostics.dhw_operating_time`, `boiler_status.diagnostics.dhw_start_count`, `boiler_status.diagnostics.fan_operating_time`, `boiler_status.diagnostics.fire_control_deactivation_count`, `boiler_status.diagnostics.heating_status_raw`, `boiler_status.diagnostics.pump_operating_time`, `boiler_status.diagnostics.temperature_limiter_deactivation_count` | The graph has no equivalent native boiler status or lifetime counters. |
| `boiler_status.resource_id`, `circuits.index`, `circuits.resource_id`, `cylinders.index`, `cylinders.resource_id`, `dhw.resource_id`, `schedules.programs.hc`, `schedules.programs.zone`, `system.resource_id`, `zones.id`, `zones.name`, `zones.resource_id` | The native key, label or explicit resource join is required. |
| `boiler_status.state.central_heating_pump_active`, `boiler_status.state.circulation_pump_active`, `boiler_status.state.diverter_valve_position`, `boiler_status.state.external_pump_active`, `boiler_status.state.fan_speed`, `boiler_status.state.flame_active`, `boiler_status.state.flame_ionization_current`, `boiler_status.state.gas_valve_active`, `boiler_status.state.modulation_setpoint`, `boiler_status.state.storage_loading_pump_level` | Same-installation coverage of native burner, fan, pump or valve state is unproven. |
| `boiler_status.state.flow_temperature` | The graph requires a generator binding. The native boiler can report flow without one. |
| `boiler_status.state.return_temperature_c` | Bound return-temperature coverage across native boilers is unproven. |
| `circuits.circuit_type`, `circuits.config.circuit_cooling_enabled`, `circuits.config.circuit_flow_temperature_setpoint_minimum`, `circuits.config.circuit_heating_curve_factor`, `circuits.config.circuit_room_temperature_influence_mode`, `circuits.config.heating_circuit_flow_temperature_setpoint_maximum`, `circuits.config.heating_circuit_outdoor_temperature_limit_maximum`, `circuits.has_mixer` | Equivalent native circuit type, limits and settings across the managing-device paths are unproven. |
| `circuits.managing_device.address`, `circuits.managing_device.device_id`, `circuits.managing_device.role` | The graph does not supply the native managing-device identity for this record. |
| `circuits.state.calc_flow_temp_c`, `circuits.state.circuit_dew_point_temperature`, `circuits.state.circuit_flow_temperature_setpoint`, `circuits.state.circuit_mixer_position`, `circuits.state.circuit_pump_operating_time_total`, `circuits.state.circuit_pump_start_count_total`, `circuits.state.circuit_pump_unknown_8`, `circuits.state.circuit_room_humidity`, `circuits.state.circuit_state` | Equivalent qualified state, mixer, flow target, humidity, dew point or pump counters across native circuit paths are unproven. |
| `cylinders.charge_hysteresis_c`, `cylinders.charge_offset_c`, `cylinders.max_setpoint_c`, `cylinders.temperature_c` | A store fact does not establish coverage of this cylinder record or its charging settings. |
| `dhw.config.dhw_holiday_end_date`, `dhw.config.dhw_holiday_start_date`, `zones.config.zone_holiday_end_clock_time`, `zones.config.zone_holiday_end_date`, `zones.config.zone_holiday_start_clock_time`, `zones.config.zone_holiday_start_date`, `zones.config.zone_room_temperature_setpoint_at_holiday` | The graph has no equivalent holiday date, time or target. |
| `dhw.config.operation_mode_changeable`, `dhw.config.preset`, `dhw.state.dhw_special_function_mode` | The graph has no equivalent hot-water changeability, preset or special-function metadata. |
| `dhw.state.heating_demand_pct` | Equivalent demand for the joined hot-water function is unproven. |
| `fm5_semantic_mode` | The graph has no FM5 interpretation state. |
| `radio_devices.device_class_address`, `radio_devices.device_connected`, `radio_devices.device_model`, `radio_devices.device_paired`, `radio_devices.firmware_version`, `radio_devices.group`, `radio_devices.hardware_identifier`, `radio_devices.instance`, `radio_devices.reception_strength`, `radio_devices.remote_control_address`, `radio_devices.room_humidity_pct`, `radio_devices.room_temperature_c`, `radio_devices.slot_mode`, `radio_devices.zone_assignment` | A graph sensor or zone has no join to this radio slot or its assignment and reception metadata. |
| `schedules.programs.config.has_temperature`, `schedules.programs.config.max_slots`, `schedules.programs.config.max_temp_c`, `schedules.programs.config.min_duration`, `schedules.programs.config.min_temp_c`, `schedules.programs.config.temp_slots`, `schedules.programs.config.time_resolution`, `schedules.programs.slots_used` | The graph does not describe the native slot count, limits and schedule capabilities for every program. |
| `solar.collector_temperature_c`, `solar.current_yield`, `solar.function_mode`, `solar.pump_active`, `solar.pump_hours`, `solar.return_temperature_c`, `solar.solar_enabled` | Solar facts do not establish qualified coverage of this native solar record. |
| `system.config.adaptive_heating_curve_enabled`, `system.config.dhw_flow_temperature_setpoint_maximum`, `system.config.dhw_outdoor_bivalence_temperature_limit`, `system.config.dhw_outdoor_bivalence_temperature_limit_bound.max_c`, `system.config.dhw_outdoor_bivalence_temperature_limit_bound.min_c`, `system.config.dhw_outdoor_bivalence_temperature_limit_bound.source`, `system.config.heating_flow_temperature_setpoint_maximum_at_heat_pump_fault`, `system.config.heating_outdoor_bivalence_temperature_limit`, `system.config.installer_access_code`, `system.config.installer_name`, `system.config.installer_phone_number`, `system.config.maintenance_date`, `system.config.room_humidity_limit_maximum`, `system.gateway_brand`, `system.gateway_vendor`, `system.properties.functional_module_configuration_code`, `system.properties.hydraulic_scheme_code` | The graph has no equivalent native system configuration, installer properties or gateway labels. |
| `system.state.dhw_cylinder_bottom_temperature`, `system.state.dhw_cylinder_top_temperature` | A graph store sensor does not identify this system record's cylinder sensor. |
| `system.state.outdoor_temperature_daily_average` | Qualified average outdoor temperature across native families is unproven. |
| `system.state.water_pressure` | System pressure requires a bound system; equivalent coverage of native replies is unproven. |
| `zones.config.allowed_modes`, `zones.config.associated_circuit`, `zones.config.circuit_type`, `zones.config.operation_mode_changeable`, `zones.config.room_temperature_zone_mapping`, `zones.config.source_label`, `zones.state.zone_special_function_mode` | The graph has no equivalent native zone setting, wiring or special-function metadata. |
| `zones.config.preset` | Graph zone mode and hold state do not encode all native presets. |
| `zones.config.quick_veto_expiry` | The graph gives the hold duration without the expiry. |
| `zones.config.target_temp_c` | The graph declares the manual setting. The thermostat needs the effective setting. |
| `zones.state.heating_demand_pct` | Equivalent demand and scaling for the joined zone are unproven. |
| `zones.state.hvac_action` | Equivalent qualified action for every native zone mode is unproven. |
| `zones.state.zone_valve_position` | No relation joins the valve's terminal unit to this zone. |

The boiler's current error code, fault history and service history (B503) stay
in the driver. The graph has no equivalent code or shared history reads.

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
