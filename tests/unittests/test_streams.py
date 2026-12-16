import unittest
from unittest.mock import MagicMock, patch

from singer import Transformer

from tap_ms_dynamics_365_crm.streams.streams import (
    get_streams,
    call_entity_definitions,
    build_entity_metadata,
    build_schema,
    IGNORED_ENTITY_PREFIXES,
)
from tap_ms_dynamics_365_crm.streams.abstracts import BaseStream
from tap_ms_dynamics_365_crm.client import (
    AUTH_METHOD_AUTHORIZATION_CODE,
    AUTH_METHOD_CLIENT_CREDENTIALS,
)
from tap_ms_dynamics_365_crm.exceptions import MSDynamics365CrmForbiddenError


class TestMetadataAccessErrors(unittest.TestCase):
    def test_metadata_forbidden_logs_actionable_error_and_preserves_cause(self):
        for endpoint in ('EntityDefinitions', '$metadata'):
            with self.subTest(endpoint=endpoint):
                client = MagicMock()
                original = MSDynamics365CrmForbiddenError(
                    "HTTP-error-code: 403, Error Code: 0x80040220, "
                    "Error: SecLib::CheckPrivilege failed. PrivilegeName: prvReadEntity."
                )
                client.make_request.side_effect = original

                with patch('tap_ms_dynamics_365_crm.streams.streams.LOGGER.error') as log:
                    with self.assertRaises(MSDynamics365CrmForbiddenError) as raised:
                        if endpoint == 'EntityDefinitions':
                            list(call_entity_definitions(client))
                        else:
                            list(build_entity_metadata(client))

                message = str(raised.exception)
                self.assertIn(f"'{endpoint}'", message)
                self.assertIn("Discovery cannot continue", message)
                self.assertIn("Dataverse administrator", message)
                self.assertIn("Entity Read privilege", message)
                self.assertIn(str(original), message)
                self.assertIs(raised.exception.__cause__, original)
                log.assert_called_once_with(message)
                client.make_request.assert_called_once()

    def test_unrelated_metadata_errors_propagate_unchanged(self):
        client = MagicMock()
        original = ValueError("Invalid metadata response")
        client.make_request.side_effect = original

        with patch('tap_ms_dynamics_365_crm.streams.streams.LOGGER.error') as log:
            with self.assertRaises(ValueError) as raised:
                list(build_entity_metadata(client))

        self.assertIs(raised.exception, original)
        log.assert_not_called()


