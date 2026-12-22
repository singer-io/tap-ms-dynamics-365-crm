import unittest
from unittest.mock import MagicMock, patch, call
import requests
import jsonschema
from singer import Transformer
from tap_ms_dynamics_365_crm.streams.abstracts import (
    BaseStream, IncrementalStream, FullTableStream, SELF_HEAL_SAMPLE_SIZE,
    MAX_FIELDS_PER_PAGE,
)
from tap_ms_dynamics_365_crm.client import AUTH_METHOD_AUTHORIZATION_CODE, AUTH_METHOD_CLIENT_CREDENTIALS
from tap_ms_dynamics_365_crm.exceptions import (
    MSDynamics365CrmAuthenticationError,
    MSDynamics365CrmBadRequestError,
    MSDynamics365CrmForbiddenError,
    MSDynamics365CrmUnauthorizedError,
    MSDynamics365CrmNotFoundError,
    MSDynamics365CrmMethodNotAllowedError,
    MSDynamics365CrmConflictError,
    MSDynamics365CrmRateLimitError,
    MSDynamics365CrmServiceUnavailableError,
    MSDynamics365CrmUnprocessableEntityError,
)


class ConcreteStream(BaseStream):
    """Concrete implementation of BaseStream for testing"""
    def sync(self, state, transformer, parent_obj=None):
        """Minimal implementation of abstract sync method"""
        return {}


