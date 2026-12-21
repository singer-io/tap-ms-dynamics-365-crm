from abc import ABC, abstractmethod
from typing import Any, Dict, Iterator, Optional, Set
import requests
from singer import (
    Transformer,
    get_bookmark,
    get_logger,
    metrics,
    write_bookmark,
    write_record,
    write_schema,
    metadata
)
from tap_ms_dynamics_365_crm.client import Client, MAX_PAGESIZE
from tap_ms_dynamics_365_crm.field_naming import normalize_field_name
from tap_ms_dynamics_365_crm.exceptions import (
    MSDynamics365CrmError,
    MSDynamics365CrmAuthenticationError,
    MSDynamics365CrmUnauthorizedError,
    MSDynamics365CrmBackoffError,
    MSDynamics365CrmForbiddenError,
    MSDynamics365CrmBadRequestError
)

LOGGER = get_logger()

# Requesting annotations surfaces the Dataverse-computed properties
# (formatted display values, and for lookups the referenced entity's
# logical name/navigation property) that build_schema() synthesizes for
# attributes with an annotation-bearing AttributeType. See
# streams.py:FORMATTED_VALUE_ATTRIBUTE_TYPES/LOOKUP_ATTRIBUTE_TYPES.
ANNOTATIONS_PREFER = 'odata.include-annotations="*"'

# Number of rows check_access() samples (via `$top`) to seed
# live_sample_record/live_sample_keys for add_missing_schema_fields_from_sample().
# A single row can easily have a null value (or lack a key entirely) for a
# field that's populated on other rows, so self-heal would both miss the
# field and, even when present, wrongly infer it as a generic string from
# a null. Sampling a small, bounded number of rows -- not a full page,
# to keep this access-check request cheap -- gives self-heal many more
# chances to observe a real value, at the cost of one still-small request
# per stream during discovery.
SELF_HEAL_SAMPLE_SIZE = 20

# Dataverse error code for "SandboxMessageSizeExceeded": the requested page
# of (now annotation-enlarged) records exceeded the sandboxed plug-in
# response size limit. Halving the page size and retrying, down to a floor
# of MIN_PAGESIZE, lets large-row entities (e.g. annotation/email) still
# sync instead of failing outright.
SANDBOX_MESSAGE_SIZE_EXCEEDED_CODE = '0x8004029b'

# Some entities (e.g. msdyn_solutioncomponentsummaries) page using a
# FetchXML-style `pagingcookie` embedded in `$skiptoken`, which records a
# marker per distinct sort-key boundary crossed so far and so can keep
# growing the deeper pagination goes -- unlike SandboxMessageSizeExceeded,
# it never shrinks, so halving the page size can't reliably fix it. A
# continuation request can start failing with this generic (no inner
# Dataverse error code) "Bad Request" once that cookie makes the URL too
# long for Dataverse to accept. This message alone doesn't confirm that's
# the cause, so get_records() doesn't try to "recover" by silently ending
# pagination early (that would report sync success while quietly dropping
# the remaining rows, forever, on every future sync); it re-raises with an
# enriched message instead, so the failure is visible and actionable.
MALFORMED_REQUEST_URL_MESSAGE = 'the request url or body is invalid or malformed'
MIN_PAGESIZE = 1

# Upper bound on rows x schema properties requested in a single page.
# Records requests don't send `$select`, so Dataverse returns every column
# (plus, with ANNOTATIONS_PREFER, every annotation) regardless of field
# selection, and `requests` buffers the whole page body in memory before
# `response.json()` inflates it further. At a fixed 5000 rows a wide entity
# (e.g. `account`: 519 columns, ~1000+ properties with annotations) yields a
# first page of several hundred MB, enough to get the tap OOM-killed (exit
# code -9) under a 1.5Gi container limit. Capping cells per page keeps that
# memory roughly constant across entity widths while leaving narrow
# entities (<= 100 properties) at the full 5000 rows. Overridable via the
# `max_fields_per_page` config value; 0 or less disables the cap.
MAX_FIELDS_PER_PAGE = 500_000