class TestGetStreamsAccessFiltering(unittest.TestCase):
    """Test that get_streams excludes inaccessible entities from the catalog
    when create_schema=True (discovery), and skips the check during sync."""

    def _entity(self, name, key='id'):
        return {
            "LogicalName": name,
            "EntitySetName": f"{name}s",
            "Key": key,
            "Properties": {},
        }

    @patch.object(BaseStream, 'check_access', autospec=True)
    @patch('tap_ms_dynamics_365_crm.streams.streams.build_entity_metadata')
    @patch('tap_ms_dynamics_365_crm.streams.streams.flatten_entity_attributes')
    def test_inaccessible_stream_excluded_during_discovery(
        self, mock_flatten, mock_build_entity_metadata, mock_check_access
    ):
        mock_build_entity_metadata.return_value = [
            self._entity('aaduser'),
            self._entity('account'),
        ]
        mock_flatten.return_value = {'modifiedon': {'type': 'Edm.DateTimeOffset'}}
        mock_check_access.side_effect = lambda stream_self: stream_self.tap_stream_id != 'aaduser'

        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {}
        client.auth_method = AUTH_METHOD_AUTHORIZATION_CODE
        streams = get_streams(client, create_schema=True)

        self.assertNotIn('aaduser', streams)
        self.assertIn('account', streams)
        self.assertEqual(mock_check_access.call_count, 2)

    @patch.object(BaseStream, 'check_access', autospec=True)
    @patch('tap_ms_dynamics_365_crm.streams.streams.transform_metadata_xml')
    @patch('tap_ms_dynamics_365_crm.streams.streams.flatten_entity_attributes')
    def test_mserp_virtual_entities_are_never_probed_during_discovery(
        self, mock_flatten, mock_transform_metadata_xml, mock_check_access
    ):
        """F&O / mserp_ tables must be filtered out before any check_access() table

        probe occurs, preventing 401 unauthorized errors during discovery.
        """
        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {}
        client.auth_method = AUTH_METHOD_AUTHORIZATION_CODE

        def mock_make_request(method, path, **kwargs):
            if path == 'EntityDefinitions':
                return {
                    "@odata.count": 2,
                    "value": [
                        {
                            "LogicalName": "mserp_custcustomerv3entity",
                            "EntitySetName": "mserp_custcustomerv3entities",
                            "IsIntersect": False,
                            "PrimaryIdAttribute": "mserp_custcustomerv3entityid",
                        },
                        {
                            "LogicalName": "account",
                            "EntitySetName": "accounts",
                            "IsIntersect": False,
                            "PrimaryIdAttribute": "accountid",
                        },
                    ],
                }
            if path == '$metadata':
                return "<xml />"
            return {}

        client.make_request.side_effect = mock_make_request
        mock_transform_metadata_xml.return_value = {
            "account": {
                "LogicalName": "account",
                "EntitySetName": "accounts",
                "Key": "accountid",
                "Properties": {},
            },
            "mserp_custcustomerv3entity": {
                "LogicalName": "mserp_custcustomerv3entity",
                "EntitySetName": "mserp_custcustomerv3entities",
                "Key": "mserp_custcustomerv3entityid",
                "Properties": {},
            },
        }
        mock_flatten.return_value = {'modifiedon': {'type': 'Edm.DateTimeOffset'}}
        mock_check_access.return_value = True

        streams = get_streams(client, create_schema=True)

        self.assertIn("account", streams)
        self.assertNotIn("mserp_custcustomerv3entity", streams)
        # check_access should only be called once for 'account', NEVER for 'mserp_*'
        self.assertEqual(mock_check_access.call_count, 1)

    @patch.object(BaseStream, 'check_access', autospec=True)
    @patch('tap_ms_dynamics_365_crm.streams.streams.build_entity_metadata')
    @patch('tap_ms_dynamics_365_crm.streams.streams.flatten_entity_attributes')
    def test_check_access_not_called_when_create_schema_false(
        self, mock_flatten, mock_build_entity_metadata, mock_check_access
    ):
        mock_build_entity_metadata.return_value = [self._entity('account')]
        mock_flatten.return_value = {'modifiedon': {'type': 'Edm.DateTimeOffset'}}

        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {}
        streams = get_streams(client, create_schema=False)

        self.assertIn('account', streams)
        mock_check_access.assert_not_called()

    @patch.object(BaseStream, 'check_access', autospec=True)
    @patch('tap_ms_dynamics_365_crm.streams.streams.build_entity_metadata')
    @patch('tap_ms_dynamics_365_crm.streams.streams.flatten_entity_attributes')
    def test_inaccessible_streams_logged_together_as_one_summary(
        self, mock_flatten, mock_build_entity_metadata, mock_check_access
    ):
        """All inaccessible stream names are collected and logged in a single
        summary warning, rather than only being logged individually."""
        mock_build_entity_metadata.return_value = [
            self._entity('aaduser'),
            self._entity('gitbranch'),
            self._entity('account'),
        ]
        mock_flatten.return_value = {'modifiedon': {'type': 'Edm.DateTimeOffset'}}
        mock_check_access.side_effect = (
            lambda stream_self: stream_self.tap_stream_id not in ('aaduser', 'gitbranch')
        )

        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {}
        client.auth_method = AUTH_METHOD_AUTHORIZATION_CODE

        with self.assertLogs('root', level='WARNING') as log:
            streams = get_streams(client, create_schema=True)

        self.assertNotIn('aaduser', streams)
        self.assertNotIn('gitbranch', streams)
        self.assertIn('account', streams)
        summary_logs = [msg for msg in log.output if 'aaduser' in msg and 'gitbranch' in msg]
        self.assertEqual(
            len(summary_logs), 1,
            "Expected exactly one summary log line naming all inaccessible streams",
        )

    @patch.object(BaseStream, 'check_access', autospec=True, return_value=False)
    @patch('tap_ms_dynamics_365_crm.streams.streams.build_entity_metadata')
    @patch('tap_ms_dynamics_365_crm.streams.streams.flatten_entity_attributes')
    def test_raises_forbidden_when_all_streams_inaccessible(
        self, mock_flatten, mock_build_entity_metadata, mock_check_access
    ):
        """When every discovered stream is excluded, get_streams raises Forbidden
        rather than silently returning an empty catalog."""
        mock_build_entity_metadata.return_value = [self._entity('aaduser')]
        mock_flatten.return_value = {'modifiedon': {'type': 'Edm.DateTimeOffset'}}

        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {}
        client.auth_method = AUTH_METHOD_AUTHORIZATION_CODE

        with self.assertRaises(MSDynamics365CrmForbiddenError):
            get_streams(client, create_schema=True)

    @patch.object(BaseStream, 'check_access', autospec=True)
    @patch('tap_ms_dynamics_365_crm.streams.streams.build_entity_metadata')
    @patch('tap_ms_dynamics_365_crm.streams.streams.flatten_entity_attributes')
    def test_streams_with_no_live_sample_logged_as_one_summary(
        self, mock_flatten, mock_build_entity_metadata, mock_check_access
    ):
        """Streams that were accessible but had no live record to sample
        (e.g. empty tables, so live_sample_keys stays empty) are collected
        and logged as a single end-of-discovery summary, the same pattern
        used for inaccessible streams -- not one log line per stream."""
        mock_build_entity_metadata.return_value = [
            self._entity('emptytable1'),
            self._entity('emptytable2'),
            self._entity('account'),
        ]
        mock_flatten.return_value = {'modifiedon': {'type': 'Edm.DateTimeOffset'}}

        def fake_check_access(stream_self):
            if stream_self.tap_stream_id == 'account':
                stream_self.live_sample_keys = {'modifiedon'}
            # emptytable1/emptytable2 leave live_sample_keys at its empty default.
            return True

        mock_check_access.side_effect = fake_check_access

        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {}
        client.auth_method = AUTH_METHOD_AUTHORIZATION_CODE

        with self.assertLogs('root', level='INFO') as log:
            streams = get_streams(client, create_schema=True)

        self.assertIn('emptytable1', streams)
        self.assertIn('emptytable2', streams)
        self.assertIn('account', streams)
        summary_logs = [
            msg for msg in log.output if 'emptytable1' in msg and 'emptytable2' in msg
        ]
        self.assertEqual(
            len(summary_logs), 1,
            "Expected exactly one summary log line naming all unvalidated streams",
        )
        self.assertNotIn('account', summary_logs[0])


        """Access checks for many streams now run on a bounded thread pool
        (see DISCOVERY_ACCESS_CHECK_WORKERS), but the resulting catalog must
        still be built in the same order entities were discovered in,
        regardless of which check happened to finish first."""
        entity_names = [f"entity_{i}" for i in range(12)]
        mock_build_entity_metadata.return_value = [self._entity(name) for name in entity_names]
        mock_flatten.return_value = {'modifiedon': {'type': 'Edm.DateTimeOffset'}}
        mock_check_access.return_value = True

        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {}
        client.auth_method = AUTH_METHOD_AUTHORIZATION_CODE

        streams = get_streams(client, create_schema=True)

        self.assertEqual(list(streams.keys()), entity_names)

    @patch.object(BaseStream, 'check_access', autospec=True)
    @patch('tap_ms_dynamics_365_crm.streams.streams.build_entity_metadata')
    @patch('tap_ms_dynamics_365_crm.streams.streams.flatten_entity_attributes')
    def test_live_sample_field_missing_from_schema_is_added_automatically(
        self, mock_flatten, mock_build_entity_metadata, mock_check_access
    ):
        """End-to-end: a field check_access() sampled live but that isn't in
        the schema built from the static AttributeType mapping (e.g. a
        Dataverse type we don't yet map to a formatted-value annotation)
        ends up in the final catalog schema instead of being silently
        dropped -- the self-healing behavior this feature exists for."""
        mock_build_entity_metadata.return_value = [self._entity('account')]
        mock_flatten.return_value = {'modifiedon': {'type': 'Edm.DateTimeOffset'}}

        def fake_check_access(stream_self):
            stream_self.live_sample_keys = {
                'modifiedon', 'some_new_type_odata_community_display_v1_formatted_value',
            }
            return True

        mock_check_access.side_effect = fake_check_access

        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {}
        client.auth_method = AUTH_METHOD_AUTHORIZATION_CODE

        streams = get_streams(client, create_schema=True)

        self.assertIn(
            'some_new_type_odata_community_display_v1_formatted_value',
            streams['account'].schema['properties'],
        )

    @patch.object(BaseStream, 'check_access', autospec=True)
    @patch('tap_ms_dynamics_365_crm.streams.streams.build_entity_metadata')
    @patch('tap_ms_dynamics_365_crm.streams.streams.flatten_entity_attributes')
    def test_credentials_failure_in_one_stream_still_aborts_discovery(
        self, mock_flatten, mock_build_entity_metadata, mock_check_access
    ):
        """A credentials/authentication failure must still fail discovery
        loudly (not be swallowed) even though access checks now run on a
        thread pool instead of one at a time."""
        from tap_ms_dynamics_365_crm.exceptions import MSDynamics365CrmAuthenticationError

        mock_build_entity_metadata.return_value = [
            self._entity('account'), self._entity('contact'),
        ]
        mock_flatten.return_value = {'modifiedon': {'type': 'Edm.DateTimeOffset'}}
        mock_check_access.side_effect = MSDynamics365CrmAuthenticationError("invalid credentials")

        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {}
        client.auth_method = AUTH_METHOD_AUTHORIZATION_CODE

        with self.assertRaises(MSDynamics365CrmAuthenticationError):
            get_streams(client, create_schema=True)


    @patch.object(BaseStream, 'check_access', autospec=True, return_value=True)
    @patch('tap_ms_dynamics_365_crm.streams.streams.build_entity_metadata')
    @patch('tap_ms_dynamics_365_crm.streams.streams.flatten_entity_attributes')
    def test_aaduser_is_available_regardless_of_auth_method(
        self, mock_flatten, mock_build_entity_metadata, mock_check_access
    ):
        """Entity availability is no longer gated by a static auth-method
        allow-list; check_access() is the sole arbiter of inclusion."""
        mock_build_entity_metadata.return_value = [self._entity('aaduser')]
        mock_flatten.return_value = {'modifiedon': {'type': 'Edm.DateTimeOffset'}}

        for auth_method in (AUTH_METHOD_AUTHORIZATION_CODE, AUTH_METHOD_CLIENT_CREDENTIALS):
            for create_schema in (True, False):
                client = MagicMock()
                client.max_pagesize = 5000
                client.config = {}
                client.auth_method = auth_method

                streams = get_streams(client, create_schema=create_schema)

                self.assertIn('aaduser', streams)

        self.assertEqual(mock_check_access.call_count, 2)

    @patch('tap_ms_dynamics_365_crm.streams.streams.build_entity_metadata')
    @patch('tap_ms_dynamics_365_crm.streams.streams.flatten_entity_attributes')
    def test_stream_without_name_is_skipped(self, mock_flatten, mock_build_entity_metadata):
        """Entities with no LogicalName are skipped without raising."""
        mock_build_entity_metadata.return_value = [
            {"LogicalName": None, "EntitySetName": "", "Key": "id", "Properties": {}},
            self._entity('account'),
        ]
        mock_flatten.return_value = {'modifiedon': {'type': 'Edm.DateTimeOffset'}}

        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {}
        streams = get_streams(client, create_schema=False)

        self.assertEqual(list(streams.keys()), ['account'])

    @patch('tap_ms_dynamics_365_crm.streams.streams.build_entity_metadata')
    @patch('tap_ms_dynamics_365_crm.streams.streams.flatten_entity_attributes')
    def test_stream_without_modifiedon_uses_full_table_replication(
        self, mock_flatten, mock_build_entity_metadata
    ):
        """Entities lacking a `modifiedon` attribute are built as FULL_TABLE streams."""
        mock_build_entity_metadata.return_value = [self._entity('competitor')]
        mock_flatten.return_value = {'name': {'type': 'Edm.String'}}

        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {}
        streams = get_streams(client, create_schema=False)

        self.assertEqual(streams['competitor'].replication_method, 'FULL_TABLE')

    @patch('tap_ms_dynamics_365_crm.streams.streams.build_entity_metadata')
    @patch('tap_ms_dynamics_365_crm.streams.streams.flatten_entity_attributes')
    def test_stream_with_no_schema_properties_is_skipped_during_discovery(
        self, mock_flatten, mock_build_entity_metadata
    ):
        """Entities whose attributes produce no usable schema properties (e.g.
        only complex/unsupported typed fields) are excluded during discovery."""
        mock_build_entity_metadata.return_value = [
            self._entity('componentversion'),
            self._entity('account'),
        ]
        mock_flatten.side_effect = [
            {'somebinary': {'type': 'Edm.Binary'}},
            {'modifiedon': {'type': 'Edm.DateTimeOffset'}},
        ]

        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {}
        with patch.object(BaseStream, 'check_access', autospec=True, return_value=True):
            streams = get_streams(client, create_schema=True)

        self.assertNotIn('componentversion', streams)
        self.assertIn('account', streams)

    @patch('tap_ms_dynamics_365_crm.streams.streams.build_entity_metadata')
    @patch('tap_ms_dynamics_365_crm.streams.streams.flatten_entity_attributes')
    def test_blob_attribute_types_are_recorded_as_ignored_fields(
        self, mock_flatten, mock_build_entity_metadata
    ):
        """Image columns (resolved via AttributeTypes, see
        BLOB_ATTRIBUTE_TYPES) are recorded on the stream as `ignored_fields`
        -- regardless of whether they were even present in the flattened
        $metadata attributes -- so add_missing_schema_fields_from_sample()
        knows never to resurrect them from a live sample. File columns are
        NOT recorded: Dataverse returns only a small file-ID GUID for them
        on an ordinary retrieve, never binary content, so they stay a
        normal, safe-to-sync scalar."""
        entity = self._entity('account')
        entity['AttributeTypes'] = {
            'entityimage': 'Image',
            'msdyn_filecontent': 'File',
            'new_priority': 'Picklist',
        }
        mock_build_entity_metadata.return_value = [entity]
        mock_flatten.return_value = {'modifiedon': {'type': 'Edm.DateTimeOffset'}}

        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {}
        with patch.object(BaseStream, 'check_access', autospec=True, return_value=True):
            streams = get_streams(client, create_schema=True)

        self.assertEqual(streams['account'].ignored_fields, {'entityimage'})

    @patch('tap_ms_dynamics_365_crm.streams.streams.build_entity_metadata')
    @patch('tap_ms_dynamics_365_crm.streams.streams.flatten_entity_attributes')
    def test_edm_binary_properties_are_also_recorded_as_ignored_fields(
        self, mock_flatten, mock_build_entity_metadata
    ):
        """build_schema() also omits Edm.Binary-declared properties (see
        IGNORED_TYPES) independently of BLOB_ATTRIBUTE_TYPES/AttributeTypes.
        That exclusion must be mirrored into `ignored_fields` too, or a live
        sample returning the field's content would resurrect it as a
        generic string via add_missing_schema_fields_from_sample(), undoing
        the Edm.Binary exclusion."""
        entity = self._entity('account')
        mock_build_entity_metadata.return_value = [entity]
        mock_flatten.return_value = {
            'documentbody': {'type': 'Edm.Binary'},
            'modifiedon': {'type': 'Edm.DateTimeOffset'},
        }

        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {}
        with patch.object(BaseStream, 'check_access', autospec=True, return_value=True):
            streams = get_streams(client, create_schema=True)

        self.assertEqual(streams['account'].ignored_fields, {'documentbody'})


