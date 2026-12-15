import copy
import re
import uuid
from abc import ABC, abstractmethod
from typing import Any, Dict, Iterator, List, Optional, Tuple
import requests
from singer import (
    Transformer,
    get_bookmark,
    get_logger,
    metrics,
    write_bookmark,
    write_record,
    write_schema,
    write_state,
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
    MSDynamics365CrmBadRequestError,
    MSDynamics365CrmMethodNotAllowedError,
    MSDynamics365CrmUnprocessableEntityError
)

LOGGER = get_logger()

# State fields a FULL_TABLE stream keeps in `bookmarks[<stream>]` while a load
# is in progress. `resume_after` is the primary key of the last record of the
# last completed page; `resume_order` identifies the order that position
# refers to, so a position is never reused against a different ordering.
RESUME_AFTER_KEY = 'resume_after'
RESUME_ORDER_KEY = 'resume_order'

# Dataverse primary keys are GUIDs. Anything read from state or from a record
# is matched against this before it is used in a `$filter` expression, so a
# tampered state file can never inject into the query.
GUID_PATTERN = re.compile(
    r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z'
)

# Dataverse is backed by SQL Server, which does NOT order `uniqueidentifier`
# values by their string form. It compares the bytes of the (little-endian)
# binary GUID in this order, and both `$orderby` and `$filter ... gt` follow
# it (verified against a live org).
SQL_GUID_BYTE_ORDER = (10, 11, 12, 13, 14, 15, 8, 9, 6, 7, 4, 5, 0, 1, 2, 3)

# Errors that mean "the server rejected the ordered/filtered query itself".
# Hitting one on the first request of a checkpointed load falls back to the
# unordered full load the tap always did.
QUERY_REJECTED_ERRORS = (
    MSDynamics365CrmBadRequestError,
    MSDynamics365CrmMethodNotAllowedError,
    MSDynamics365CrmUnprocessableEntityError,
)

# Checkpointing relies on the source honouring `$orderby` and `$filter <pk> gt`
# as one consistent contract. Observing the rows read so far can't prove that
# (a source that ignores `$orderby` can look ordered on the first pages), so
# eligibility is decided up front instead: only Standard tables, which
# Dataverse stores in SQL Server, qualify. Virtual tables (served by an
# external data provider, e.g. aaduser) and any other table type do not.
CHECKPOINT_TABLE_TYPE = 'Standard'

# Standard tables known to break the contract anyway. Their key is not unique
# (verified against a live org), so a `gt` resume could skip rows.
CHECKPOINT_EXCLUDED_STREAMS = frozenset([
    'systemuserauthorizationchangetracker',
])