class TestBaseStreamCheckAccess(unittest.TestCase):
    """Test BaseStream.check_access functionality"""

    def _make_stream(self, tap_stream_id="competitor", path="competitors"):
        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {}
        client.base_url = "https://org.api.crm.dynamics.com/api/data/v9.2"
        client.auth_method = AUTH_METHOD_CLIENT_CREDENTIALS
        stream = ConcreteStream(client=client)
        stream.tap_stream_id = tap_stream_id
        stream.path = path
        return stream, client

    def test_check_access_returns_true_on_success(self):
        stream, client = self._make_stream()
        client.make_request.return_value = {"value": []}

        self.assertTrue(stream.check_access())
        client.make_request.assert_called_once_with(
            method='GET',
            endpoint="https://org.api.crm.dynamics.com/api/data/v9.2/competitors",
            params={'$top': SELF_HEAL_SAMPLE_SIZE},
            headers={'Prefer': 'odata.include-annotations="*"'},
        )

    def test_check_access_captures_live_sample_keys_from_response(self):
        """check_access() samples the multi-row response it already
        requests for access verification, so add_missing_schema_fields_from_sample()
        can later compare it against the discovered schema, and infer a
        schema for any gap from the sampled value (`live_sample_record`)."""
        stream, client = self._make_stream()
        client.make_request.return_value = {
            "value": [{
                "name": "Acme",
                "aug_bezoekfrequentie@OData.Community.Display.V1.FormattedValue": "3",
            }]
        }

        self.assertTrue(stream.check_access())
        self.assertEqual(
            stream.live_sample_keys,
            {"name", "aug_bezoekfrequentie_odata_community_display_v1_formatted_value"},
        )
        self.assertEqual(
            stream.live_sample_record,
            {"name": "Acme", "aug_bezoekfrequentie_odata_community_display_v1_formatted_value": "3"},
        )

    def test_check_access_merges_keys_across_every_sampled_row(self):
        """A field entirely absent from the first row (not just null, but
        missing the key altogether) must still be captured if a later
        sampled row has it -- the gap this fixes: self-heal previously only
        ever saw `records[0]`, so a field null/absent on that one row was
        permanently invisible even if populated elsewhere in the table."""
        stream, client = self._make_stream()
        client.make_request.return_value = {
            "value": [
                {"name": "Acme"},
                {"name": "Globex", "surprise_field": "only on row 2"},
            ]
        }

        self.assertTrue(stream.check_access())
        self.assertEqual(stream.live_sample_keys, {"name", "surprise_field"})
        self.assertEqual(
            stream.live_sample_record,
            {"name": "Acme", "surprise_field": "only on row 2"},
        )

    def test_check_access_prefers_first_non_null_value_across_sample(self):
        """A field that's null on an earlier sampled row but has a real
        value on a later one gets that real value, not `None` -- so
        add_missing_schema_fields_from_sample()'s type inference isn't
        defeated by an unlucky null on the first row."""
        stream, client = self._make_stream()
        client.make_request.return_value = {
            "value": [
                {"surprise_int": None},
                {"surprise_int": 42},
                {"surprise_int": 7},
            ]
        }

        self.assertTrue(stream.check_access())
        self.assertEqual(stream.live_sample_record["surprise_int"], 42)

    def test_check_access_halves_sample_size_and_retries_on_sandbox_message_size_exceeded(self):
        """A 0x8004029b (SandboxMessageSizeExceeded) error on the wider
        SELF_HEAL_SAMPLE_SIZE probe retries with a halved `$top` instead of
        misclassifying the stream as inaccessible -- the probe is still
        just checking access, not proof of a permission problem."""
        stream, client = self._make_stream()
        sandbox_error = MSDynamics365CrmBadRequestError(
            "HTTP-error-code: 400, Error Code: 0x8004029b, "
            "Error: SandboxMessageSizeExceeded"
        )
        client.make_request.side_effect = [
            sandbox_error,
            {"value": [{"name": "Acme"}]},
        ]

        self.assertTrue(stream.check_access())
        self.assertEqual(client.make_request.call_count, 2)
        retried_params = client.make_request.call_args_list[1][1]['params']
        self.assertEqual(retried_params, {'$top': SELF_HEAL_SAMPLE_SIZE // 2})
        self.assertEqual(stream.live_sample_record, {"name": "Acme"})

    def test_check_access_reraises_sandbox_error_once_sample_size_floor_reached(self):
        """Once the sample size can no longer be halved (MIN_PAGESIZE), a
        persisting SandboxMessageSizeExceeded error is re-raised instead of
        excluding the stream: this is an inconclusive response-size
        problem, not proof the entity is inaccessible."""
        stream, client = self._make_stream()
        sandbox_error = MSDynamics365CrmBadRequestError(
            "HTTP-error-code: 400, Error Code: 0x8004029b, "
            "Error: SandboxMessageSizeExceeded"
        )
        client.make_request.side_effect = sandbox_error

        with patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.error') as error:
            with self.assertRaises(MSDynamics365CrmBadRequestError):
                stream.check_access()

        error.assert_called_once()
        self.assertIn(
            "even the smallest sample", error.call_args[0][0]
        )
        # Keeps retrying down to MIN_PAGESIZE=1 before giving up.
        last_params = client.make_request.call_args_list[-1][1]['params']
        self.assertEqual(last_params, {'$top': 1})

    def test_check_access_leaves_live_sample_keys_empty_when_no_records(self):
        """An empty result set (e.g. a table with no rows yet) leaves
        live_sample_keys empty instead of raising -- there's simply nothing
        to reconcile the schema against."""
        stream, client = self._make_stream()
        client.make_request.return_value = {"value": []}

        self.assertTrue(stream.check_access())
        self.assertEqual(stream.live_sample_keys, set())
        self.assertEqual(stream.live_sample_record, {})

    def test_check_access_returns_false_on_forbidden(self):
        stream, client = self._make_stream(tap_stream_id="some_entity")
        client.make_request.side_effect = MSDynamics365CrmForbiddenError(
            "HTTP-error-code: 403, Error: Forbidden."
        )

        self.assertFalse(stream.check_access())

    def test_check_access_logs_retrieve_multiple_permission_denial(self):
        stream, client = self._make_stream(
            tap_stream_id="governanceconfiguration", path="governanceconfigurations"
        )
        error_message = (
            "HTTP-error-code: 400, Error Code: 0x80040265, Error: "
            "AuthenticatedUserId test-user does not have access to invoke "
            "RetrieveMultiple on the Entity governanceconfiguration."
        )
        client.make_request.side_effect = MSDynamics365CrmBadRequestError(error_message)

        with patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.warning') as warning:
            self.assertFalse(stream.check_access())

        warning.assert_called_once_with(
            "Unauthorized Stream: %s, excluding from catalog. "
            "Credentials do not have access to invoke RetrieveMultiple. "
            "HTTP-Error-Message: '%s'",
            "governanceconfiguration",
            error_message,
        )

    def test_check_access_excludes_bare_caller_not_allowed_message(self):
        stream, client = self._make_stream(tap_stream_id="unstructuredfilesearchentity")
        client.make_request.side_effect = MSDynamics365CrmBadRequestError(
            "HTTP-error-code: 400, Error Code: 0x80040265, Error: "
            "Caller is not allowed to perform this operation"
        )

        self.assertFalse(stream.check_access())

    def test_check_access_does_not_mislabel_other_bad_requests_as_permission_denials(self):
        """These Bad Request messages don't match either known permission-denial
        signature, so they fall through to the generic 'unrecognized' warning
        rather than the specific RetrieveMultiple-denial message."""
        messages = [
            "HTTP-error-code: 400, Error Code: 0x80040265, Error: Custom validation failed.",
            "HTTP-error-code: 400, Error Code: 0x80040265, Error: "
            "The caller is not allowed to perform this operation.",
            "HTTP-error-code: 400, Error Code: 0x80000000, Error: "
            "AuthenticatedUserId test-user does not have access to invoke RetrieveMultiple.",
        ]
        for error_message in messages:
            with self.subTest(error_message=error_message):
                stream, client = self._make_stream()
                client.make_request.side_effect = MSDynamics365CrmBadRequestError(error_message)

                with patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.warning') as warning:
                    self.assertFalse(stream.check_access())

                warning.assert_called_once_with(
                    "Stream: %s excluded from catalog due to an unrecognized Bad "
                    "Request error. HTTP-Error-Message: '%s'",
                    stream.tap_stream_id,
                    error_message,
                )

    def test_check_access_excludes_not_found_errors(self):
        """404s (e.g. an EntitySetName casing mismatch) must not abort
        discovery for the rest of the catalog; the stream is excluded."""
        stream, client = self._make_stream(
            tap_stream_id="attributepicklistvalue", path="attributepicklistvalues"
        )
        client.make_request.side_effect = MSDynamics365CrmNotFoundError(
            "HTTP-error-code: 404, Error Code: 0x80060888, Error: Resource not found "
            "for the segment 'AttributePicklistValues'."
        )

        with patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.warning') as warning:
            self.assertFalse(stream.check_access())

        warning.assert_called_once()

    def test_check_access_excludes_method_not_allowed_errors(self):
        stream, client = self._make_stream(tap_stream_id="some_entity")
        client.make_request.side_effect = MSDynamics365CrmMethodNotAllowedError(
            "HTTP-error-code: 405, Error: Method Not Allowed."
        )

        with patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.warning') as warning:
            self.assertFalse(stream.check_access())

        warning.assert_called_once()

    def test_check_access_excludes_unrelated_http_errors(self):
        """Any MSDynamics365CrmError subclass not already given a specific
        branch above (e.g. 409 Conflict) still results in exclusion with
        a logged warning instead of a crash."""
        stream, client = self._make_stream(tap_stream_id="some_entity")
        client.make_request.side_effect = MSDynamics365CrmConflictError(
            "HTTP-error-code: 409, Error: Conflict."
        )

        with patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.warning') as warning:
            self.assertFalse(stream.check_access())

        warning.assert_called_once()

    def test_check_access_propagates_authentication_failures(self):
        """A failure to acquire/refresh an access token means the credentials
        themselves are broken for every subsequent request, not just this
        one entity -- it must be logged as an error and re-raised rather
        than silently excluding the stream."""
        stream, client = self._make_stream(tap_stream_id="some_entity")
        client.make_request.side_effect = MSDynamics365CrmAuthenticationError(
            "Failed to acquire access token using client_credentials. "
            "error=invalid_client, description=AADSTS7000215: Invalid client secret is provided."
        )

        with patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.error') as error_log, \
             patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.warning') as warning_log:
            with self.assertRaises(MSDynamics365CrmAuthenticationError):
                stream.check_access()

        error_log.assert_called_once()
        warning_log.assert_not_called()

    def test_check_access_propagates_401_unauthorized(self):
        """A 401 from a live API call means the current token is no longer
        valid for any request, not just this entity -- it must propagate
        rather than being excluded like a per-entity permission error."""
        stream, client = self._make_stream(tap_stream_id="some_entity")
        client.make_request.side_effect = MSDynamics365CrmUnauthorizedError(
            "HTTP-error-code: 401, Error: Unauthorized. The access token is missing, expired, or invalid."
        )

        with patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.error') as error_log, \
             patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.warning') as warning_log:
            with self.assertRaises(MSDynamics365CrmUnauthorizedError):
                stream.check_access()

        error_log.assert_called_once()
        warning_log.assert_not_called()

    def test_check_access_propagates_retryable_transport_errors(self):
        """Transport-level failures (connection errors, timeouts) that
        survive the client's own retry/backoff mean the check was
        inconclusive, not that the entity is inaccessible -- they must
        propagate (logged as an error) rather than silently exclude the
        stream, which would otherwise produce an incomplete-looking-complete
        catalog."""
        for transport_exc in (
            requests.exceptions.ConnectionError("Connection aborted"),
            requests.exceptions.Timeout("Request timed out"),
            requests.exceptions.ChunkedEncodingError("Connection broken"),
            ConnectionResetError("Connection reset by peer"),
        ):
            with self.subTest(exception=type(transport_exc).__name__):
                stream, client = self._make_stream(tap_stream_id="some_entity")
                client.make_request.side_effect = transport_exc

                with patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.error') as error_log, \
                     patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.warning') as warning_log:
                    with self.assertRaises(type(transport_exc)):
                        stream.check_access()

                error_log.assert_called_once()
                warning_log.assert_not_called()

    def test_check_access_propagates_retryable_backoff_http_errors(self):
        """429/5xx responses that exhaust the client's own backoff retries
        are inconclusive, not a definitive 'this entity is inaccessible'
        answer -- they must propagate rather than exclude the stream."""
        for backoff_exc in (
            MSDynamics365CrmRateLimitError("HTTP-error-code: 429, Error: Too many requests."),
            MSDynamics365CrmServiceUnavailableError("HTTP-error-code: 503, Error: Service unavailable."),
        ):
            with self.subTest(exception=type(backoff_exc).__name__):
                stream, client = self._make_stream(tap_stream_id="some_entity")
                client.make_request.side_effect = backoff_exc

                with patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.error') as error_log, \
                     patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.warning') as warning_log:
                    with self.assertRaises(type(backoff_exc)):
                        stream.check_access()

                error_log.assert_called_once()
                warning_log.assert_not_called()

    def test_check_access_excludes_unprocessable_entity_error(self):
        """422 is a semantic/validation response about this specific
        request, not a transient failure -- unlike the MSDynamics365CrmBackoffError
        family, it is not retried by the client and still results in the
        stream being excluded rather than propagated."""
        stream, client = self._make_stream(tap_stream_id="some_entity")
        client.make_request.side_effect = MSDynamics365CrmUnprocessableEntityError(
            "HTTP-error-code: 422, Error: Unprocessable entity."
        )

        with patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.warning') as warning:
            self.assertFalse(stream.check_access())

        warning.assert_called_once()

    def test_check_access_propagates_non_http_errors(self):
        """A bug in check_access() itself (or any error unrelated to HTTP/
        transport) must propagate rather than being silently swallowed as
        an excluded stream, so real defects aren't hidden."""
        stream, client = self._make_stream(tap_stream_id="some_entity")
        client.make_request.side_effect = TypeError("unexpected programming error")

        with patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.warning') as warning:
            with self.assertRaises(TypeError):
                stream.check_access()

        warning.assert_not_called()