class TestCallEntityDefinitions(unittest.TestCase):
    """Test call_entity_definitions"""

    def test_yields_entities_from_response(self):
        client = MagicMock()
        client.make_request.return_value = {
            "@odata.count": 2,
            "value": [{"LogicalName": "account"}, {"LogicalName": "contact"}],
        }

        entities = list(call_entity_definitions(client))

        self.assertEqual(len(entities), 2)
        self.assertEqual(entities[0]["LogicalName"], "account")
        client.make_request.assert_called_once_with(
            method='GET',
            params={
                "$select": (
                    "MetadataId,LogicalName,EntitySetName,IsIntersect,"
                    "PrimaryIdAttribute"
                ),
                "$expand": "Attributes($select=LogicalName,AttributeType,AttributeTypeName)",
                "$count": "true",
            },
            path='EntityDefinitions',
        )

    def test_filters_mserp_fno_virtual_entities(self):
        """Entities prefixed with mserp_ (case-insensitive) are skipped and logged at DEBUG."""
        client = MagicMock()
        client.make_request.return_value = {
            "@odata.count": 4,
            "value": [
                {"LogicalName": "account"},
                {"LogicalName": "mserp_custcustomerv3entity"},
                {"LogicalName": "MSERP_salesorderheaderv2entity"},
                {"LogicalName": "contact"},
            ],
        }

        with patch('tap_ms_dynamics_365_crm.streams.streams.LOGGER.debug') as mock_debug:
            entities = list(call_entity_definitions(client))

        logical_names = [e.get("LogicalName") for e in entities]
        self.assertEqual(logical_names, ["account", "contact"])
        self.assertEqual(mock_debug.call_count, 2)
        mock_debug.assert_any_call(
            "Skipping Finance & Operations virtual entity: %s",
            "mserp_custcustomerv3entity",
        )
        mock_debug.assert_any_call(
            "Skipping Finance & Operations virtual entity: %s",
            "MSERP_salesorderheaderv2entity",
        )

    def test_handles_entities_with_missing_or_none_logical_name(self):
        """Entities missing LogicalName or having None do not raise an AttributeError."""
        client = MagicMock()
        client.make_request.return_value = {
            "@odata.count": 2,
            "value": [{"LogicalName": None}, {}],
        }

        entities = list(call_entity_definitions(client))
        self.assertEqual(len(entities), 2)


