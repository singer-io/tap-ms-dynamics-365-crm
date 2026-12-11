# Changelog

## 1.5.0
  * `FULL_TABLE` streams now resume an interrupted load. Eligible streams
    are read ordered by the primary key and save `resume_after` / `resume_order` in state after each completed page. The next run continues with `$filter=<pk> gt <resume_after>`, Ineligible streams, or ones that fail the order check, do a normal full load. [#15](https://github.com/singer-io/tap-ms-dynamics-365-crm/pull/15)

## 1.4.0
  * Sync now lowers the page size for wide entities so a page holds at most `max_fields_per_page` (default 500,000) rows × schema properties. [#17](https://github.com/singer-io/tap-ms-dynamics-365-crm/pull/17)

## 1.3.0
  * Fixed missing formatted-value fields for numeric and EntityName attributes. [#16](https://github.com/singer-io/tap-ms-dynamics-365-crm/pull/16)
  * Discovery now self-heals missing schema fields.
  * `Image`-type columns are now excluded from the schema; most such columns were already excluded via the existing `Edm.Binary` check, so this only affects a narrow set of columns not declared in `$metadata`.

## 1.2.0
  * OData annotation field name suffixes (`@...`) are now added into schema and
    normalized to a lowercase, underscore-separated form. [#14](https://github.com/singer-io/tap-ms-dynamics-365-crm/pull/14)
  * `mscrm.BooleanManagedProperty` attributes are no longer omitted from the
    schema.
  * Discovery now only excludes pure `IsIntersect` junction entities (4 or
    fewer columns) instead of all of them.
  * Discovery now learns each attribute's semantic `AttributeType` and
    requests `Prefer: odata.include-annotations="*"`.
  * Sync requests now automatically halve `odata.maxpagesize` and retry when
    Dataverse returns a `0x8004029b` (SandboxMessageSizeExceeded) error.

## 1.1.1
  * Virtual entities prefixed with `mserp_` are now excluded prior to table probing. [#12](https://github.com/singer-io/tap-ms-dynamics-365-crm/pull/12)

## 1.1.0
  * Discovery now attempts every entity from `EntityDefinitions`/`$metadata` instead of a static `INCLUDED_ENTITIES` allow-list. [#11](https://github.com/singer-io/tap-ms-dynamics-365-crm/pull/11)

## 1.0.1
  * Added `msdynmkt_eventmetadata`, `msdynmkt_eventparametermetadata`, `powerbidatasetapdx`, and `ribbonmetadatatoprocess` to `INCLUDED_ENTITIES`. [#10](https://github.com/singer-io/tap-ms-dynamics-365-crm/pull/10)

## 1.0.0
  * Added new entities to `INCLUDED_ENTITIES` and updated integration test accordingly.[#9](https://github.com/singer-io/tap-ms-dynamics-365-crm/pull/9)
  * `incidentresolution`, `msdyn_bookingalert`, `serviceappointment`, and custom activity entities switch from `FULL_TABLE` to `INCREMENTAL` on re-discovery. Re-discover and full-resync these streams.
  * Primary keys now come from EntityDefinitions' `PrimaryIdAttribute` instead of the `$metadata` XML `Key`
  * Added ~900 entities supported by the Precog connector (Omnichannel, Sales Insights, AI Builder, IoT, Playbooks, Customer Voice, and Dataverse platform/admin tables) to `INCLUDED_ENTITIES`

## 0.0.3
  * Added support for syncing custom entities [#8](https://github.com/singer-io/tap-ms-dynamics-365-crm/pull/8)

## 0.0.2
  * Dependency upgrade
  * Update cci config

## 0.0.1
  * Initial Commit