class TestAddMissingSchemaFieldsFromSample(unittest.TestCase):
    """Test BaseStream.add_missing_schema_fields_from_sample, which
    self-heals the schema against fields a live record actually contains
    but the static AttributeType-driven schema (build_schema()) didn't
    produce -- the gap behind the Integer/BigInt/Decimal/Double ticket."""

    def _make_stream(self):
        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {}
        stream = ConcreteStream(client=client)
        stream.tap_stream_id = "account"
        return stream

    def test_adds_field_present_in_sample_but_missing_from_schema(self):
        stream = self._make_stream()
        stream.schema = {'properties': {'name': {'type': ['null', 'string']}}}
        stream.live_sample_keys = {
            'name', 'aug_bezoekfrequentie_odata_community_display_v1_formatted_value',
        }
        stream.live_sample_record = {
            'aug_bezoekfrequentie_odata_community_display_v1_formatted_value': '3',
        }

        added = stream.add_missing_schema_fields_from_sample()

        self.assertEqual(
            added, {'aug_bezoekfrequentie_odata_community_display_v1_formatted_value'}
        )
        self.assertEqual(
            stream.schema['properties']['aug_bezoekfrequentie_odata_community_display_v1_formatted_value'],
            {'type': ['null', 'string']},
        )
        # Existing properties are untouched.
        self.assertEqual(stream.schema['properties']['name'], {'type': ['null', 'string']})

    def test_returns_empty_set_and_does_not_log_when_nothing_missing(self):
        stream = self._make_stream()
        stream.schema = {'properties': {'name': {'type': ['null', 'string']}}}
        stream.live_sample_keys = {'name'}

        with patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.warning') as warning:
            added = stream.add_missing_schema_fields_from_sample()

        self.assertEqual(added, set())
        warning.assert_not_called()

    def test_logs_added_fields_with_stream_id_and_names(self):
        stream = self._make_stream()
        stream.schema = {'properties': {}}
        stream.live_sample_keys = {'surprise_field'}

        with patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.warning') as warning:
            stream.add_missing_schema_fields_from_sample()

        warning.assert_called_once_with(
            "Stream: %s -- live response included field(s) not present in "
            "the discovered schema; added automatically with a type "
            "inferred from the sampled value so no data is silently "
            "dropped or corrupted: %s",
            "account", ['surprise_field'],
        )

    def test_no_live_sample_keys_returns_none_and_adds_nothing(self):
        """A stream check_access() never sampled a record for (e.g. an
        empty table) leaves the schema untouched and returns None -- the
        caller (get_streams()) distinguishes this from "validated, nothing
        missing" (which returns an empty set) to log a single end-of-run
        summary instead of logging here per stream."""
        stream = self._make_stream()
        stream.schema = {'properties': {'name': {'type': ['null', 'string']}}}

        with patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.warning') as warning, \
             patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.info') as info:
            added = stream.add_missing_schema_fields_from_sample()

        self.assertIsNone(added)
        self.assertEqual(list(stream.schema['properties'].keys()), ['name'])
        warning.assert_not_called()
        info.assert_not_called()

    def test_ignores_odata_protocol_envelope_keys(self):
        """'@odata.etag' (present on every Dataverse record) and
        '@odata.type' normalize to real-looking field names but are OData
        protocol artifacts, not Dataverse attributes -- they must never be
        "discovered" as a missing schema field."""
        stream = self._make_stream()
        stream.schema = {'properties': {'name': {'type': ['null', 'string']}}}
        stream.live_sample_keys = {'name', 'odata_etag', 'odata_type'}

        with patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.warning') as warning:
            added = stream.add_missing_schema_fields_from_sample()

        self.assertEqual(added, set())
        self.assertNotIn('odata_etag', stream.schema['properties'])
        self.assertNotIn('odata_type', stream.schema['properties'])
        warning.assert_not_called()

    def test_ignores_odata_protocol_keys_while_still_adding_genuine_gaps(self):
        """A genuine missing field is still added even when '@odata.etag'
        is also present in the same sample."""
        stream = self._make_stream()
        stream.schema = {'properties': {'name': {'type': ['null', 'string']}}}
        stream.live_sample_keys = {'name', 'odata_etag', 'surprise_field'}

        added = stream.add_missing_schema_fields_from_sample()

        self.assertEqual(added, {'surprise_field'})
        self.assertIn('surprise_field', stream.schema['properties'])

    def test_ignores_fields_in_ignored_fields(self):
        """A field deliberately left out of the schema (e.g. an Image
        blob column -- see streams.py:BLOB_ATTRIBUTE_TYPES) and recorded in
        `ignored_fields` must never be resurrected just because a live
        sample happens to return it."""
        stream = self._make_stream()
        stream.schema = {'properties': {'name': {'type': ['null', 'string']}}}
        stream.ignored_fields = {'entityimage'}
        stream.live_sample_keys = {'name', 'entityimage'}

        with patch('tap_ms_dynamics_365_crm.streams.abstracts.LOGGER.warning') as warning:
            added = stream.add_missing_schema_fields_from_sample()

        self.assertEqual(added, set())
        self.assertNotIn('entityimage', stream.schema['properties'])
        warning.assert_not_called()

    def test_ignores_ignored_fields_while_still_adding_genuine_gaps(self):
        """A genuine missing field is still added even when an
        `ignored_fields` entry is also present in the same sample."""
        stream = self._make_stream()
        stream.schema = {'properties': {'name': {'type': ['null', 'string']}}}
        stream.ignored_fields = {'entityimage'}
        stream.live_sample_keys = {'name', 'entityimage', 'surprise_field'}

        added = stream.add_missing_schema_fields_from_sample()

        self.assertEqual(added, {'surprise_field'})
        self.assertIn('surprise_field', stream.schema['properties'])
        self.assertNotIn('odata_etag', stream.schema['properties'])

    def test_infers_schema_from_sampled_value_instead_of_defaulting_to_string(self):
        """A self-healed field's schema is inferred from its actual sampled
        value (`live_sample_record`, populated by check_access()) rather
        than always being a generic string -- otherwise singer.Transformer
        would corrupt a non-string value once synced (see
        _infer_schema_for_sample_value())."""
        stream = self._make_stream()
        stream.schema = {'properties': {}}
        stream.live_sample_keys = {
            'surprise_int', 'surprise_float', 'surprise_bool', 'surprise_object',
            'surprise_array', 'surprise_string', 'surprise_null',
        }
        stream.live_sample_record = {
            'surprise_int': 42,
            'surprise_float': 3.14,
            'surprise_bool': True,
            'surprise_object': {'a': 1},
            'surprise_array': [1, 2],
            'surprise_string': 'hello',
            'surprise_null': None,
        }

        stream.add_missing_schema_fields_from_sample()

        properties = stream.schema['properties']
        self.assertEqual(properties['surprise_int'], {'type': ['null', 'integer']})
        self.assertEqual(properties['surprise_float'], {'type': ['null', 'number']})
        self.assertEqual(properties['surprise_bool'], {'type': ['null', 'boolean']})
        self.assertEqual(properties['surprise_object'], {'type': ['null', 'object']})
        self.assertEqual(properties['surprise_array'], {'type': ['null', 'array'], 'items': {}})
        self.assertEqual(properties['surprise_string'], {'type': ['null', 'string']})
        # A null sample value carries no type information, so it falls
        # back to the unconstrained unknown-type schema instead of
        # guessing a nullable string.
        self.assertEqual(properties['surprise_null'], BaseStream._UNKNOWN_TYPE_SCHEMA)

    def test_infers_schema_defaults_to_unknown_type_when_value_not_sampled(self):
        """When `live_sample_record` has no entry for a missing field (e.g.
        a caller that only set `live_sample_keys` directly), the fallback
        remains the unconstrained unknown-type schema, not a guessed
        nullable string."""
        stream = self._make_stream()
        stream.schema = {'properties': {}}
        stream.live_sample_keys = {'surprise_field'}

        stream.add_missing_schema_fields_from_sample()

        self.assertEqual(
            stream.schema['properties']['surprise_field'], BaseStream._UNKNOWN_TYPE_SCHEMA
        )

    def test_self_healed_numeric_and_object_fields_survive_transformation(self):
        """End-to-end regression test for the data-corruption this fixes:
        previously, every self-healed field got a nullable-string schema,
        so singer.Transformer stringified a sampled integer (42 -> '42')
        and a sampled nested object (-> its Python repr string), silently
        losing their real type/structure once synced."""
        stream = self._make_stream()
        stream.schema = {'properties': {}}
        stream.live_sample_keys = {'surprise_int', 'surprise_object'}
        stream.live_sample_record = {
            'surprise_int': 42,
            'surprise_object': {'nested': 'value'},
        }

        stream.add_missing_schema_fields_from_sample()

        full_schema = {'type': 'object', 'properties': stream.schema['properties']}
        with Transformer() as transformer:
            transformed = transformer.transform(
                {'surprise_int': 42, 'surprise_object': {'nested': 'value'}}, full_schema,
            )

        self.assertEqual(transformed['surprise_int'], 42)
        self.assertEqual(transformed['surprise_object'], {'nested': 'value'})