class TestBuildEntityMetadata(unittest.TestCase):
    """Test build_entity_metadata"""

    @patch('tap_ms_dynamics_365_crm.streams.streams.transform_metadata_xml')
    @patch('tap_ms_dynamics_365_crm.streams.streams.call_entity_definitions')
    def test_yields_entities_present_in_metadata_excluding_pure_junction_tables(
        self, mock_call_entity_definitions, mock_transform_metadata_xml
    ):
        """Every entity returned by EntityDefinitions and found in $metadata is
        yielded, regardless of custom/managed status, except pure N:N
        junction entities (IsIntersect with at most
        PURE_JUNCTION_MAX_ATTRIBUTES columns)."""
        mock_call_entity_definitions.return_value = [
            {"LogicalName": "new_customentity", "IsIntersect": False,
             "EntitySetName": "new_customentities"},
            {"LogicalName": "account", "IsIntersect": False,
             "EntitySetName": "accounts"},
            {"LogicalName": "not_in_metadata", "IsIntersect": False,
             "EntitySetName": "not_in_metadatas"},
            {"LogicalName": "contact_relationship", "IsIntersect": True,
             "EntitySetName": "contact_relationshipset",
             "Attributes": [{"LogicalName": "contactid"}, {"LogicalName": "relatedcontactid"}]},
        ]
        mock_transform_metadata_xml.return_value = {
            "new_customentity": {},
            "account": {},
            "contact_relationship": {},
        }

        client = MagicMock()

        results = list(build_entity_metadata(client))
        result_names = [r["LogicalName"] for r in results]

        self.assertIn("new_customentity", result_names)
        self.assertIn("account", result_names)
        self.assertNotIn("not_in_metadata", result_names)
        self.assertNotIn("contact_relationship", result_names)

    @patch('tap_ms_dynamics_365_crm.streams.streams.transform_metadata_xml')
    @patch('tap_ms_dynamics_365_crm.streams.streams.call_entity_definitions')
    def test_yields_intersect_entity_with_more_than_four_columns(
        self, mock_call_entity_definitions, mock_transform_metadata_xml
    ):
        """An IsIntersect entity with more than PURE_JUNCTION_MAX_ATTRIBUTES
        columns (e.g. `listmember`, which also carries entitytype/entityid
        and audit columns) is real business data, not a throwaway junction
        table, so it must still be yielded."""
        mock_call_entity_definitions.return_value = [
            {"LogicalName": "listmember", "IsIntersect": True,
             "EntitySetName": "listmembers",
             "Attributes": [
                 {"LogicalName": "listmemberid"},
                 {"LogicalName": "listid"},
                 {"LogicalName": "entityid"},
                 {"LogicalName": "entitytype"},
                 {"LogicalName": "createdon"},
             ]},
        ]
        mock_transform_metadata_xml.return_value = {"listmember": {}}

        client = MagicMock()

        results = list(build_entity_metadata(client))

        self.assertEqual([r["LogicalName"] for r in results], ["listmember"])

    @patch('tap_ms_dynamics_365_crm.streams.streams.transform_metadata_xml')
    @patch('tap_ms_dynamics_365_crm.streams.streams.call_entity_definitions')
    def test_primary_id_attribute_overrides_xml_key(
        self, mock_call_entity_definitions, mock_transform_metadata_xml
    ):
        """EntityDefinitions' PrimaryIdAttribute (e.g. 'systemuserid' for
        systemuser) is authoritative and must override whatever Key the
        $metadata XML parse produced."""
        mock_call_entity_definitions.return_value = [
            {"LogicalName": "systemuser", "EntitySetName": "systemusers",
             "PrimaryIdAttribute": "systemuserid"},
        ]
        mock_transform_metadata_xml.return_value = {
            "systemuser": {"Key": "ownerid"},
        }

        client = MagicMock()

        results = list(build_entity_metadata(client))

        self.assertEqual(results[0]["Key"], "systemuserid")

    @patch('tap_ms_dynamics_365_crm.streams.streams.transform_metadata_xml')
    @patch('tap_ms_dynamics_365_crm.streams.streams.call_entity_definitions')
    def test_xml_key_used_when_primary_id_attribute_missing(
        self, mock_call_entity_definitions, mock_transform_metadata_xml
    ):
        """Falls back to the $metadata XML's Key if EntityDefinitions doesn't
        return a PrimaryIdAttribute for some reason."""
        mock_call_entity_definitions.return_value = [
            {"LogicalName": "account", "EntitySetName": "accounts"},
        ]
        mock_transform_metadata_xml.return_value = {
            "account": {"Key": "accountid"},
        }

        client = MagicMock()

        results = list(build_entity_metadata(client))

        self.assertEqual(results[0]["Key"], "accountid")

    @patch('tap_ms_dynamics_365_crm.streams.streams.transform_metadata_xml')
    @patch('tap_ms_dynamics_365_crm.streams.streams.call_entity_definitions')
    def test_propagates_attribute_types_from_expanded_attributes(
        self, mock_call_entity_definitions, mock_transform_metadata_xml
    ):
        """The expanded `Attributes` collection from EntityDefinitions is
        flattened into an AttributeTypes map keyed by logical name, so
        build_schema() can later tell a Picklist/Lookup apart from a plain
        scalar sharing the same Edm.* type."""
        mock_call_entity_definitions.return_value = [
            {
                "LogicalName": "account", "EntitySetName": "accounts",
                "Attributes": [
                    {"LogicalName": "new_priority", "AttributeType": "Picklist"},
                    {"LogicalName": "parentaccountid", "AttributeType": "Lookup"},
                ],
            },
        ]
        mock_transform_metadata_xml.return_value = {"account": {"Key": "accountid"}}

        client = MagicMock()

        results = list(build_entity_metadata(client))

        self.assertEqual(results[0]["AttributeTypes"], {
            "new_priority": "Picklist",
            "parentaccountid": "Lookup",
        })

    @patch('tap_ms_dynamics_365_crm.streams.streams.transform_metadata_xml')
    @patch('tap_ms_dynamics_365_crm.streams.streams.call_entity_definitions')
    def test_resolves_multiselect_picklist_reported_as_virtual_attribute_type(
        self, mock_call_entity_definitions, mock_transform_metadata_xml
    ):
        """Dataverse reports multi-select choice, image, and file columns
        with `AttributeType: "Virtual"` rather than their real semantic type
        (see
        https://learn.microsoft.com/en-us/power-apps/developer/data-platform/entity-attribute-metadata).
        build_entity_metadata() must resolve the real type via
        `AttributeTypeName.Value` so multi-select columns still match
        FORMATTED_VALUE_ATTRIBUTE_TYPES and get their formatted-value
        annotation during discovery, and so image/file columns resolve to
        their real semantic type (only 'Image' is a BLOB_ATTRIBUTE_TYPES
        member -- see that constant for why 'File' isn't), using the
        actual nested shape Dataverse returns for AttributeTypeName."""
        mock_call_entity_definitions.return_value = [
            {
                "LogicalName": "account", "EntitySetName": "accounts",
                "Attributes": [
                    {
                        "LogicalName": "preferredcontactmethods",
                        "AttributeType": "Virtual",
                        "AttributeTypeName": {"Value": "MultiSelectPicklistType"},
                    },
                    {
                        "LogicalName": "entityimage",
                        "AttributeType": "Virtual",
                        "AttributeTypeName": {"Value": "ImageType"},
                    },
                    {
                        "LogicalName": "msdyn_filecontent",
                        "AttributeType": "Virtual",
                        "AttributeTypeName": {"Value": "FileType"},
                    },
                    {
                        "LogicalName": "new_priority",
                        "AttributeType": "Picklist",
                        "AttributeTypeName": {"Value": "PicklistType"},
                    },
                ],
            },
        ]
        mock_transform_metadata_xml.return_value = {"account": {"Key": "accountid"}}

        client = MagicMock()

        results = list(build_entity_metadata(client))

        self.assertEqual(results[0]["AttributeTypes"], {
            "preferredcontactmethods": "MultiSelectPicklist",
            "entityimage": "Image",
            "msdyn_filecontent": "File",
            "new_priority": "Picklist",
        })

    @patch('tap_ms_dynamics_365_crm.streams.streams.transform_metadata_xml')
    @patch('tap_ms_dynamics_365_crm.streams.streams.call_entity_definitions')
    def test_unresolvable_virtual_attribute_type_name_stays_virtual(
        self, mock_call_entity_definitions, mock_transform_metadata_xml
    ):
        """A 'Virtual'-reported column whose AttributeTypeName.Value isn't
        one of the known resolutions (multi-select/image/file) is left as
        the generic 'Virtual' type, rather than raising or guessing."""
        mock_call_entity_definitions.return_value = [
            {
                "LogicalName": "account", "EntitySetName": "accounts",
                "Attributes": [
                    {
                        "LogicalName": "somefuturecolumn",
                        "AttributeType": "Virtual",
                        "AttributeTypeName": {"Value": "SomeFutureType"},
                    },
                ],
            },
        ]
        mock_transform_metadata_xml.return_value = {"account": {"Key": "accountid"}}

        client = MagicMock()

        results = list(build_entity_metadata(client))

        self.assertEqual(results[0]["AttributeTypes"], {"somefuturecolumn": "Virtual"})

    @patch('tap_ms_dynamics_365_crm.streams.streams.transform_metadata_xml')
    @patch('tap_ms_dynamics_365_crm.streams.streams.call_entity_definitions')
    def test_missing_attributes_collection_yields_empty_attribute_types(
        self, mock_call_entity_definitions, mock_transform_metadata_xml
    ):
        """Entities without an `Attributes` key (e.g. in older/mocked
        responses) still yield an (empty) AttributeTypes map instead of
        raising."""
        mock_call_entity_definitions.return_value = [
            {"LogicalName": "account", "EntitySetName": "accounts"},
        ]
        mock_transform_metadata_xml.return_value = {"account": {"Key": "accountid"}}

        client = MagicMock()

        results = list(build_entity_metadata(client))

        self.assertEqual(results[0]["AttributeTypes"], {})



