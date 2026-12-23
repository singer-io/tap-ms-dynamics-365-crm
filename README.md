# tap-ms-dynamics-365-crm

This is a [Singer](https://singer.io) tap that produces JSON-formatted data
following the [Singer
spec](https://github.com/singer-io/getting-started/blob/master/docs/SPEC.md).

This tap:

- Pulls raw data from the [ms-dynamics-365-crm API].
- Extracts the following resources:
- Outputs the schema for each resource
- Incrementally pulls data based on the input state


## Streams

Streams are **dynamically discovered** at runtime by querying the MS Dynamics 365 `EntityDefinitions` and `$metadata` endpoints. The set of available streams depends on which modules and entities are enabled in your MS Dynamics 365 organisation.

The tap covers three module categories. Each entity maps to one Singer stream, named after its OData `LogicalName`:

| Module | MS Dynamics 365 Docs |
|---|---|
| **Sales** | [Sales entities reference](https://learn.microsoft.com/en-us/dynamics365/sales/developer/entities/entities-overview) |
| **Field Service** | [Field Service entities reference](https://learn.microsoft.com/en-us/dynamics365/field-service/developer/reference/entities/entities-overview) |
| **Customer Service** | [Customer Service entities reference](https://learn.microsoft.com/en-us/dynamics365/customer-service/developer/reference/entities/entities-overview) |

**Replication strategy** is also determined dynamically:
- Streams with a `modifiedon` field → `INCREMENTAL` (bookmarked on `modifiedon`)
- Streams without `modifiedon` → `FULL_TABLE`


## Resuming an interrupted FULL_TABLE load

A `FULL_TABLE` stream has no bookmark, so a failure part-way through used to
mean the next run started from the beginning. Eligible streams now save a
resume position while they run.

**How it works**

- The entity is read with `$orderby=<primary key> asc`.
- After each completed page that is followed by another page, the tap emits a
  `STATE` message containing the primary key of the page's last record:

  ```json
  {"bookmarks": {"<stream>": {"resume_after": "<guid>", "resume_order": "<pk> asc"}}}
  ```

- If the load is interrupted, the next run adds `$filter=<pk> gt <resume_after>`
  (AND-ed with any filter the stream already has) and reads only the remaining
  rows, continuing to checkpoint from there.
- When a selected root stream finishes loading (including a load that fell
  back to a plain full load), both fields are removed from state, so a finished
  stream leaves no bookmark, exactly as before.
- Streams of at most one page never emit a checkpoint.
- Re-reads at a boundary cannot happen (`gt` is strict and the key is unique),
  and targets upsert on the primary key regardless.

Dataverse sorts GUIDs the way SQL Server does (not as strings), so the tap
checks the order with that comparison. The resume position is only valid for
the order named in `resume_order`.

**Eligibility.** A stream checkpoints only if it is selected, is a root stream
(no parent), is a Dataverse `Standard` table (stored in SQL Server, so ordering
and `gt` filtering are part of the platform contract), has exactly one primary
key, defines no `$orderby` of its own, has no child streams and is not in the
exclusion list. `Virtual`/`Elastic` tables, or a table type that can't be read,
make a stream ineligible. This is decided up front because checking the rows
read so far can't prove a source honours ordering. A stream with descendants is
excluded on purpose: resuming skips the parents before the checkpoint, which
could let a child's bookmark move past data that appeared under a skipped
parent. Any other stream behaves exactly as before.

**Safety fallbacks.** The tap never fails because of checkpointing; it logs a
warning and does a normal full load when:

- the saved state is missing, malformed, not a GUID, or tied to a different
  order (it is ignored, never trusted);
- the server rejects the ordered or filtered first request (HTTP 400/405/422);
- a record's key is missing, is not a GUID, repeats, or arrives out of order.
  Checkpointing stops for the run and any checkpoint already written is
  withdrawn. If this happens while resuming, the stream is re-read from the
  start.

**Known exclusions.** `Virtual` tables (for example `aaduser`,
`msdyn_solutionhistory`, `msdyn_solutioncomponentsummary`) and
`systemuserauthorizationchangetracker` (non-unique key) never checkpoint and
always load in full. Entities that Dataverse rejects outright fail the same
way they did before.

**Limitation.** A saved position has no expiry. Rows inserted before the saved
position while the job was down are not picked up until the next load that
starts from the beginning.


## Authentication

The tap supports two authentication flows:

- `authorization_code` (existing behavior)
    - Requires: `client_id`, `client_secret`, `refresh_token`
- `client_credentials` (app-only)
    - Requires: `client_id`, `tenant_id`, `client_secret`

Notes:
- `auth_method` defaults to `authorization_code` if omitted.
- `refresh_token` is only required for `authorization_code`.
- For `client_credentials`, tokens are cached in memory and renewed on expiry.

Discovery requires Read access to Dataverse metadata (`$metadata` and
`EntityDefinitions`). If either endpoint returns HTTP 403, the tap logs an
actionable error and stops discovery rather than returning an incomplete catalog.
Ask your Dataverse administrator to grant the authenticated user (or application
user for `client_credentials`) the required metadata Read privileges. An error
naming `prvReadEntity` indicates that the Entity Read privilege is missing.

### Streams that depend on the authentication mode

Some Dataverse entities can only be read with one auth mode. The tap skips them automatically in the unsupported mode (an info/warning is logged) so discovery and sync do not fail.

**Streams discovered per auth mode** (counts from verified discovery runs; custom streams are unmanaged custom entities in your org, which are discovered automatically):

| Auth mode | Standard CRM streams | Custom streams |
|---|---|---|
| `client_credentials` | 1180 | your org's custom entities |
| `authorization_code` | 679 | your org's custom entities |

- 466 of the `client_credentials` streams are not accessible in `authorization_code` mode and are skipped there. Use `auth_method: client_credentials` to extract them.
- **Client-credentials-only streams** (for example `aiplugin`, `application`, `approvalprocess`, `flowsession`, many `msdyn_*` entities) return `400 Expected non-empty Guid` when called as a delegated user, because the entity set cannot be listed without a record id. Use `auth_method: client_credentials` to extract them.
- **Role-dependent streams** return `403` (missing Read privilege) for the signed-in user; grant a role with Read access or use `client_credentials`.

## Quick Start

1. Install

    Clone this repository, and then install using setup.py. We recommend using a virtualenv:

    ```bash
    > virtualenv -p python3 venv
    > source venv/bin/activate
    > python setup.py install
    OR
    > cd .../tap-ms-dynamics-365-crm
    > pip install -e .
    ```
2. Dependent libraries. The following dependent libraries were installed.
    ```bash
    > pip install singer-python
    > pip install target-stitch
    > pip install target-json

    ```
    - [singer-tools](https://github.com/singer-io/singer-tools)
    - [target-stitch](https://github.com/singer-io/target-stitch)

3. Create your tap's `config.json` file.  The tap config file for this tap should include these entries:
    - `auth_method` (string, optional): `authorization_code` or `client_credentials`.
    - `client_id` (string, required)
    - `organization_uri` (string, required)
   - `start_date` - the default value to use if no bookmark exists for an endpoint (rfc3339 date string)
   - `user_agent` (string, optional): Process and email for API logging purposes. Example: `tap-ms-dynamics-365-crm <api_user_email@your_company.com>`
   - `request_timeout` (integer, `300`): Max time for which request should wait to get a response. Default request_timeout is 300 seconds.
    - `page_size` (integer, optional): Preferred OData page size. Default is `5000`, capped by `max_pagesize` when configured. Dataverse may return fewer rows; pagination follows `@odata.nextLink`.
    - `max_fields_per_page` (integer, optional): Upper bound on rows × schema properties per page, to bound memory on wide entities. Default is `500000`; for each stream the page size is lowered to `max_fields_per_page // <number of schema properties>` when that is smaller (e.g. ~1000 properties → 500 rows). `0` or less disables the cap.

    Additional fields by auth method:
    - `authorization_code`:
        - `client_secret` (required)
        - `refresh_token` (required)
    - `client_credentials`:
        - `tenant_id` (required)
        - `client_secret` (required)

    Sample config files in this repo:
    - `sample_config_authorization_code.json` (authorization_code)
    - `sample_config_client_credentials.json` (client_credentials)
    - `sample_config.json` (authorization_code example)

    ```json
    {
        "auth_method": "authorization_code",
        "client_id": "client-id",
        "client_secret": "client-secret",
        "refresh_token": "refresh-token",
        "organization_uri": "https://my_organization.crm.dynamics.com",
        "start_date": "2019-01-01T00:00:00Z",
        "user_agent": "tap-ms-dynamics-365-crm <api_user_email@your_company.com>",
        "request_timeout": 300,
        "page_size": 5000
    }

    ```
    Optionally, also create a `state.json` file. `currently_syncing` is an optional attribute used for identifying the last object to be synced in case the job is interrupted mid-stream. The next run would begin where the last job left off.

    ```json
    {
        "currently_syncing": "dummy_stream1",
        "bookmarks": {
            "dummy_stream1": "2019-09-27T22:34:39.000000Z",
            "dummy_stream2": "2019-09-28T15:30:26.000000Z",
            "dummy_stream3": "2019-09-28T18:23:53Z"
        }
    }
    ```

4. Run the Tap in Discovery Mode
    This creates a catalog.json for selecting objects/fields to integrate:
    ```bash
    tap-ms-dynamics-365-crm --config config.json --discover > catalog.json
    ```
   See the Singer docs on discovery mode
   [here](https://github.com/singer-io/getting-started/blob/master/docs/DISCOVERY_MODE.md#discovery-mode).

5. Run the Tap in Sync Mode (with catalog) and [write out to state file](https://github.com/singer-io/getting-started/blob/master/docs/RUNNING_AND_DEVELOPING.md#running-a-singer-tap-with-a-singer-target)

    For Sync mode:
    ```bash
    > tap-ms-dynamics-365-crm --config tap_config.json --catalog catalog.json > state.json
    > tail -1 state.json > state.json.tmp && mv state.json.tmp state.json
    ```
    To load to json files to verify outputs:
    ```bash
    > tap-ms-dynamics-365-crm --config tap_config.json --catalog catalog.json | target-json > state.json
    > tail -1 state.json > state.json.tmp && mv state.json.tmp state.json
    ```
    To pseudo-load to [Stitch Import API](https://github.com/singer-io/target-stitch) with dry run:
    ```bash
    > tap-ms-dynamics-365-crm --config tap_config.json --catalog catalog.json | target-stitch --config target_config.json --dry-run > state.json
    > tail -1 state.json > state.json.tmp && mv state.json.tmp state.json
    ```

6. Test the Tap
    While developing the ms-dynamics-365-crm tap, the following utilities were run in accordance with Singer.io best practices:
    Pylint to improve [code quality](https://github.com/singer-io/getting-started/blob/master/docs/BEST_PRACTICES.md#code-quality):
    ```bash
    > pylint tap_ms-dynamics-365-crm -d missing-docstring -d logging-format-interpolation -d too-many-locals -d too-many-arguments
    ```
    Pylint test resulted in the following score:
    ```bash
    Your code has been rated at 9.67/10
    ```

    To [check the tap](https://github.com/singer-io/singer-tools#singer-check-tap) and verify working:
    ```bash
    > tap_ms-dynamics-365-crm --config tap_config.json --catalog catalog.json | singer-check-tap > state.json
    > tail -1 state.json > state.json.tmp && mv state.json.tmp state.json
    ```

    #### Unit Tests

    Unit tests may be run with the following.

    ```
    python -m pytest --verbose
    ```

    Note, you may need to install test dependencies.

    ```
    pip install -e .'[dev]'
    ```

---

## Test Data (`spike/`)

The `spike/` directory contains a standalone test data generator for creating realistic MS Dynamics 365 CRM records against a live environment. It is intended for integration testing and local development only — it is **not** part of the tap itself.

| File | Purpose |
|---|---|
| `create_test_data_comprehensive.py` | CLI script to create/clean up test records |
| `entity_templates.py` | Field definitions and data generators for each entity type |
| `TEST_DATA_README.md` | Full usage instructions for the data generator |

**Prerequisites:**
```bash
pip install faker
```

See [spike/TEST_DATA_README.md](spike/TEST_DATA_README.md) for full usage instructions.

---

Copyright &copy; 2019 Stitch