class TestInferSchemaForSampleValue(unittest.TestCase):
    """Test BaseStream._infer_schema_for_sample_value, the type-inference
    helper add_missing_schema_fields_from_sample() uses so a self-healed
    field's schema matches its actual sampled value instead of always
    being a generic (and, for non-string values, data-corrupting) string."""

    def test_bool_infers_boolean(self):
        self.assertEqual(
            BaseStream._infer_schema_for_sample_value(True), {'type': ['null', 'boolean']}
        )
        self.assertEqual(
            BaseStream._infer_schema_for_sample_value(False), {'type': ['null', 'boolean']}
        )

    def test_int_infers_integer(self):
        self.assertEqual(
            BaseStream._infer_schema_for_sample_value(42), {'type': ['null', 'integer']}
        )

    def test_bool_checked_before_int_since_bool_is_an_int_subclass(self):
        """`isinstance(True, int)` is True in Python, so bool must be
        checked first or every boolean sample would be misinferred as an
        integer."""
        self.assertNotEqual(
            BaseStream._infer_schema_for_sample_value(True), {'type': ['null', 'integer']}
        )

    def test_float_infers_number(self):
        self.assertEqual(
            BaseStream._infer_schema_for_sample_value(3.14), {'type': ['null', 'number']}
        )

    def test_str_infers_string(self):
        self.assertEqual(
            BaseStream._infer_schema_for_sample_value('hello'), {'type': ['null', 'string']}
        )

    def test_dict_infers_unconstrained_object(self):
        self.assertEqual(
            BaseStream._infer_schema_for_sample_value({'a': 1}), {'type': ['null', 'object']}
        )

    def test_list_infers_array_with_empty_items_schema(self):
        """An `items` key is required: singer.Transformer raises a KeyError
        on an array schema that omits it."""
        self.assertEqual(
            BaseStream._infer_schema_for_sample_value([1, 2]),
            {'type': ['null', 'array'], 'items': {}},
        )

    def test_none_falls_back_to_unknown_type_schema(self):
        """A `None` sample carries no type information at all -- unlike a
        guessed nullable string, which a later non-string value for the
        same field would violate, the unconstrained unknown-type schema
        accepts whatever value eventually shows up."""
        self.assertEqual(
            BaseStream._infer_schema_for_sample_value(None), BaseStream._UNKNOWN_TYPE_SCHEMA
        )

    def test_unknown_type_schema_validates_any_value_under_strict_jsonschema(self):
        """Regression test for the schema-contract bug this fixes: a plain
        JSON Schema validator rejects a non-string value (e.g. an int)
        against a guessed `{'type': ['null', 'string']}`, but every JSON
        value type validates against `_UNKNOWN_TYPE_SCHEMA`."""
        schema = {
            'type': 'object',
            'properties': {'surprise': BaseStream._UNKNOWN_TYPE_SCHEMA},
        }
        for value in (42, 3.14, True, 'hello', {'a': 1}, [1, 2], None):
            with self.subTest(value=value):
                jsonschema.validate({'surprise': value}, schema)

    def test_unknown_type_schema_passes_values_through_transformer_unchanged(self):
        """singer.Transformer must not coerce a value against
        `_UNKNOWN_TYPE_SCHEMA` the way it would against a guessed
        nullable-string schema (e.g. stringifying an int)."""
        schema = {
            'type': 'object',
            'properties': {'surprise': BaseStream._UNKNOWN_TYPE_SCHEMA},
        }
        with Transformer() as transformer:
            for value in (42, 3.14, True, 'hello', {'a': 1}, [1, 2], None):
                with self.subTest(value=value):
                    transformed = transformer.transform({'surprise': value}, schema)
                    self.assertEqual(transformed['surprise'], value)