class TestGetStreamsInheritedReplicationKey(unittest.TestCase):
    """Regression test: entities that only declare `modifiedon` on a `BaseType`
    (e.g. activity types inheriting from `activitypointer`) must still be built
    as INCREMENTAL streams, not FULL_TABLE, once inherited properties are
    resolved from the real `$metadata` XML."""

    METADATA_XML = '''<?xml version="1.0" encoding="utf-8"?>
    <edmx:Edmx Version="4.0" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
        <edmx:DataServices>
            <Schema Namespace="Microsoft.Dynamics.CRM" xmlns="http://docs.oasis-open.org/odata/ns/edm">
                <EntityType Name="activitypointer">
                    <Key>
                        <PropertyRef Name="activityid"/>
                    </Key>
                    <Property Name="activityid" Type="Edm.Guid"/>
                    <Property Name="subject" Type="Edm.String"/>
                    <Property Name="modifiedon" Type="Edm.DateTimeOffset"/>
                </EntityType>
                <EntityType Name="email" BaseType="Microsoft.Dynamics.CRM.activitypointer">
                    <Key>
                        <PropertyRef Name="activityid"/>
                    </Key>
                    <Property Name="activityid" Type="Edm.Guid"/>
                    <Property Name="torecipients" Type="Edm.String"/>
                </EntityType>
            </Schema>
        </edmx:DataServices>
    </edmx:Edmx>'''

    @patch('tap_ms_dynamics_365_crm.streams.streams.call_entity_definitions')
    def test_derived_activity_entity_uses_incremental_replication(self, mock_call_entity_definitions):
        mock_call_entity_definitions.return_value = [
            {"LogicalName": "email", "EntitySetName": "emails"},
        ]

        client = MagicMock()
        client.make_request.return_value = self.METADATA_XML
        client.max_pagesize = 5000
        client.config = {}

        streams = get_streams(client, create_schema=False)

        self.assertIn("email", streams)
        self.assertEqual(streams["email"].replication_method, "INCREMENTAL")
        self.assertEqual(streams["email"].replication_keys, ["modifiedon"])