class BaseStream(ABC):
    """
    A Base Class providing structure and boilerplate for generic streams
    and required attributes for any kind of stream
    ~~~
    Provides:
     - Basic Attributes (stream_name,replication_method,key_properties)
     - Helper methods for catalog generation
     - `sync` and `get_records` method for performing sync
    """

    url_endpoint = ""
    path = ""
    page_size = MAX_PAGESIZE
    parent = ""
    data_key = "value"
    parent_bookmark_key = ""
    http_method = "GET"

    def __init__(self, client: Client = None) -> None:
        self.client = client

        self.child_to_sync = []
        self.tap_stream_id = None
        self.replication_method = None
        self.replication_keys = []
        self.key_properties = []
        self.valid_replication_keys = []
        self.children = []
        self.params = {}
        self.catalog = None
        self.metadata = {}
        self.schema = {}
        self.headers = {'Accept': 'application/json'}
        self.bookmark_value = None

        # Populated by check_access() from a live sampled record; used by
        # add_missing_schema_fields_from_sample() to self-heal the schema
        # against fields Dataverse actually returns but our static type
        # mapping doesn't yet know should be in the schema.
        self.live_sample_keys = set()

        # Normalized name -> raw value for the same live sampled record
        # (see check_access()), used by add_missing_schema_fields_from_sample()
        # to infer a schema matching the field's actual value (see
        # _infer_schema_for_sample_value()) instead of always assuming a
        # string.
        self.live_sample_record: Dict[str, Any] = {}

        # Normalized names of fields deliberately left out of the schema
        # (e.g. Image blob columns -- see streams.py:BLOB_ATTRIBUTE_TYPES)
        # that add_missing_schema_fields_from_sample() must not resurrect
        # just because a live sample happens to return them.
        self.ignored_fields: Set[str] = set()

        self.max_pagesize = self.client.max_pagesize if self.client else MAX_PAGESIZE
        configured_page_size = None
        configured_max_fields_per_page = None

        if self.client and getattr(self.client, "config", None):
            configured_page_size = self.client.config.get("page_size")
            configured_max_fields_per_page = self.client.config.get("max_fields_per_page")

        if configured_page_size is not None:
            self.page_size = int(configured_page_size)

        self.page_size = self.page_size if self.page_size <= self.max_pagesize else self.max_pagesize

        self.max_fields_per_page = (
            int(configured_max_fields_per_page)
            if configured_max_fields_per_page is not None
            else MAX_FIELDS_PER_PAGE
        )

    def is_selected(self):
        if self.catalog:
            return metadata.get(self.metadata, (), "selected")
        return True

    @abstractmethod
    def sync(
        self,
        state: Dict,
        transformer: Transformer,
        parent_obj: Dict = None,
    ) -> Dict:
        """
        Performs a replication sync for the stream.
        ~~~
        Args:
         - state (dict): represents the state file for the tap.
         - transformer (object): A Object of the singer.transformer class.
         - parent_obj (dict): The parent object for the stream.

        Returns:
         - bool: The return value. True for success, False otherwise.

        Docs:
         - https://github.com/singer-io/getting-started/blob/master/docs/SYNC_MODE.md
        """


    def build_prefer_header(self) -> str:
        """Builds the `Prefer` header value for a records request: requests
        annotations (needed for the display-value/lookup-name properties
        build_schema() adds to the schema) alongside the current page size.
        """
        return f'{ANNOTATIONS_PREFER},odata.maxpagesize={self.page_size}'

    def cap_page_size_for_row_width(self) -> None:
        """Lowers `page_size` so a page holds at most `max_fields_per_page`
        rows x schema properties (see MAX_FIELDS_PER_PAGE). Never raises
        `page_size`, so a smaller configured or already-halved size is kept.

        Must run before the initial records request: Dataverse requires the
        first page's size to be retained for the rest of the query.
        """

        field_count = len((self.schema or {}).get("properties") or {})
        if self.max_fields_per_page <= 0 or not field_count:
            return

        width_cap = max(self.max_fields_per_page // field_count, MIN_PAGESIZE)
        if width_cap < self.page_size:
            LOGGER.info(
                "Stream: %s has %d schema properties; lowering page size from "
                "%d to %d to stay within %d fields per page.",
                self.tap_stream_id,
                field_count,
                self.page_size,
                width_cap,
                self.max_fields_per_page,
            )
            self.page_size = width_cap

    def _request_with_pagesize_halving(self, endpoint: str, allow_resize: bool = True) -> Dict:
        """Performs a single records request, halving `page_size` and
        retrying in place (same endpoint/params) if Dataverse rejects the
        page for exceeding the sandboxed response size limit.

        `allow_resize` must be False once pagination has followed an
        `@odata.nextLink`: per Dataverse's paging contract, the page size
        used for the initial request must be retained for every subsequent
        page, so a size error on a continuation request is propagated
        instead of being retried with a smaller page size.
        """
        # Each retry halves page_size, so the number of possible attempts is
        # bounded by how many times page_size can be halved before reaching
        # MIN_PAGESIZE (just the one attempt when resizing isn't allowed).
        max_attempts = 1
        size = self.page_size
        if allow_resize:
            while size > MIN_PAGESIZE:
                size = max(size // 2, MIN_PAGESIZE)
                max_attempts += 1

        for attempt in range(max_attempts):
            try:
                return self.client.make_request(
                    self.http_method, endpoint, headers=self.headers, params=self.params
                )
            except MSDynamics365CrmBadRequestError as exc:
                if (
                    not allow_resize
                    or SANDBOX_MESSAGE_SIZE_EXCEEDED_CODE not in str(exc).lower()
                    or attempt == max_attempts - 1
                ):
                    raise
                self.page_size = max(self.page_size // 2, MIN_PAGESIZE)
                LOGGER.warning(
                    "Stream: %s hit SandboxMessageSizeExceeded (%s): %s; "
                    "halving page size to %d and retrying.",
                    self.tap_stream_id,
                    SANDBOX_MESSAGE_SIZE_EXCEEDED_CODE,
                    str(exc),
                    self.page_size,
                )
                self.update_header(Prefer=self.build_prefer_header())

    def get_records(self) -> Iterator:
        """Interacts with api client interaction and pagination."""
        next_page = True
        endpoint = self.url_endpoint
        # Page-size halving is only safe for the initial request; once an
        # @odata.nextLink has been followed, Dataverse requires the original
        # page size to be retained for the rest of the query.
        is_initial_request = True

        while next_page:
            try:
                response = self._request_with_pagesize_halving(endpoint, allow_resize=is_initial_request)
            except MSDynamics365CrmBadRequestError as exc:
                if not is_initial_request and MALFORMED_REQUEST_URL_MESSAGE in str(exc).lower():
                    # Likely (not confirmed) caused by an oversized
                    # FetchXML-style paging cookie -- a Dataverse-side
                    # pagination limitation for this entity, not something
                    # retrying can fix. Re-raised with added context (not
                    # swallowed) so the sync fails visibly, instead of
                    # reporting success while silently dropping every
                    # remaining row -- forever, on every future sync.
                    raise MSDynamics365CrmBadRequestError(
                        f"Stream: {self.tap_stream_id} failed while "
                        "fetching a page beyond the first, possibly "
                        "because Dataverse's paging cookie for this "
                        "entity grew too large for the request URL. "
                        f"Original error: {exc}",
                        response=exc.response,
                    ) from exc
                raise

            if '@odata.nextLink' in response:
                endpoint = response.get('@odata.nextLink')
                self.params = {}
                is_initial_request = False
            else:
                next_page = False

            # Normalizing keys here (once, for every stream type) keeps raw
            # API record keys in lockstep with the normalized schema property
            # names streams.py:build_schema()/build_annotation_properties()
            # generate.
            for record in response.get(self.data_key, []):
                yield {normalize_field_name(key): value for key, value in record.items()}

    def write_schema(self) -> None:
        """
        Write a schema message.
        """
        try:
            write_schema(self.tap_stream_id, self.schema, self.key_properties)
        except OSError as err:
            LOGGER.error(
                "OS Error while writing schema for: {}".format(self.tap_stream_id)
            )
            raise err

    def update_header(self, **kwargs) -> None:
        """
        Update headers for the stream
        """
        self.headers.update(kwargs)

    def update_params(self, orderby_key: str = 'modifiedon',
                      replication_key: str = 'modifiedon',
                      filter_value: str = None,
                      secondary_orderby_key: str = None) -> None:
        """
        Build and update OData query parameters for the stream
        """
        orderby_parts = [f'{orderby_key} asc']
        # Secondary sort is appended only when it differs from the primary key.
        # This ensures a stable, deterministic page order when multiple records share
        # the same primary sort value (e.g. two records modified at the same millisecond).
        # Without a tiebreaker, the MS Dynamics OData paging cursor ($skiptoken) can return
        # duplicate or skipped records across pages.
        if secondary_orderby_key and secondary_orderby_key != orderby_key:
            orderby_parts.append(f'{secondary_orderby_key} asc')

        orderby_param = ', '.join(orderby_parts)

        if filter_value:
            filter_param = f'{replication_key} ge {filter_value}'
            self.params = {"$orderby": orderby_param, "$filter": filter_param}
        else:
            self.params = {"$orderby": orderby_param}

    def modify_object(self, record: Dict, parent_record: Dict = None) -> Dict:
        """
        Modify the record before writing to the stream
        """
        return record

    def get_url_endpoint(self, parent_obj: Dict = None) -> str:
        """
        Get the URL endpoint for the stream
        """
        return self.url_endpoint or f"{self.client.base_url}/{self.path}"

    def check_access(self) -> bool:
        """
        Verifies that the credentials can read at least one record from this
        stream's entity set, sampling up to SELF_HEAL_SAMPLE_SIZE rows (see
        add_missing_schema_fields_from_sample()). Returns False (and logs a
        warning, never raises) only for a *definitive* response that this
        entity is not accessible:
         - 403 Forbidden: credentials lack access to the entity.
         - 400 Bad Request with a RetrieveMultiple permission denial.
         - 404/405/409/412/413/other non-retryable HTTP errors: the endpoint
           itself rejected this specific request; a single entity failing
           access verification must never abort discovery for the rest of
           the catalog.
        Any non-HTTP error (e.g. a bug in this method) is not caught here and
        propagates, since silently excluding a stream for an unrelated
        programming error would hide real defects.

        Credential/authentication failures (token refresh failure, or a 401
        from a live call) and retryable transport/server failures (429,
        5xx, timeouts, connection errors) are also NOT treated as
        "inaccessible". Neither is a sample that's too wide for Dataverse's
        sandboxed response size limit (0x8004029b): the probe retries with
        a shrinking `$top` down to MIN_PAGESIZE (see SANDBOX_MESSAGE_SIZE_
        EXCEEDED_CODE/_request_with_pagesize_halving()), and if even that
        smallest sample still doesn't fit, the check is inconclusive, not
        proof the entity is inaccessible -- so it's also re-raised instead
        of excluding what may be a perfectly readable stream.
        """
        endpoint = self.get_url_endpoint()

        try:
            # Requesting annotations here (the same small-sample call used
            # just to verify access) costs only a small request, and lets
            # add_missing_schema_fields_from_sample() see every field
            # Dataverse actually returns across several rows -- including
            # any annotation our static AttributeType mapping doesn't know
            # about yet -- not just whatever one row happens to contain.
            #
            # Each retry below halves sample_size, so the number of
            # possible attempts is bounded by how many times
            # SELF_HEAL_SAMPLE_SIZE can be halved before reaching
            # MIN_PAGESIZE -- mirrors _request_with_pagesize_halving().
            max_attempts = 1
            sample_size = SELF_HEAL_SAMPLE_SIZE
            size = sample_size
            while size > MIN_PAGESIZE:
                size = max(size // 2, MIN_PAGESIZE)
                max_attempts += 1

            for attempt in range(max_attempts):
                try:
                    response = self.client.make_request(
                        method='GET', endpoint=endpoint, params={'$top': sample_size},
                        headers={'Prefer': ANNOTATIONS_PREFER},
                    )
                    break
                except MSDynamics365CrmBadRequestError as exc:
                    if (
                        SANDBOX_MESSAGE_SIZE_EXCEEDED_CODE not in str(exc).lower()
                        or attempt == max_attempts - 1
                    ):
                        raise
                    sample_size = max(sample_size // 2, MIN_PAGESIZE)
                    LOGGER.warning(
                        "Stream: %s access-check sample (%s) hit "
                        "SandboxMessageSizeExceeded (%s); retrying with a "
                        "smaller sample size: %d.",
                        self.tap_stream_id,
                        SELF_HEAL_SAMPLE_SIZE,
                        SANDBOX_MESSAGE_SIZE_EXCEEDED_CODE,
                        sample_size,
                    )
            records = response.get(self.data_key, []) if isinstance(response, dict) else []
            if records:
                live_sample_record: Dict[str, Any] = {}
                for record in records:
                    for key, value in record.items():
                        normalized_key = normalize_field_name(key)
                        # Keep the first non-null value seen for this field
                        # across the sample, so a field that's null on an
                        # earlier row but populated on a later one still
                        # has a usable value for
                        # _infer_schema_for_sample_value(). The key itself
                        # is recorded the first time it's seen regardless,
                        # so live_sample_keys reflects every field observed
                        # anywhere in the sample, not just on one row.
                        if normalized_key not in live_sample_record \
                                or live_sample_record[normalized_key] is None:
                            live_sample_record[normalized_key] = value
                self.live_sample_record = live_sample_record
                self.live_sample_keys = set(live_sample_record.keys())
            return True
        except (MSDynamics365CrmAuthenticationError, MSDynamics365CrmUnauthorizedError) as exc:
            LOGGER.error(
                "Stream: %s access check aborted due to a credentials/"
                "authentication failure, not a per-entity access problem. "
                "This likely means the configured credentials are invalid, "
                "expired, or have been revoked. Error: '%s'",
                self.tap_stream_id,
                str(exc),
            )
            raise
        except (
            MSDynamics365CrmBackoffError, ConnectionResetError,
            requests.exceptions.ConnectionError,requests.exceptions.ChunkedEncodingError,
            requests.exceptions.Timeout
        ) as exc:
            LOGGER.error(
                "Stream: %s access check could not be completed: a retryable "
                "error (rate limit, server error, timeout, or connection "
                "failure) persisted after the client's own retries were "
                "exhausted. This does NOT mean the entity is inaccessible -- "
                "the check was inconclusive. Error: '%s'",
                self.tap_stream_id,
                str(exc),
            )
            raise
        except MSDynamics365CrmForbiddenError as exc:
            LOGGER.warning(
                "Unauthorized Stream: %s, excluding from catalog. HTTP-Error-Message: '%s'",
                self.tap_stream_id, str(exc),
            )
            return False
        except MSDynamics365CrmBadRequestError as exc:
            error_message = str(exc)
            error_message_lower = error_message.lower()

            if SANDBOX_MESSAGE_SIZE_EXCEEDED_CODE in error_message_lower:
                LOGGER.error(
                    "Stream: %s access check could not be completed: even "
                    "the smallest sample (%d row) exceeded Dataverse's "
                    "sandboxed response size limit. This does NOT mean the "
                    "entity is inaccessible -- the check was inconclusive. "
                    "Error: '%s'",
                    self.tap_stream_id,
                    MIN_PAGESIZE,
                    error_message,
                )
                raise

            if (
                '0x80040265' in error_message_lower
                and (
                    'does not have access to invoke retrievemultiple' in error_message_lower
                    # Bare platform message; ISV validation text wraps or extends it.
                    or error_message_lower.rstrip(' .\n').endswith(
                        'error: caller is not allowed to perform this operation')
                )
            ):
                LOGGER.warning(
                    "Unauthorized Stream: %s, excluding from catalog. "
                    "Credentials do not have access to invoke RetrieveMultiple. "
                    "HTTP-Error-Message: '%s'",
                    self.tap_stream_id,
                    error_message,
                )
                return False

            if (
                '0x80040224' in error_message_lower
                and 'retrievemultiple isn\'t supported in non-admin scenarios'
                in error_message_lower
            ):
                LOGGER.warning(
                    "Non-admin access restriction for Stream: %s. "
                    "RetrieveMultiple is not supported in non-admin scenarios; "
                    "excluding from catalog. HTTP-Error-Message: '%s'",
                    self.tap_stream_id,
                    error_message,
                )
                return False

            LOGGER.warning(
                "Stream: %s excluded from catalog due to an unrecognized Bad "
                "Request error. HTTP-Error-Message: '%s'",
                self.tap_stream_id,
                error_message,
            )
            return False
        except (MSDynamics365CrmError, requests.exceptions.RequestException) as exc:
            LOGGER.warning(
                "Stream: %s excluded from catalog due to an unexpected HTTP/"
                "transport error while verifying access. Error: '%s'",
                self.tap_stream_id,
                str(exc),
            )
            return False

    # Pure OData protocol envelope keys. These normalize to a real-looking
    # field name (e.g. '@odata.etag' -> 'odata_etag' via normalize_field_name())
    # but are never actual Dataverse attributes -- Dataverse stamps
    # '@odata.etag' on every record of every entity for optimistic
    # concurrency, and some entities also carry '@odata.type'. Without
    # excluding them, every single stream would "discover" these as a
    # missing field on every run, adding a useless column everywhere and
    # drowning out genuine gaps (e.g. the Integer/BigInt one) in noise.
    _ODATA_PROTOCOL_ENVELOPE_KEYS = frozenset(['odata_etag', 'odata_type'])

    # Used by _infer_schema_for_sample_value() when a self-healed field's
    # sampled value is `None` (nothing to infer from) or an unrecognized
    # type. Validates against any JSON value under strict JSON Schema
    # (confirmed: a plain validator accepts every primitive/object/array/
    # null against this), and singer.Transformer passes a value through
    # unchanged rather than coercing it -- unlike a guessed nullable
    # string, which a later non-string value for the same field would
    # violate (a plain validator rejects e.g. a number against
    # `{'type': ['null', 'string']}`).
    _UNKNOWN_TYPE_SCHEMA = {
        'anyOf': [
            {'type': 'array', 'items': {}},
            {'type': 'object'},
            {},
            {'type': 'null'},
        ]
    }

    @staticmethod
    def _infer_schema_for_sample_value(value: Any) -> Dict:
        """Infers a JSON schema for a self-healed field from its live
        sampled value, instead of always assuming a string.

        `dict`/`list` get an unconstrained nested schema so Transformer
        passes their contents through as-is; `list` still needs an (empty)
        `items` schema, or Transformer raises a KeyError. Falls back to
        `_UNKNOWN_TYPE_SCHEMA` when `value` is `None` or an unhandled type,
        rather than guessing a nullable string.
        """
        if isinstance(value, bool):
            return {'type': ['null', 'boolean']}
        if isinstance(value, int):
            return {'type': ['null', 'integer']}
        if isinstance(value, float):
            return {'type': ['null', 'number']}
        if isinstance(value, str):
            return {'type': ['null', 'string']}
        if isinstance(value, dict):
            return {'type': ['null', 'object']}
        if isinstance(value, list):
            return {'type': ['null', 'array'], 'items': {}}
        return BaseStream._UNKNOWN_TYPE_SCHEMA

    def add_missing_schema_fields_from_sample(self) -> Optional[Set[str]]:
        """Adds any field seen in the live sample (captured by
        check_access()) that's missing from the discovered schema, instead
        of silently dropping it.

        Fields in `self.ignored_fields` (e.g. Image blob columns) are
        exempt: they were left out of the schema deliberately, so a live
        sample returning them must not resurrect them here.
        """
        if not self.live_sample_keys:
            return None

        missing = (
            self.live_sample_keys
            - set(self.schema.get('properties', {}).keys())
            - self._ODATA_PROTOCOL_ENVELOPE_KEYS
            - self.ignored_fields
        )
        if not missing:
            return missing

        for field_name in missing:
            self.schema['properties'][field_name] = self._infer_schema_for_sample_value(
                self.live_sample_record.get(field_name)
            )

        LOGGER.warning(
            "Stream: %s -- live response included field(s) not present in "
            "the discovered schema; added automatically with a type "
            "inferred from the sampled value so no data is silently "
            "dropped or corrupted: %s",
            self.tap_stream_id, sorted(missing),
        )
        return missing

class IncrementalStream(BaseStream):
    """Base Class for Incremental Stream."""
    replication_method = "INCREMENTAL"

    def _resolve_replication_key(self, key: Any = None) -> str:
        """Return key if provided, otherwise fall back to replication_keys[0].

        Raises:
            ValueError: If key is not provided and replication_keys is empty.
        """
        if key:
            return key
        if not self.replication_keys:
            raise ValueError(
                f"Stream '{self.tap_stream_id}' is misconfigured: "
                "'replication_keys' must not be empty for an INCREMENTAL stream."
            )
        return self.replication_keys[0]

    def get_bookmark(self, state: dict, stream: str, key: Any = None) -> int:
        """A wrapper for singer.get_bookmark to deal with compatibility for
        bookmark values or start values."""
        return get_bookmark(
            state,
            stream,
            self._resolve_replication_key(key),
            self.client.config["start_date"],
        )

    def write_bookmark(self, state: dict, stream: str, key: Any = None, value: Any = None) -> Dict:
        """A wrapper for singer.write_bookmark to deal with compatibility for
        bookmark values or start values."""
        resolved_key = self._resolve_replication_key(key)
        if not resolved_key:
            return state

        current_bookmark = get_bookmark(state, stream, resolved_key, self.client.config["start_date"])
        value = max(current_bookmark, value)
        return write_bookmark(
            state, stream, resolved_key, value
        )


    def sync(
        self,
        state: Dict,
        transformer: Transformer,
        parent_obj: Dict = None,
    ) -> Dict:
        """Implementation for `type: Incremental` stream."""
        bookmark_date = self.get_bookmark(state, self.tap_stream_id)
        current_max_bookmark_date = bookmark_date
        secondary_orderby_key = None
        # `incident` records frequently share identical `modifiedon` timestamps due to
        # bulk updates (case merges, SLA recalculations, workflow triggers). Adding the
        # primary key as a secondary sort ensures a stable page order and prevents the
        # OData $skiptoken cursor from skipping or duplicating records at page boundaries.
        if self.tap_stream_id == 'incident' and self.key_properties:
            secondary_orderby_key = self.key_properties[0]

        self.update_params(
            orderby_key=self.replication_keys[0],
            replication_key=self.replication_keys[0],
            filter_value=bookmark_date,
            secondary_orderby_key=secondary_orderby_key
        )
        self.cap_page_size_for_row_width()
        self.update_header(Prefer=self.build_prefer_header())
        self.url_endpoint = self.get_url_endpoint(parent_obj)

        with metrics.record_counter(self.tap_stream_id) as counter:
            for record in self.get_records():
                record = self.modify_object(record, parent_obj)
                transformed_record = transformer.transform(
                    record, self.schema, self.metadata
                )

                record_bookmark = transformed_record[self.replication_keys[0]]
                if record_bookmark >= bookmark_date:
                    if self.is_selected():
                        write_record(self.tap_stream_id, transformed_record)
                        counter.increment()

                    current_max_bookmark_date = max(
                        current_max_bookmark_date, record_bookmark
                    )

                    for child in self.child_to_sync:
                        child.sync(state=state, transformer=transformer, parent_obj=record)

            state = self.write_bookmark(state, self.tap_stream_id, value=current_max_bookmark_date)
            return counter.value


class FullTableStream(BaseStream):
    """Base Class for Incremental Stream."""
    replication_method = "FULL_TABLE"
    replication_keys = []

    def sync(
        self,
        state: Dict,
        transformer: Transformer,
        parent_obj: Dict = None,
    ) -> Dict:
        """Abstract implementation for `type: Fulltable` stream."""
        self.url_endpoint = self.get_url_endpoint(parent_obj)
        self.cap_page_size_for_row_width()
        self.update_header(Prefer=self.build_prefer_header())

        with metrics.record_counter(self.tap_stream_id) as counter:
            for record in self.get_records():
                transformed_record = transformer.transform(
                    record, self.schema, self.metadata
                )
                if self.is_selected():
                    write_record(self.tap_stream_id, transformed_record)
                    counter.increment()

                for child in self.child_to_sync:
                    child.sync(state=state, transformer=transformer, parent_obj=record)

            return counter.value


class ParentBaseStream(IncrementalStream):
    """Base Class for Parent Stream."""

    def get_bookmark(self, state: Dict, stream: str, key: Any = None) -> int:
        """A wrapper for singer.get_bookmark to deal with compatibility for
        bookmark values or start values."""

        min_parent_bookmark = (
            super().get_bookmark(state, stream) if self.is_selected() else None
        )
        for child in self.child_to_sync:
            bookmark_key = f"{self.tap_stream_id}_{self.replication_keys[0]}"
            child_bookmark = super().get_bookmark(
                state, child.tap_stream_id, key=bookmark_key
            )
            min_parent_bookmark = (
                min(min_parent_bookmark, child_bookmark)
                if min_parent_bookmark
                else child_bookmark
            )

        return min_parent_bookmark

    def write_bookmark(
        self, state: Dict, stream: str, key: Any = None, value: Any = None
    ) -> Dict:
        """A wrapper for singer.get_bookmark to deal with compatibility for
        bookmark values or start values."""
        if self.is_selected():
            super().write_bookmark(state, stream, value=value)

        for child in self.child_to_sync:
            bookmark_key = f"{self.tap_stream_id}_{self.replication_keys[0]}"
            super().write_bookmark(
                state, child.tap_stream_id, key=bookmark_key, value=value
            )

        return state


class ChildBaseStream(IncrementalStream):
    """Base Class for Child Stream."""

    def get_url_endpoint(self, parent_obj=None):
        """Prepare URL endpoint for child streams."""
        return f"{self.client.base_url}/{self.path.format(parent_obj['id'])}"

    def get_bookmark(self, state: Dict, stream: str, key: Any = None) -> int:
        """Singleton bookmark value for child streams."""
        if not self.bookmark_value:
            self.bookmark_value = super().get_bookmark(state, stream)

        return self.bookmark_value