class TestBaseStreamPagination(unittest.TestCase):
    """Test pagination behavior in BaseStream.get_records"""


    def test_get_records_with_pagination_clears_params(self):
        """Test that pagination follows @odata.nextLink and clears params"""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000

        first_page_response = {
            'value': [
                {'id': '1', 'name': 'Record 1'},
                {'id': '2', 'name': 'Record 2'}
            ],
            '@odata.nextLink': 'https://api.example.com/data?$skiptoken=abc123'
        }
        second_page_response = {
            'value': [
                {'id': '3', 'name': 'Record 3'},
                {'id': '4', 'name': 'Record 4'}
            ]
        }

        mock_client.make_request.side_effect = [first_page_response, second_page_response]
        stream = ConcreteStream(client=mock_client)
        stream.url_endpoint = 'https://api.example.com/data'
        stream.params = {'$filter': 'status eq active', '$orderby': 'name asc'}
        stream.data_key = 'value'

        records = list(stream.get_records())
        self.assertEqual(len(records), 4)
        self.assertEqual(records[0]['id'], '1')
        self.assertEqual(records[1]['id'], '2')
        self.assertEqual(records[2]['id'], '3')
        self.assertEqual(records[3]['id'], '4')
        self.assertEqual(mock_client.make_request.call_count, 2)

        first_call = mock_client.make_request.call_args_list[0]
        self.assertEqual(first_call[0][0], 'GET')
        self.assertEqual(first_call[0][1], 'https://api.example.com/data')
        self.assertEqual(first_call[1]['params'], {'$filter': 'status eq active', '$orderby': 'name asc'})

        second_call = mock_client.make_request.call_args_list[1]
        self.assertEqual(second_call[0][0], 'GET')
        self.assertEqual(second_call[0][1], 'https://api.example.com/data?$skiptoken=abc123')
        self.assertEqual(second_call[1]['params'], {})

    def test_get_records_single_page_no_nextlink(self):
        """Test get_records with single page (no @odata.nextLink)"""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000

        response = {
            'value': [
                {'id': '1', 'name': 'Record 1'},
                {'id': '2', 'name': 'Record 2'}
            ]
        }

        mock_client.make_request.return_value = response

        stream = ConcreteStream(client=mock_client)
        stream.url_endpoint = 'https://api.example.com/data'
        stream.params = {'$top': '100'}
        stream.data_key = 'value'

        records = list(stream.get_records())

        self.assertEqual(len(records), 2)
        self.assertEqual(mock_client.make_request.call_count, 1)

    def test_get_records_empty_response(self):
        """Test get_records with empty response"""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000

        response = {'value': []}
        mock_client.make_request.return_value = response

        stream = ConcreteStream(client=mock_client)
        stream.url_endpoint = 'https://api.example.com/data'
        stream.data_key = 'value'

        records = list(stream.get_records())

        self.assertEqual(len(records), 0)
        self.assertEqual(mock_client.make_request.call_count, 1)

    def test_get_records_multiple_pages(self):
        """Test get_records with multiple pages of pagination"""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000

        page1 = {
            'value': [{'id': '1'}],
            '@odata.nextLink': 'https://api.example.com/page2'
        }
        page2 = {
            'value': [{'id': '2'}],
            '@odata.nextLink': 'https://api.example.com/page3'
        }
        page3 = {
            'value': [{'id': '3'}],
            '@odata.nextLink': 'https://api.example.com/page4'
        }
        page4 = {
            'value': [{'id': '4'}]
        }

        mock_client.make_request.side_effect = [page1, page2, page3, page4]

        stream = ConcreteStream(client=mock_client)
        stream.url_endpoint = 'https://api.example.com/data'
        stream.params = {'$orderby': 'id'}
        stream.data_key = 'value'

        records = list(stream.get_records())
        self.assertEqual(len(records), 4)
        self.assertEqual(mock_client.make_request.call_count, 4)
        calls = mock_client.make_request.call_args_list
        self.assertEqual(calls[0][1]['params'], {'$orderby': 'id'})
        self.assertEqual(calls[1][1]['params'], {})
        self.assertEqual(calls[2][1]['params'], {})
        self.assertEqual(calls[3][1]['params'], {})

    def test_get_records_uses_custom_data_key(self):
        """Test get_records respects custom data_key"""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000
        response = {
            'results': [
                {'id': '1'},
                {'id': '2'}
            ]
        }
        mock_client.make_request.return_value = response
        stream = ConcreteStream(client=mock_client)
        stream.url_endpoint = 'https://api.example.com/data'
        stream.data_key = 'results'
        records = list(stream.get_records())
        self.assertEqual(len(records), 2)

    def test_get_records_normalizes_annotation_keys_and_preserves_base_lookup_prefix(self):
        """get_records() must normalize raw Dataverse `@...` annotation
        keys (lowercased/underscored suffix, leading `_` stripped, since
        they're new fields) so they match the normalized schema property
        names build_schema() generates, while leaving the base lookup
        `_value` attribute's prefix untouched (an existing field that may
        already be selected)."""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000
        response = {
            'value': [{
                '_ownerid_value': 'guid-1',
                '_ownerid_value@OData.Community.Display.V1.FormattedValue': 'Jane Doe',
                '_ownerid_value@Microsoft.Dynamics.CRM.lookuplogicalname': 'systemuser',
                'territorycode': 1,
                'territorycode@OData.Community.Display.V1.FormattedValue': 'Northeast',
            }]
        }
        mock_client.make_request.return_value = response
        stream = ConcreteStream(client=mock_client)
        stream.url_endpoint = 'https://api.example.com/data'
        stream.data_key = 'value'

        records = list(stream.get_records())

        self.assertEqual(records, [{
            '_ownerid_value': 'guid-1',
            'ownerid_value_odata_community_display_v1_formatted_value': 'Jane Doe',
            'ownerid_value_microsoft_dynamics_crm_lookuplogicalname': 'systemuser',
            'territorycode': 1,
            'territorycode_odata_community_display_v1_formatted_value': 'Northeast',
        }])

    def test_get_records_missing_data_key(self):
        """Test get_records when data_key is missing from response"""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000
        response = {'other_field': 'some_value'}
        mock_client.make_request.return_value = response
        stream = ConcreteStream(client=mock_client)
        stream.url_endpoint = 'https://api.example.com/data'
        stream.data_key = 'value'
        records = list(stream.get_records())
        self.assertEqual(len(records), 0)

    def test_get_records_preserves_headers(self):
        """Test that get_records passes headers to make_request"""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000
        response = {'value': [{'id': '1'}]}
        mock_client.make_request.return_value = response
        stream = ConcreteStream(client=mock_client)
        stream.url_endpoint = 'https://api.example.com/data'
        stream.headers = {
            'Accept': 'application/json',
            'Prefer': 'odata.maxpagesize=100'
        }
        stream.data_key = 'value'
        records = list(stream.get_records())
        call_kwargs = mock_client.make_request.call_args[1]
        self.assertEqual(call_kwargs['headers'], {
            'Accept': 'application/json',
            'Prefer': 'odata.maxpagesize=100'
        })

    def test_get_records_halves_pagesize_and_retries_on_sandbox_message_size_exceeded(self):
        """A 0x8004029b (SandboxMessageSizeExceeded) error retries the same
        request with a halved page size and an updated Prefer header,
        instead of failing the sync."""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000
        sandbox_error = MSDynamics365CrmBadRequestError(
            "HTTP-error-code: 400, Error Code: 0x8004029b, "
            "Error: SandboxMessageSizeExceeded"
        )
        mock_client.make_request.side_effect = [
            sandbox_error,
            {'value': [{'id': '1'}]},
        ]

        stream = ConcreteStream(client=mock_client)
        stream.tap_stream_id = 'annotation'
        stream.url_endpoint = 'https://api.example.com/data'
        stream.page_size = 100
        stream.headers = {'Accept': 'application/json'}

        records = list(stream.get_records())

        self.assertEqual(records, [{'id': '1'}])
        self.assertEqual(stream.page_size, 50)
        self.assertEqual(mock_client.make_request.call_count, 2)
        retried_headers = mock_client.make_request.call_args_list[1][1]['headers']
        self.assertIn('odata.maxpagesize=50', retried_headers['Prefer'])

    def test_get_records_reraises_sandbox_error_once_pagesize_floor_reached(self):
        """Once page_size can no longer be halved, a persisting
        SandboxMessageSizeExceeded error is raised rather than retried
        forever."""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000
        sandbox_error = MSDynamics365CrmBadRequestError(
            "HTTP-error-code: 400, Error Code: 0x8004029b, "
            "Error: SandboxMessageSizeExceeded"
        )
        mock_client.make_request.side_effect = sandbox_error

        stream = ConcreteStream(client=mock_client)
        stream.url_endpoint = 'https://api.example.com/data'
        stream.page_size = 1

        with self.assertRaises(MSDynamics365CrmBadRequestError):
            list(stream.get_records())

        self.assertEqual(stream.page_size, 1)

    def test_get_records_reraises_sandbox_error_on_continuation_request(self):
        """A SandboxMessageSizeExceeded error raised on a request that
        followed an @odata.nextLink must be re-raised, not retried with a
        halved page size: Dataverse requires the original page size to be
        retained for the lifetime of the paged query."""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000
        sandbox_error = MSDynamics365CrmBadRequestError(
            "HTTP-error-code: 400, Error Code: 0x8004029b, "
            "Error: SandboxMessageSizeExceeded"
        )
        first_page_response = {
            'value': [{'id': '1'}],
            '@odata.nextLink': 'https://api.example.com/data?$skiptoken=abc123'
        }
        mock_client.make_request.side_effect = [first_page_response, sandbox_error]

        stream = ConcreteStream(client=mock_client)
        stream.url_endpoint = 'https://api.example.com/data'
        stream.page_size = 100

        with self.assertRaises(MSDynamics365CrmBadRequestError):
            list(stream.get_records())

        self.assertEqual(stream.page_size, 100)
        self.assertEqual(mock_client.make_request.call_count, 2)

    def test_get_records_reraises_unrelated_bad_request_errors(self):
        """Bad request errors that aren't SandboxMessageSizeExceeded are
        never retried/halved; they propagate immediately."""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000
        other_error = MSDynamics365CrmBadRequestError(
            "HTTP-error-code: 400, Error Code: 0x80040216, Error: Something else"
        )
        mock_client.make_request.side_effect = other_error

        stream = ConcreteStream(client=mock_client)
        stream.url_endpoint = 'https://api.example.com/data'
        stream.page_size = 100

        with self.assertRaises(MSDynamics365CrmBadRequestError):
            list(stream.get_records())

        self.assertEqual(stream.page_size, 100)
        mock_client.make_request.assert_called_once()

    def test_get_records_reraises_malformed_request_url_with_enriched_message_on_continuation(self):
        """A 'Bad request. The request URL or body is invalid or
        malformed.' error raised on a continuation request (following
        @odata.nextLink) is still propagated -- not swallowed -- since
        silently ending pagination would report sync success while
        quietly dropping the remaining rows on every future sync. The
        re-raised error adds stream/context info to aid investigation."""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000
        malformed_url_error = MSDynamics365CrmBadRequestError(
            "HTTP-error-code: 400, Error: Bad request. The request URL or "
            "body is invalid or malformed."
        )
        first_page_response = {
            'value': [{'id': '1'}],
            '@odata.nextLink': 'https://api.example.com/data?$skiptoken=abc123'
        }
        mock_client.make_request.side_effect = [first_page_response, malformed_url_error]

        stream = ConcreteStream(client=mock_client)
        stream.tap_stream_id = 'msdyn_solutioncomponentsummaries'
        stream.url_endpoint = 'https://api.example.com/data'
        stream.page_size = 100

        with self.assertRaises(MSDynamics365CrmBadRequestError) as ctx:
            list(stream.get_records())

        self.assertIn('msdyn_solutioncomponentsummaries', str(ctx.exception))
        self.assertEqual(mock_client.make_request.call_count, 2)

    def test_get_records_reraises_malformed_request_url_on_initial_request(self):
        """The same 'malformed URL' error on the *first* request (no
        @odata.nextLink followed yet) is a real bug/config issue, not an
        oversized paging cookie, so it's raised as-is (no added context)."""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000
        malformed_url_error = MSDynamics365CrmBadRequestError(
            "HTTP-error-code: 400, Error: Bad request. The request URL or "
            "body is invalid or malformed."
        )
        mock_client.make_request.side_effect = malformed_url_error

        stream = ConcreteStream(client=mock_client)
        stream.url_endpoint = 'https://api.example.com/data'
        stream.page_size = 100

        with self.assertRaises(MSDynamics365CrmBadRequestError):
            list(stream.get_records())


    def test_build_prefer_header_includes_annotations_and_pagesize(self):
        """build_prefer_header() always requests annotations (needed for
        build_schema()'s synthesized display-value/lookup-name properties)
        alongside the current page size."""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000
        stream = ConcreteStream(client=mock_client)
        stream.page_size = 250

        prefer = stream.build_prefer_header()

        self.assertEqual(prefer, 'odata.include-annotations="*",odata.maxpagesize=250')