class TestBuildSchema(unittest.TestCase):
    """Test build_schema's type mapping for each Dynamics EDM type family"""

    def test_maps_integer_type(self):
        schema = build_schema({'count': {'type': 'Edm.Int32'}})
        self.assertEqual(schema['properties']['count']['type'], ['null', 'integer'])

    def test_maps_number_type(self):
        schema = build_schema({'amount': {'type': 'Edm.Decimal'}})
        self.assertEqual(schema['properties']['amount']['type'], ['null', 'number'])

    def test_maps_boolean_type(self):
        schema = build_schema({'is_active': {'type': 'Edm.Boolean'}})
        self.assertEqual(schema['properties']['is_active']['type'], ['null', 'boolean'])

    def test_skips_edm_binary_type(self):
        schema = build_schema({'blob': {'type': 'Edm.Binary'}})
        self.assertNotIn('blob', schema['properties'])

    def test_skips_image_blob_attribute_type(self):
        """Image columns (e.g. entityimage) hold unbounded binary content
        and are omitted from the schema the same way Edm.Binary is, even
        though their declared Edm.* type (here Edm.String, as Dataverse
        may report for such a column in `$metadata`) isn't itself in
        IGNORED_TYPES -- see BLOB_ATTRIBUTE_TYPES."""
        schema = build_schema({
            'entityimage': {'type': 'Edm.String', 'attribute_type': 'Image'},
        })
        self.assertEqual(schema['properties'], {})

    def test_keeps_file_attribute_type(self):
        """File columns (e.g. msdyn_filecontent) are NOT omitted: Dataverse
        returns only a small file-ID GUID for them on an ordinary retrieve,
        never binary content, so they're a normal, safe-to-sync scalar --
        see BLOB_ATTRIBUTE_TYPES for why 'File' isn't a member."""
        schema = build_schema({
            'msdyn_filecontent': {'type': 'Edm.String', 'attribute_type': 'File'},
        })
        self.assertIn('msdyn_filecontent', schema['properties'])

    def test_maps_date_type_with_format(self):
        schema = build_schema({'modifiedon': {'type': 'Edm.DateTimeOffset'}})
        self.assertEqual(schema['properties']['modifiedon']['type'], ['null', 'string'])
        self.assertEqual(schema['properties']['modifiedon']['format'], 'date-time')

    def test_lookup_attribute_type_adds_formatted_value_and_lookup_annotations(self):
        """A `_<name>_value` property whose resolved AttributeType is 'Lookup'
        gets the formatted display value plus the two lookup-identification
        annotations Dataverse emits under `odata.include-annotations="*"`.
        The base property keeps its leading `_` (an existing field that may
        already be selected); its annotations -- new fields no existing
        customer could already have selected -- get both the leading `_`
        stripped and the `@...` suffix lowercased/underscored."""
        schema = build_schema({
            '_parentcustomerid_value': {'type': 'Edm.Guid', 'attribute_type': 'Lookup'}
        })

        properties = schema['properties']
        self.assertIn('_parentcustomerid_value', properties)
        self.assertEqual(
            properties['parentcustomerid_value_odata_community_display_v1_formatted_value']['type'],
            ['null', 'string'],
        )
        self.assertEqual(
            properties['parentcustomerid_value_microsoft_dynamics_crm_lookuplogicalname']['type'],
            ['null', 'string'],
        )
        self.assertEqual(
            properties[
                'parentcustomerid_value_microsoft_dynamics_crm_associatednavigationproperty'
            ]['type'],
            ['null', 'string'],
        )


    def test_picklist_attribute_type_adds_only_formatted_value_annotation(self):
        """A Picklist (single-select option set) only gets the label
        annotation, not the lookup-identification ones."""
        schema = build_schema({
            'new_priority': {'type': 'Edm.Int32', 'attribute_type': 'Picklist'}
        })

        properties = schema['properties']
        self.assertIn('new_priority_odata_community_display_v1_formatted_value', properties)
        self.assertNotIn('new_priority_microsoft_dynamics_crm_lookuplogicalname', properties)
        self.assertNotIn(
            'new_priority_microsoft_dynamics_crm_associatednavigationproperty', properties
        )

    def test_numeric_attribute_types_add_only_formatted_value_annotation(self):
        """Integer, BigInt, Decimal, and Double attributes (e.g. whole
        number, big int, decimal, and floating point columns) get the
        formatted-value annotation like Picklist/Money/etc., but not the
        lookup-identification ones."""
        schema = build_schema({
            'aug_bezoekfrequentie': {'type': 'Edm.Int32', 'attribute_type': 'Integer'},
            'bignumber': {'type': 'Edm.Int64', 'attribute_type': 'BigInt'},
            'amount': {'type': 'Edm.Decimal', 'attribute_type': 'Decimal'},
            'ratio': {'type': 'Edm.Double', 'attribute_type': 'Double'},
        })

        properties = schema['properties']
        for field in ('aug_bezoekfrequentie', 'bignumber', 'amount', 'ratio'):
            self.assertIn(f'{field}_odata_community_display_v1_formatted_value', properties)
            self.assertNotIn(f'{field}_microsoft_dynamics_crm_lookuplogicalname', properties)
            self.assertNotIn(
                f'{field}_microsoft_dynamics_crm_associatednavigationproperty', properties
            )

    def test_entityname_attribute_type_adds_only_formatted_value_annotation(self):
        """EntityName attributes (e.g. activitytypecode, objecttypecode)
        store a referenced table's logical name as plain text, not a record
        reference, so they get the formatted-value annotation like Picklist/
        Money/etc., but not the lookup-identification ones."""
        schema = build_schema({
            'activitytypecode': {'type': 'Edm.String', 'attribute_type': 'EntityName'}
        })

        properties = schema['properties']
        self.assertIn('activitytypecode_odata_community_display_v1_formatted_value', properties)
        self.assertNotIn('activitytypecode_microsoft_dynamics_crm_lookuplogicalname', properties)
        self.assertNotIn(
            'activitytypecode_microsoft_dynamics_crm_associatednavigationproperty', properties
        )

    def test_attribute_without_annotation_bearing_type_adds_no_annotations(self):
        """A plain Edm.Int32 whole-number attribute (no resolvable
        AttributeType, or one outside the known annotation-bearing set)
        gets no synthesized annotation properties."""
        schema = build_schema({'numberofemployees': {'type': 'Edm.Int32'}})

        self.assertEqual(list(schema['properties'].keys()), ['numberofemployees'])

    def test_edm_binary_skip_also_skips_its_annotations(self):
        """A skipped Edm.Binary field never reaches the annotation step,
        even if it happened to carry an attribute_type."""
        schema = build_schema({
            'blob': {'type': 'Edm.Binary', 'attribute_type': 'Picklist'}
        })

        self.assertEqual(schema['properties'], {})

    def test_managed_property_type_gets_strict_nested_object_schema(self):
        """`mscrm.BooleanManagedProperty` (e.g. `isdisabled`) is a fixed
        Dataverse complex type ({"Value": bool, "CanBeChanged": bool,
        "ManagedPropertyLogicalName": str}), so it gets a strictly-typed
        nested object schema instead of being omitted like Edm.Binary."""
        schema = build_schema({
            'isdisabled': {'type': 'mscrm.BooleanManagedProperty'}
        })

        self.assertEqual(
            schema['properties']['isdisabled'],
            {
                'type': ['null', 'object'],
                'properties': {
                    'Value': {'type': ['null', 'boolean']},
                    'CanBeChanged': {'type': ['null', 'boolean']},
                    'ManagedPropertyLogicalName': {'type': ['null', 'string']},
                },
                'additionalProperties': False,
            },
        )

    def test_managed_property_type_still_adds_its_formatted_value_annotation(self):
        """The strict nested schema doesn't prevent the usual annotation
        synthesis: a managed-property attribute whose resolved
        AttributeType is 'Boolean' still gets the formatted-value
        annotation other Boolean attributes get."""
        schema = build_schema({
            'isdisabled': {'type': 'mscrm.BooleanManagedProperty', 'attribute_type': 'Boolean'}
        })

        self.assertIn(
            'isdisabled_odata_community_display_v1_formatted_value', schema['properties']
        )

    def test_managed_property_schema_validates_and_coerces_via_singer_transform(self):
        """Confirms the generated strict schema actually behaves as
        intended against singer.Transformer: each declared sub-property is
        validated/coerced individually, an undeclared sub-property is
        dropped, and a null value is also accepted."""
        schema = build_schema({'isdisabled': {'type': 'mscrm.BooleanManagedProperty'}})
        raw_value = {
            'Value': True,
            'CanBeChanged': True,
            'ManagedPropertyLogicalName': 'booleanmanagedproperty',
            'UnexpectedExtraKey': 'should be dropped',
        }

        with Transformer() as transformer:
            transformed = transformer.transform({'isdisabled': raw_value}, schema)
            self.assertEqual(transformed['isdisabled'], {
                'Value': True,
                'CanBeChanged': True,
                'ManagedPropertyLogicalName': 'booleanmanagedproperty',
            })

            transformed_null = transformer.transform({'isdisabled': None}, schema)
            self.assertIsNone(transformed_null['isdisabled'])