# Requesting annotations surfaces the Dataverse-computed properties
# (formatted display values, and for lookups the referenced entity's
# logical name/navigation property) that build_schema() synthesizes for
# attributes with an annotation-bearing AttributeType. See
# streams.py:FORMATTED_VALUE_ATTRIBUTE_TYPES/LOOKUP_ATTRIBUTE_TYPES.
ANNOTATIONS_PREFER = 'odata.include-annotations="*"'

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
        self.has_next_page = False

        self.max_pagesize = self.client.max_pagesize if self.client else MAX_PAGESIZE
        configured_page_size = None

        if self.client and getattr(self.client, "config", None):
            configured_page_size = self.client.config.get("page_size")

        if configured_page_size is not None:
            self.page_size = int(configured_page_size)

        self.page_size = self.page_size if self.page_size <= self.max_pagesize else self.max_pagesize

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

    def get_pages(self) -> Iterator[List[Dict]]:
        """Interacts with api client interaction and pagination, yielding the
        raw records of one response page at a time.

        `has_next_page` is set before each page is yielded so a caller that
        has finished processing a page knows whether more pages follow.
        """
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

            self.has_next_page = next_page
            yield response.get(self.data_key, [])

    def get_records(self) -> Iterator:
        """Yields every record of every page, with normalized keys."""
        for page in self.get_pages():
            for record in page:
                yield self.normalize_record(record)

    @staticmethod
    def normalize_record(record: Dict) -> Dict:
        """Normalizing keys here (once, for every stream type) keeps raw
        API record keys in lockstep with the normalized schema property
        names streams.py:build_schema()/build_annotation_properties()
        generate.
        """
        return {normalize_field_name(key): value for key, value in record.items()}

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
        stream's entity set. Returns False (and logs a warning, never raises)
        only for a *definitive* response that this entity is not accessible:
         - 403 Forbidden: credentials lack access to the entity.
         - 400 Bad Request with a RetrieveMultiple permission denial.
         - 404/405/409/412/413/other non-retryable HTTP errors: the endpoint
           itself rejected this specific request; a single entity failing
           access verification must never abort discovery for the rest of
           the catalog.
        Any non-HTTP error (e.g. a bug in this method) is not caught here and
        propagates, since silently excluding a stream for an unrelated
        programming error would hide real defects.

        Credential/authentication failures (a failure to acquire or refresh
        an access token, or a 401 from a live API call) are NOT treated as a
        per-entity access problem: they mean the configured credentials are
        invalid, expired, or have been revoked, so no further request can
        succeed either. These are logged as an error and re-raised so the
        whole discovery run fails loudly instead of silently excluding every
        remaining entity one at a time.

        Retryable transport/server failures (429, 5xx, timeouts, connection
        errors) are also NOT treated as "inaccessible": the client's own
        backoff already retries these internally, so reaching this method
        means retries were exhausted without ever getting a conclusive
        answer. Excluding the entity here would silently produce an
        incomplete catalog that looks successful. These are logged as an
        error and re-raised instead, so discovery fails visibly rather than
        omitting a possibly-valid entity.
        """
        endpoint = self.get_url_endpoint()

        try:
            self.client.make_request(method='GET', endpoint=endpoint, params={'$top': 1})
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


def sql_guid_sort_key(value: str) -> Tuple[int, ...]:
    """Returns a key that sorts GUID strings the way SQL Server (and so
    Dataverse's `$orderby` / `$filter ... gt`) orders `uniqueidentifier`s.
    Plain string comparison gives a different order and must not be used.
    """
    raw = uuid.UUID(value).bytes_le
    return tuple(raw[index] for index in SQL_GUID_BYTE_ORDER)


class _OrderViolation(Exception):
    """A record broke the ordering a checkpoint relies on."""


class _RestartAsPlainLoad(Exception):
    """The checkpointed read can't be trusted; redo it as a plain full load."""


class _CheckpointRun:
    """Per-load bookkeeping for a checkpointed FULL_TABLE sync.

    `snapshot` is a copy of the state taken when the stream started. Every
    STATE message this class's owner emits is built from it (never from the
    live state, which other streams may have advanced), with only this
    stream's resume fields changed.
    """

    def __init__(self, snapshot: Dict, resume_after: Optional[str], had_saved: bool) -> None:
        self.snapshot = snapshot
        self.resume_after = resume_after
        # Any resume fields were present in state when the stream started
        # (even invalid ones), so they must be cleared when the load ends.
        self.had_saved = had_saved
        self.enabled = True
        self.written = False
        self.last_key = resume_after
        self.last_sort_key = sql_guid_sort_key(resume_after) if resume_after else None

    def observe(self, key_value: Any) -> None:
        """Verifies a record key continues the strictly increasing order.

        Raises _OrderViolation for a missing / non-GUID key, an out of order
        key, or a repeated key.
        """
        if not isinstance(key_value, str) or not GUID_PATTERN.match(key_value):
            raise _OrderViolation("a record key is missing or is not a GUID")
        sort_key = sql_guid_sort_key(key_value)
        if self.last_sort_key is not None and sort_key <= self.last_sort_key:
            raise _OrderViolation("records are not returned in strictly increasing key order")
        self.last_sort_key = sort_key
        self.last_key = key_value


class FullTableStream(BaseStream):
    """Base Class for Full Table Stream.

    A selected, root stream with a single primary key and no children can
    checkpoint its progress: the entity is read ordered by the primary key and
    after every completed page the key of the page's last record is saved to
    state. An interrupted load resumes with `$filter=<pk> gt <saved key>`
    instead of starting over. The checkpoint is removed once the load
    completes. Any other stream behaves exactly as a plain full load.
    """
    replication_method = "FULL_TABLE"
    replication_keys = []
    # Dataverse `TableType` of the entity (set by get_streams()). Unknown
    # (None) is treated as not eligible.
    table_type = None

    def sync(
        self,
        state: Dict,
        transformer: Transformer,
        parent_obj: Dict = None,
    ) -> Dict:
        """Abstract implementation for `type: Fulltable` stream."""
        self.url_endpoint = self.get_url_endpoint(parent_obj)
        self.update_header(Prefer=self.build_prefer_header())

        # Only a selected root load owns (and so may clear) a checkpoint.
        owns_checkpoint = self.is_selected() and not self.parent
        had_saved = owns_checkpoint and self._has_resume_fields(state)

        with metrics.record_counter(self.tap_stream_id) as counter:
            if owns_checkpoint and self._is_checkpoint_eligible():
                self._sync_with_checkpoints(state, transformer, counter)
            else:
                snapshot = copy.deepcopy(state) if had_saved else None
                for record in self.get_records():
                    self._write_record(record, state, transformer, counter)
                if had_saved:
                    # A stale position (e.g. left by an earlier version of the
                    # stream) must not outlive a completed load.
                    self._finish_checkpoint(state, _CheckpointRun(snapshot, None, True))

            return counter.value

    def _write_record(self, record: Dict, state: Dict, transformer: Transformer, counter) -> None:
        """Transforms and writes one record and syncs its children."""
        transformed_record = transformer.transform(
            record, self.schema, self.metadata
        )
        if self.is_selected():
            write_record(self.tap_stream_id, transformed_record)
            counter.increment()

        for child in self.child_to_sync:
            child.sync(state=state, transformer=transformer, parent_obj=record)

    # ------------------------------------------------------------------
    # Eligibility
    # ------------------------------------------------------------------
    def _is_checkpoint_eligible(self) -> bool:
        """A stream may checkpoint only if the source is known to honour
        ordering and range filtering (a Standard table that is not
        excluded), it has a single, named primary key to order and resume by,
        it defines no ordering of its own, and it has no descendants.

        A descendant (even one without a bookmark today) disqualifies the
        stream: a resume skips the parents before the checkpoint, so a child
        bookmark could later move past data under a skipped parent.
        """
        key_properties = self.key_properties
        return bool(
            self.table_type == CHECKPOINT_TABLE_TYPE
            and self.tap_stream_id not in CHECKPOINT_EXCLUDED_STREAMS
            and isinstance(key_properties, list)
            and len(key_properties) == 1
            and isinstance(key_properties[0], str)
            and key_properties[0]
            and not self.parent
            and not self.children
            and not self.child_to_sync
            and '$orderby' not in self.params
        )

    def _checkpoint_order(self) -> str:
        """Identifies the extraction order a saved position refers to."""
        return f"{self.key_properties[0]} asc"

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------
    def _stream_bookmark(self, state: Dict) -> Optional[Dict]:
        """Returns this stream's bookmark dict, or None if state is missing
        or malformed (state is untrusted input)."""
        bookmarks = state.get('bookmarks') if isinstance(state, dict) else None
        if not isinstance(bookmarks, dict):
            return None
        bookmark = bookmarks.get(self.tap_stream_id)
        return bookmark if isinstance(bookmark, dict) else None

    def _has_resume_fields(self, state: Dict) -> bool:
        bookmark = self._stream_bookmark(state)
        return bool(bookmark) and (RESUME_AFTER_KEY in bookmark or RESUME_ORDER_KEY in bookmark)

    def _load_resume_position(self, state: Dict) -> Optional[str]:
        """Returns the saved position if it is safe to resume from, otherwise
        None (and the load starts from the beginning)."""
        bookmark = self._stream_bookmark(state)
        if not bookmark or not (RESUME_AFTER_KEY in bookmark or RESUME_ORDER_KEY in bookmark):
            return None

        position = bookmark.get(RESUME_AFTER_KEY)
        order = bookmark.get(RESUME_ORDER_KEY)
        if not isinstance(position, str) or not GUID_PATTERN.match(position):
            LOGGER.warning(
                "Stream: %s ignoring saved resume position: it is missing or not a valid "
                "GUID. Doing a full load.", self.tap_stream_id)
            return None
        if order != self._checkpoint_order():
            LOGGER.warning(
                "Stream: %s ignoring saved resume position: it belongs to a different order "
                "('%s', expected '%s'). Doing a full load.",
                self.tap_stream_id, order, self._checkpoint_order())
            return None
        return position

    def _remove_resume_fields(self, state: Dict) -> bool:
        """Removes this stream's resume fields from `state` in place and
        returns whether anything was removed. A bookmark left empty by the
        removal is dropped, so a finished stream leaves no trace in state."""
        bookmark = self._stream_bookmark(state)
        if bookmark is None:
            return False
        removed = False
        for field in (RESUME_AFTER_KEY, RESUME_ORDER_KEY):
            if field in bookmark:
                del bookmark[field]
                removed = True
        if removed and not bookmark:
            del state['bookmarks'][self.tap_stream_id]
        return removed

    def _emit_checkpoint(self, run: _CheckpointRun) -> None:
        """Emits STATE with the position of the last completed page.

        Built from the start-of-stream snapshot so only this stream's resume
        fields differ from what the stream started with.
        """
        emitted = copy.deepcopy(run.snapshot)
        if not isinstance(emitted.get('bookmarks'), dict):
            emitted['bookmarks'] = {}
        bookmark = emitted['bookmarks'].get(self.tap_stream_id)
        if not isinstance(bookmark, dict):
            bookmark = emitted['bookmarks'][self.tap_stream_id] = {}
        bookmark[RESUME_AFTER_KEY] = run.last_key
        bookmark[RESUME_ORDER_KEY] = self._checkpoint_order()
        write_state(emitted)
        run.written = True

    def _finish_checkpoint(self, state: Dict, run: _CheckpointRun) -> None:
        """Clears the checkpoint from live state and, if one was saved or
        written, emits STATE without it. Used both when a load completes and
        to withdraw a checkpoint that can no longer be trusted."""
        self._remove_resume_fields(state)
        if run.written or run.had_saved:
            emitted = copy.deepcopy(run.snapshot)
            self._remove_resume_fields(emitted)
            write_state(emitted)
            run.written = False
            run.had_saved = False

    # ------------------------------------------------------------------
    # Request building
    # ------------------------------------------------------------------
    def _build_params(self, base_params: Dict, resume_after: Optional[str]) -> Dict:
        """Orders by the primary key and, when resuming, keeps only the rows
        after the saved key. A filter the stream already has is parenthesised
        and AND-ed so `or` inside it cannot widen the resume filter.

        `resume_after` is a validated GUID, which OData takes unquoted.
        """
        key = self.key_properties[0]
        params = dict(base_params)
        params['$orderby'] = f"{key} asc"
        if resume_after:
            resume_filter = f"{key} gt {resume_after}"
            existing = params.get('$filter')
            params['$filter'] = f"({existing}) and {resume_filter}" if existing else resume_filter
        return params

    # ------------------------------------------------------------------
    # Checkpointed sync
    # ------------------------------------------------------------------
    def _sync_with_checkpoints(self, state: Dict, transformer: Transformer, counter) -> None:
        """Reads the entity ordered by its primary key, saving the position
        after every completed page, and clears it when the load completes.

        Anything that makes the checkpoint untrustworthy degrades to the plain
        full load this stream did before checkpoints existed.
        """
        base_params = dict(self.params)
        run = _CheckpointRun(
            snapshot=copy.deepcopy(state),
            resume_after=self._load_resume_position(state),
            had_saved=self._has_resume_fields(state),
        )
        ordered = True

        while True:
            if ordered:
                self.params = self._build_params(base_params, run.resume_after)
                if run.resume_after:
                    LOGGER.info("Stream: %s resuming after %s=%s", self.tap_stream_id,
                                self.key_properties[0], run.resume_after)
            else:
                self.params = dict(base_params)

            try:
                self._read_pages(state, transformer, counter, run, ordered)
                break
            except _RestartAsPlainLoad:
                ordered = False
                run.enabled = False
                run.resume_after = None

        self._finish_checkpoint(state, run)

    def _read_pages(self, state: Dict, transformer: Transformer, counter,
                    run: _CheckpointRun, ordered: bool) -> None:
        """Writes every page, checkpointing after each completed page that is
        followed by another one."""
        pages = self.get_pages()
        page_count = 0
        while True:
            try:
                page = next(pages)
            except StopIteration:
                return
            except QUERY_REJECTED_ERRORS as exc:
                # Only the first request of an ordered read can be a problem
                # with ordering/filtering itself; later failures are real
                # interruptions and must propagate.
                if not ordered or page_count:
                    raise
                LOGGER.warning(
                    "Stream: %s the ordered/filtered query was rejected (%s). "
                    "Falling back to a full load without checkpoints.",
                    self.tap_stream_id, exc)
                raise _RestartAsPlainLoad() from exc
            page_count += 1

            for raw_record in page:
                record = self.normalize_record(raw_record)
                if run.enabled:
                    self._observe_record(state, record, run)
                self._write_record(record, state, transformer, counter)

            # A checkpoint is written only once every record of the page (and
            # anything depending on it) is complete, so it never gets ahead of
            # data not yet written. The last page needs none: the load is done.
            if run.enabled and self.has_next_page and page:
                self._emit_checkpoint(run)

    def _observe_record(self, state: Dict, record: Dict, run: _CheckpointRun) -> None:
        """Runs the order guard on a record. On a violation checkpointing
        stops for this run and any checkpoint is withdrawn; a resumed read
        (which skipped earlier rows) is restarted as a plain full load."""
        try:
            run.observe(record.get(self.key_properties[0]))
        except _OrderViolation as exc:
            LOGGER.warning(
                "Stream: %s stopping checkpoints for this run: %s. Withdrawing any saved "
                "checkpoint.", self.tap_stream_id, exc)
            run.enabled = False
            self._finish_checkpoint(state, run)
            if run.resume_after:
                LOGGER.warning(
                    "Stream: %s restarting as a full load because the resumed read "
                    "can't be trusted.", self.tap_stream_id)
                raise _RestartAsPlainLoad() from exc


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