class TestBaseStreamHelperMethods(unittest.TestCase):
    """Test helper methods in BaseStream"""

    def test_page_size_defaults_and_overrides(self):
        for config, maximum, expected in (
            ({}, 5000, 5000),
            ({"page_size": 250}, 5000, 250),
            ({}, 500, 500),
            ({"page_size": 1000}, 500, 500),
        ):
            with self.subTest(config=config, maximum=maximum):
                client = MagicMock(max_pagesize=maximum)
                client.config = config
                self.assertEqual(ConcreteStream(client=client).page_size, expected)

    def test_update_header(self):
        """Test update_header method"""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000
        stream = ConcreteStream(client=mock_client)
        original_headers = stream.headers.copy()
        stream.update_header(Prefer='odata.maxpagesize=200', CustomHeader='value')

        for key, value in original_headers.items():
            if key not in ['Prefer', 'CustomHeader']:
                self.assertEqual(stream.headers[key], value)

        self.assertEqual(stream.headers['Prefer'], 'odata.maxpagesize=200')
        self.assertEqual(stream.headers['CustomHeader'], 'value')

    def test_update_params_with_filter(self):
        """Test update_params with filter value"""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000

        stream = ConcreteStream(client=mock_client)
        stream.update_params(
            orderby_key='createdon',
            replication_key='createdon',
            filter_value='2024-01-01T00:00:00Z'
        )

        self.assertEqual(stream.params['$orderby'], 'createdon asc')
        self.assertEqual(stream.params['$filter'], 'createdon ge 2024-01-01T00:00:00Z')

    def test_update_params_without_filter(self):
        """Test update_params without filter value"""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000

        stream = ConcreteStream(client=mock_client)
        stream.update_params(orderby_key='modifiedon')

        self.assertEqual(stream.params['$orderby'], 'modifiedon asc')
        self.assertNotIn('$filter', stream.params)

    def test_is_selected_with_catalog(self):
        """Test is_selected when catalog is set"""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000

        stream = ConcreteStream(client=mock_client)
        stream.catalog = MagicMock()
        stream.metadata = {(): {'selected': True}}

        with patch('tap_ms_dynamics_365_crm.streams.abstracts.metadata') as mock_metadata:
            mock_metadata.get.return_value = True
            result = stream.is_selected()
            self.assertTrue(result)

    def test_is_selected_without_catalog(self):
        """Test is_selected when catalog is not set"""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000

        stream = ConcreteStream(client=mock_client)
        stream.catalog = None

        result = stream.is_selected()
        self.assertTrue(result)

    def test_write_schema_success(self):
        """Test write_schema delegates to singer.write_schema"""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000

        stream = ConcreteStream(client=mock_client)
        stream.tap_stream_id = "account"
        stream.schema = {"type": "object"}
        stream.key_properties = ["accountid"]

        with patch("tap_ms_dynamics_365_crm.streams.abstracts.write_schema") as mock_write_schema:
            stream.write_schema()

        mock_write_schema.assert_called_once_with("account", {"type": "object"}, ["accountid"])

    def test_write_schema_reraises_os_error(self):
        """Test write_schema logs and re-raises OSError from singer.write_schema"""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000

        stream = ConcreteStream(client=mock_client)
        stream.tap_stream_id = "account"

        with patch(
            "tap_ms_dynamics_365_crm.streams.abstracts.write_schema",
            side_effect=OSError("disk full"),
        ):
            with self.assertRaises(OSError):
                stream.write_schema()

    def test_update_params_with_distinct_secondary_orderby_key(self):
        """Test update_params appends a secondary orderby key when it differs from the primary"""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000

        stream = ConcreteStream(client=mock_client)
        stream.update_params(orderby_key='modifiedon', secondary_orderby_key='incidentid')

        self.assertEqual(stream.params['$orderby'], 'modifiedon asc, incidentid asc')

    def test_modify_object_returns_record_unchanged(self):
        """Test the default modify_object implementation is a no-op passthrough"""
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000

        stream = ConcreteStream(client=mock_client)
        record = {"id": "1"}

        self.assertIs(stream.modify_object(record), record)


class TestResolveReplicationKey(unittest.TestCase):
    """Test IncrementalStream._resolve_replication_key"""

    def test_raises_when_no_key_and_no_replication_keys(self):
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000
        stream = IncrementalStream(client=mock_client)
        stream.tap_stream_id = "account"
        stream.replication_keys = []

        with self.assertRaises(ValueError) as e:
            stream._resolve_replication_key()

        self.assertIn("misconfigured", str(e.exception))

    def test_falls_back_to_first_replication_key(self):
        mock_client = MagicMock()
        mock_client.max_pagesize = 5000
        stream = IncrementalStream(client=mock_client)
        stream.replication_keys = ["modifiedon"]

        self.assertEqual(stream._resolve_replication_key(), "modifiedon")


class TestIncrementalStreamBookmarksAndSync(unittest.TestCase):
    """Test IncrementalStream.write_bookmark and IncrementalStream.sync"""

    def _make_stream(self, tap_stream_id="incident"):
        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {"start_date": "2024-01-01T00:00:00Z"}
        client.base_url = "https://org.api.crm.dynamics.com/api/data/v9.2"
        stream = IncrementalStream(client=client)
        stream.tap_stream_id = tap_stream_id
        stream.path = f"{tap_stream_id}s"
        return stream

    def test_write_bookmark_returns_state_unchanged_when_key_not_resolvable(self):
        """When the resolved replication key is falsy, write_bookmark is a no-op"""
        stream = self._make_stream()
        stream.replication_keys = [""]
        state = {"existing": "value"}

        result = stream.write_bookmark(state, stream.tap_stream_id, value="2024-01-01T00:00:00Z")

        self.assertEqual(result, state)

    @patch("tap_ms_dynamics_365_crm.streams.abstracts.write_record")
    @patch("tap_ms_dynamics_365_crm.streams.abstracts.write_bookmark")
    @patch("tap_ms_dynamics_365_crm.streams.abstracts.get_bookmark")
    def test_sync_writes_selected_records_and_syncs_children(
        self, mock_get_bookmark, mock_write_bookmark, mock_write_record
    ):
        mock_get_bookmark.return_value = "2024-01-01T00:00:00Z"
        mock_write_bookmark.return_value = {"bookmarks": {}}

        stream = self._make_stream(tap_stream_id="incident")
        stream.replication_keys = ["modifiedon"]
        stream.key_properties = ["incidentid"]
        stream.catalog = MagicMock()

        record = {"incidentid": "1", "modifiedon": "2024-06-01T00:00:00Z"}
        mock_child = MagicMock()
        stream.child_to_sync = [mock_child]

        mock_transformer = MagicMock()
        mock_transformer.transform.return_value = record

        with patch.object(stream, "get_records", return_value=iter([record])), \
                patch("tap_ms_dynamics_365_crm.streams.abstracts.metadata.get", return_value=True):
            result = stream.sync(state={}, transformer=mock_transformer)

        mock_write_record.assert_called_once_with("incident", record)
        mock_child.sync.assert_called_once_with(state={}, transformer=mock_transformer, parent_obj=record)
        mock_write_bookmark.assert_called_once()
        self.assertEqual(result, 1)


class TestFullTableStreamSync(unittest.TestCase):
    """Test FullTableStream.sync"""

    @patch("tap_ms_dynamics_365_crm.streams.abstracts.write_record")
    def test_sync_writes_selected_records_and_syncs_children(self, mock_write_record):
        client = MagicMock()
        client.max_pagesize = 5000
        client.base_url = "https://org.api.crm.dynamics.com/api/data/v9.2"

        stream = FullTableStream(client=client)
        stream.tap_stream_id = "competitor"
        stream.path = "competitors"
        stream.catalog = MagicMock()

        record = {"competitorid": "1"}
        mock_child = MagicMock()
        stream.child_to_sync = [mock_child]

        mock_transformer = MagicMock()
        mock_transformer.transform.return_value = record

        with patch.object(stream, "get_records", return_value=iter([record])), \
                patch("tap_ms_dynamics_365_crm.streams.abstracts.metadata.get", return_value=True):
            result = stream.sync(state={}, transformer=mock_transformer)

        mock_write_record.assert_called_once_with("competitor", record)
        mock_child.sync.assert_called_once_with(state={}, transformer=mock_transformer, parent_obj=record)
        self.assertEqual(result, 1)


def _schema_with(field_count):
    return {"properties": {f"field_{i}": {"type": ["null", "string"]} for i in range(field_count)}}


class TestCapPageSizeForRowWidth(unittest.TestCase):
    """Test BaseStream.cap_page_size_for_row_width and its use in sync()"""

    def _make_stream(self, config=None, field_count=0, stream_cls=ConcreteStream):
        client = MagicMock()
        client.max_pagesize = 5000
        client.config = config if config is not None else {}
        client.base_url = "https://org.api.crm.dynamics.com/api/data/v9.2"
        stream = stream_cls(client=client)
        stream.tap_stream_id = "account"
        stream.path = "accounts"
        stream.schema = _schema_with(field_count)
        return stream

    def test_default_budget(self):
        self.assertEqual(MAX_FIELDS_PER_PAGE, 500_000)

    def test_caps_page_size_by_schema_width(self):
        for field_count, expected in (
            (50, 5000),       # narrow: cap (10000) above page size, unchanged
            (100, 5000),      # cap exactly equals page size
            (101, 4950),
            (1000, 500),      # account-like width with annotations
            (1300, 384),      # floor division
            (600_000, 1),     # never below MIN_PAGESIZE
        ):
            with self.subTest(field_count=field_count):
                stream = self._make_stream(field_count=field_count)
                stream.cap_page_size_for_row_width()
                self.assertEqual(stream.page_size, expected)

    def test_never_raises_a_smaller_page_size(self):
        stream = self._make_stream(config={"page_size": 100}, field_count=1000)
        stream.cap_page_size_for_row_width()
        self.assertEqual(stream.page_size, 100)

    def test_config_overrides_budget(self):
        stream = self._make_stream(config={"max_fields_per_page": "100000"}, field_count=1000)
        stream.cap_page_size_for_row_width()
        self.assertEqual(stream.page_size, 100)

    def test_non_positive_budget_disables_cap(self):
        for budget in (0, -1):
            with self.subTest(budget=budget):
                stream = self._make_stream(config={"max_fields_per_page": budget}, field_count=1000)
                stream.cap_page_size_for_row_width()
                self.assertEqual(stream.page_size, 5000)

    def test_missing_or_empty_schema_is_a_noop(self):
        for schema in ({}, {"properties": {}}, None):
            with self.subTest(schema=schema):
                stream = self._make_stream()
                stream.schema = schema
                stream.cap_page_size_for_row_width()
                self.assertEqual(stream.page_size, 5000)

    def test_logs_when_lowering(self):
        stream = self._make_stream(field_count=1000)
        with self.assertLogs(level="INFO") as logs:
            stream.cap_page_size_for_row_width()
        self.assertTrue(any("lowering page size from 5000 to 500" in line for line in logs.output))

    def test_full_table_sync_requests_capped_page_size(self):
        stream = self._make_stream(field_count=1000, stream_cls=FullTableStream)
        sent_prefer = []

        def fake_get_records():
            sent_prefer.append(stream.headers["Prefer"])
            return iter([])

        with patch.object(stream, "get_records", side_effect=fake_get_records):
            stream.sync(state={}, transformer=MagicMock())

        self.assertEqual(sent_prefer, ['odata.include-annotations="*",odata.maxpagesize=500'])

    @patch("tap_ms_dynamics_365_crm.streams.abstracts.write_bookmark")
    @patch("tap_ms_dynamics_365_crm.streams.abstracts.get_bookmark")
    def test_incremental_sync_requests_capped_page_size(self, mock_get_bookmark, mock_write_bookmark):
        mock_get_bookmark.return_value = "2024-01-01T00:00:00Z"
        mock_write_bookmark.return_value = {"bookmarks": {}}
        stream = self._make_stream(
            config={"start_date": "2024-01-01T00:00:00Z"},
            field_count=1000,
            stream_cls=IncrementalStream,
        )
        stream.replication_keys = ["modifiedon"]
        sent_prefer = []

        def fake_get_records():
            sent_prefer.append(stream.headers["Prefer"])
            return iter([])

        with patch.object(stream, "get_records", side_effect=fake_get_records):
            stream.sync(state={}, transformer=MagicMock())

        self.assertEqual(sent_prefer, ['odata.include-annotations="*",odata.maxpagesize=500'])


class TestParentBaseStream(unittest.TestCase):
    """Test ParentBaseStream.get_bookmark and ParentBaseStream.write_bookmark"""

    def _make_parent(self):
        from tap_ms_dynamics_365_crm.streams.abstracts import ParentBaseStream

        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {"start_date": "2024-01-01T00:00:00Z"}
        parent = ParentBaseStream(client=client)
        parent.tap_stream_id = "account"
        parent.replication_keys = ["modifiedon"]
        parent.catalog = MagicMock()
        return parent

    @patch("tap_ms_dynamics_365_crm.streams.abstracts.get_bookmark")
    def test_get_bookmark_merges_own_and_child_bookmarks(self, mock_get_bookmark):
        parent = self._make_parent()
        child = MagicMock()
        child.tap_stream_id = "contact"
        parent.child_to_sync = [child]

        mock_get_bookmark.side_effect = ["2024-06-01T00:00:00Z", "2024-01-01T00:00:00Z"]

        with patch("tap_ms_dynamics_365_crm.streams.abstracts.metadata.get", return_value=True):
            result = parent.get_bookmark({}, "account")

        self.assertEqual(result, "2024-01-01T00:00:00Z")

    @patch("tap_ms_dynamics_365_crm.streams.abstracts.write_bookmark")
    def test_write_bookmark_writes_own_and_child_bookmarks(self, mock_write_bookmark):
        parent = self._make_parent()
        child = MagicMock()
        child.tap_stream_id = "contact"
        parent.child_to_sync = [child]

        with patch("tap_ms_dynamics_365_crm.streams.abstracts.metadata.get", return_value=True):
            result = parent.write_bookmark({}, "account", value="2024-06-01T00:00:00Z")

        self.assertEqual(mock_write_bookmark.call_count, 2)
        self.assertEqual(result, {})


class TestChildBaseStream(unittest.TestCase):
    """Test ChildBaseStream.get_url_endpoint and ChildBaseStream.get_bookmark"""

    def _make_child(self):
        from tap_ms_dynamics_365_crm.streams.abstracts import ChildBaseStream

        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {"start_date": "2024-01-01T00:00:00Z"}
        client.base_url = "https://org.api.crm.dynamics.com/api/data/v9.2"
        child = ChildBaseStream(client=client)
        child.tap_stream_id = "contact"
        child.path = "accounts({})/contacts"
        child.replication_keys = ["modifiedon"]
        return child

    def test_get_url_endpoint_formats_parent_id_into_path(self):
        child = self._make_child()

        endpoint = child.get_url_endpoint(parent_obj={"id": "abc-123"})

        self.assertEqual(
            endpoint, "https://org.api.crm.dynamics.com/api/data/v9.2/accounts(abc-123)/contacts"
        )

    @patch("tap_ms_dynamics_365_crm.streams.abstracts.get_bookmark")
    def test_get_bookmark_caches_value_across_calls(self, mock_get_bookmark):
        child = self._make_child()
        mock_get_bookmark.return_value = "2024-01-01T00:00:00Z"

        first = child.get_bookmark({}, "contact")
        second = child.get_bookmark({}, "contact")

        self.assertEqual(first, "2024-01-01T00:00:00Z")
        self.assertEqual(second, "2024-01-01T00:00:00Z")
        mock_get_bookmark.assert_called_once()
