"""Unit tests for FULL_TABLE checkpointing (resume of an interrupted load).

The source is simulated in memory: it orders rows the way SQL Server orders
GUIDs, honours `$orderby`, `$filter <pk> gt <guid>` and paging through
`@odata.nextLink`, and can fail on a chosen request to mimic an interruption.
"""
import copy
import random
import re
import unittest
import uuid
from unittest.mock import MagicMock, patch

from tap_ms_dynamics_365_crm.exceptions import (
    MSDynamics365CrmBadRequestError,
    MSDynamics365CrmInternalServerError,
)
from tap_ms_dynamics_365_crm.streams.abstracts import (
    BaseStream,
    FullTableStream,
    GUID_PATTERN,
    sql_guid_sort_key,
)
from tap_ms_dynamics_365_crm.streams.streams import get_streams, get_table_types

ABSTRACTS = "tap_ms_dynamics_365_crm.streams.abstracts"
BASE_URL = "https://org.api.crm.dynamics.com/api/data/v9.2"
NEXT_LINK = "https://org.api.crm.dynamics.com/next/"
PK = "competitorid"
ORDER = f"{PK} asc"


def make_keys(count, seed=1):
    rng = random.Random(seed)
    return [str(uuid.UUID(int=rng.getrandbits(128))) for _ in range(count)]


class InterruptedError_(Exception):
    """Raised by the fake source to simulate a failure mid-stream."""


class FakeSource:
    """In-memory Dataverse entity set."""

    def __init__(self, keys, page_size, fail_on_request=None, reject_ordered=False,
                 sort_key=sql_guid_sort_key, honour_order=True):
        self.keys = list(keys)
        self.page_size = page_size
        self.fail_on_request = fail_on_request
        self.reject_ordered = reject_ordered
        self.sort_key = sort_key
        self.honour_order = honour_order
        self.requests = []
        self.cursors = {}

    def _query(self, params):
        rows = list(self.keys)
        if '$orderby' in params and self.honour_order:
            rows.sort(key=self.sort_key)
        match = re.search(rf"{PK} gt ([0-9a-fA-F-]{{36}})$", params.get('$filter', ''))
        if match:
            rows = [k for k in rows if self.sort_key(k) > self.sort_key(match.group(1))]
        return rows

    def make_request(self, method, endpoint, headers=None, params=None, **_):
        params = dict(params or {})
        self.requests.append((endpoint, params))
        if self.fail_on_request == len(self.requests):
            raise InterruptedError_("simulated interruption")

        if endpoint.startswith(NEXT_LINK):
            rows, offset = self.cursors[endpoint]
        else:
            if self.reject_ordered and '$orderby' in params:
                raise MSDynamics365CrmBadRequestError("orderby rejected")
            rows, offset = self._query(params), 0

        response = {'value': [{PK: k, 'name': f'name-{k}'} for k in rows[offset:offset + self.page_size]]}
        if offset + self.page_size < len(rows):
            link = f"{NEXT_LINK}{len(self.cursors)}"
            self.cursors[link] = (rows, offset + self.page_size)
            response['@odata.nextLink'] = link
        return response


def make_stream(source, selected=True, key_properties=None, **attrs):
    client = MagicMock()
    client.max_pagesize = 5000
    client.config = {}
    client.base_url = BASE_URL
    client.make_request.side_effect = source.make_request

    stream = FullTableStream(client=client)
    stream.tap_stream_id = "competitor"
    stream.path = "competitors"
    stream.key_properties = [PK] if key_properties is None else key_properties
    stream.schema = {}
    stream.catalog = MagicMock()
    stream.metadata = {(): {"selected": selected}}
    stream.table_type = "Standard"
    for name, value in attrs.items():
        setattr(stream, name, value)
    return stream


class CheckpointTestCase(unittest.TestCase):
    """Runs stream.sync with write_record / write_state captured in order."""

    def run_sync(self, stream, state, raises=None):
        self.events = []
        transformer = MagicMock()
        transformer.transform.side_effect = lambda record, schema, meta: record

        def record_event(kind):
            return lambda *args, **kwargs: self.events.append(
                (kind, copy.deepcopy(args[1] if kind == 'record' else args[0])))

        with patch(f"{ABSTRACTS}.write_record", side_effect=record_event('record')), \
                patch(f"{ABSTRACTS}.write_state", side_effect=record_event('state')):
            if raises:
                with self.assertRaises(raises):
                    stream.sync(state=state, transformer=transformer)
                return None
            return stream.sync(state=state, transformer=transformer)

    @property
    def written_keys(self):
        return [data[PK] for kind, data in self.events if kind == 'record']

    @property
    def states(self):
        return [data for kind, data in self.events if kind == 'state']

    @staticmethod
    def stream_bookmark(state, stream="competitor"):
        return state.get('bookmarks', {}).get(stream)


class TestCheckpointing(CheckpointTestCase):

    def test_state_emitted_after_each_full_page_and_cleared_at_end(self):
        keys = make_keys(7)
        ordered = sorted(keys, key=sql_guid_sort_key)
        source = FakeSource(keys, page_size=3)
        state = {'currently_syncing': 'competitor', 'bookmarks': {'other': {'modifiedon': 'x'}}}

        total = self.run_sync(make_stream(source), state)

        self.assertEqual(total, 7)
        self.assertEqual(self.written_keys, ordered)
        # 7 rows / page of 3 -> pages 1 and 2 checkpoint, the last page does not.
        checkpoints = [self.stream_bookmark(s) for s in self.states[:-1]]
        self.assertEqual(checkpoints, [
            {'resume_after': ordered[2], 'resume_order': ORDER},
            {'resume_after': ordered[5], 'resume_order': ORDER},
        ])
        # The state is emitted straight after the page's last record.
        for index, (kind, data) in enumerate(self.events):
            if kind == 'state' and self.stream_bookmark(data):
                last_key = data['bookmarks']['competitor']['resume_after']
                self.assertEqual(self.events[index - 1][1][PK], last_key)
        # The final state leaves no trace of the stream, and nothing is left live.
        self.assertEqual(self.states[-1], {'currently_syncing': 'competitor',
                                           'bookmarks': {'other': {'modifiedon': 'x'}}})
        self.assertIsNone(self.stream_bookmark(state))

    def test_single_page_stream_writes_no_state(self):
        source = FakeSource(make_keys(3), page_size=5)
        self.run_sync(make_stream(source), {})
        self.assertEqual(len(self.written_keys), 3)
        self.assertEqual(self.states, [])

    def test_first_request_is_ordered_by_primary_key(self):
        source = FakeSource(make_keys(2), page_size=5)
        self.run_sync(make_stream(source), {})
        self.assertEqual(source.requests[0][1], {'$orderby': ORDER})

    def test_resume_reads_only_remaining_records_and_keeps_checkpointing(self):
        keys = make_keys(10)
        ordered = sorted(keys, key=sql_guid_sort_key)
        source = FakeSource(keys, page_size=3)
        state = {'bookmarks': {'competitor': {'resume_after': ordered[2], 'resume_order': ORDER}}}

        self.run_sync(make_stream(source), state)

        self.assertEqual(self.written_keys, ordered[3:])
        self.assertEqual(source.requests[0][1],
                         {'$orderby': ORDER, '$filter': f"{PK} gt {ordered[2]}"})
        # The filter is only on the initial request; the nextLink carries it afterwards.
        self.assertEqual(source.requests[1][1], {})
        # Checkpointing continues from the resumed position.
        self.assertEqual(self.stream_bookmark(self.states[0]),
                         {'resume_after': ordered[5], 'resume_order': ORDER})
        self.assertIsNone(self.stream_bookmark(self.states[-1]))

    def test_interrupted_run_plus_resumed_run_equals_uninterrupted_run(self):
        keys = make_keys(23, seed=7)
        baseline_source = FakeSource(keys, page_size=5)
        self.run_sync(make_stream(baseline_source), {})
        baseline = self.written_keys

        # Request 4 is the 4th page: three pages are written, then it dies.
        source = FakeSource(keys, page_size=5, fail_on_request=4)
        self.run_sync(make_stream(source), {}, raises=InterruptedError_)
        first_run = self.written_keys
        last_state = self.states[-1]
        self.assertEqual(len(first_run), 15)
        self.assertEqual(self.stream_bookmark(last_state)['resume_after'], baseline[14])

        resumed_source = FakeSource(keys, page_size=5)
        self.run_sync(make_stream(resumed_source), copy.deepcopy(last_state))
        resumed_run = self.written_keys

        self.assertEqual(first_run + resumed_run, baseline)
        self.assertEqual(len(set(first_run) & set(resumed_run)), 0)
        self.assertEqual(sorted(first_run + resumed_run), sorted(keys))

    def test_stale_fields_are_cleared_even_when_stream_has_one_page(self):
        keys = make_keys(2)
        source = FakeSource(keys, page_size=5)
        state = {'bookmarks': {'competitor': {'resume_after': keys[0], 'resume_order': 'other asc'}}}
        self.run_sync(make_stream(source), state)
        # Order doesn't match -> full load from the start, and the leftover is cleared.
        self.assertEqual(len(self.written_keys), 2)
        self.assertEqual(source.requests[0][1], {'$orderby': ORDER})
        self.assertEqual(self.states, [{'bookmarks': {}}])
        self.assertIsNone(self.stream_bookmark(state))

    def test_emitted_state_excludes_bookmarks_other_streams_advanced_in_memory(self):
        keys = make_keys(7)
        source = FakeSource(keys, page_size=3)
        state = {'bookmarks': {'other': {'modifiedon': 'old'}}}
        stream = make_stream(source)

        transformer = MagicMock()

        def transform(record, schema, meta):
            # Something else advances the live state while this stream runs.
            state['bookmarks']['other']['modifiedon'] = 'advanced'
            return record

        transformer.transform.side_effect = transform
        emitted = []
        with patch(f"{ABSTRACTS}.write_record"), \
                patch(f"{ABSTRACTS}.write_state", side_effect=lambda s: emitted.append(copy.deepcopy(s))):
            stream.sync(state=state, transformer=transformer)

        self.assertTrue(emitted)
        for snapshot in emitted:
            self.assertEqual(snapshot['bookmarks']['other'], {'modifiedon': 'old'})

    def test_resume_filter_applies_when_the_page_size_is_small(self):
        keys = make_keys(6)
        ordered = sorted(keys, key=sql_guid_sort_key)
        source = FakeSource(keys, page_size=2)
        state = {'bookmarks': {'competitor': {'resume_after': ordered[1], 'resume_order': ORDER}}}
        self.run_sync(make_stream(source), state)
        self.assertEqual(self.written_keys, ordered[2:])


class TestIneligibleStreams(CheckpointTestCase):

    def assert_plain_load(self, stream, source, expected_count):
        self.run_sync(stream, {})
        self.assertEqual(len(self.written_keys), expected_count)
        self.assertEqual(self.states, [])
        self.assertNotIn('$orderby', source.requests[0][1])
        self.assertNotIn('$filter', source.requests[0][1])

    def test_unselected_stream_writes_nothing_and_leaves_state_alone(self):
        source = FakeSource(make_keys(5), page_size=2)
        state = {'bookmarks': {'competitor': {'resume_after': make_keys(1)[0], 'resume_order': ORDER}}}
        before = copy.deepcopy(state)
        self.run_sync(make_stream(source, selected=False), state)
        self.assertEqual(self.written_keys, [])
        self.assertEqual(self.states, [])
        self.assertEqual(state, before)
        self.assertNotIn('$orderby', source.requests[0][1])

    def test_composite_or_missing_key_is_ineligible(self):
        for key_properties in ([], [PK, 'other'], [None], ['']):
            with self.subTest(key_properties=key_properties):
                source = FakeSource(make_keys(5), page_size=2)
                self.assert_plain_load(make_stream(source, key_properties=key_properties), source, 5)

    def test_child_stream_is_ineligible(self):
        source = FakeSource(make_keys(5), page_size=2)
        self.assert_plain_load(make_stream(source, parent="account"), source, 5)

    def test_stream_with_descendant_is_ineligible(self):
        for attr in ({'children': ['child']}, {'child_to_sync': [MagicMock()]}):
            with self.subTest(attr=list(attr)):
                source = FakeSource(make_keys(5), page_size=2)
                self.assert_plain_load(make_stream(source, **attr), source, 5)

    def test_table_type_other_than_standard_or_unknown_is_ineligible(self):
        for table_type in ("Virtual", "Elastic", "", None):
            with self.subTest(table_type=table_type):
                source = FakeSource(make_keys(5), page_size=2)
                self.assert_plain_load(make_stream(source, table_type=table_type), source, 5)

    def test_excluded_stream_is_ineligible(self):
        source = FakeSource(make_keys(5), page_size=2)
        stream = make_stream(source)
        stream.tap_stream_id = "systemuserauthorizationchangetracker"
        self.assert_plain_load(stream, source, 5)

    def test_source_ignoring_orderby_cannot_lose_rows_on_resume(self):
        """A source that ignores $orderby could emit a checkpoint before any
        violation is visible and then silently skip rows on resume. Such a
        source (not a Standard table) must never checkpoint at all."""
        a, b, c, d = sorted(make_keys(4), key=sql_guid_sort_key)
        natural = [b, c, a, d]

        source = FakeSource(natural, page_size=2, honour_order=False, fail_on_request=2)
        self.run_sync(make_stream(source, table_type="Virtual"), {}, raises=InterruptedError_)

        self.assertEqual(self.states, [])  # nothing to resume from, so nothing can be skipped

    def test_stream_with_own_orderby_is_ineligible(self):
        source = FakeSource(make_keys(5), page_size=2)
        stream = make_stream(source, params={'$orderby': 'name asc'})
        self.run_sync(stream, {})
        self.assertEqual(self.states, [])
        self.assertEqual(source.requests[0][1], {'$orderby': 'name asc'})

    def test_ineligible_root_stream_still_clears_a_stale_checkpoint(self):
        source = FakeSource(make_keys(3), page_size=5)
        state = {'bookmarks': {'competitor': {'resume_after': make_keys(1)[0], 'resume_order': ORDER},
                               'other': {'modifiedon': 'x'}}}
        self.run_sync(make_stream(source, children=['child']), state)
        self.assertEqual(self.states, [{'bookmarks': {'other': {'modifiedon': 'x'}}}])
        self.assertIsNone(self.stream_bookmark(state))

    def test_child_stream_never_touches_checkpoint_state(self):
        source = FakeSource(make_keys(3), page_size=5)
        state = {'bookmarks': {'competitor': {'resume_after': 'x'}}}
        self.run_sync(make_stream(source, parent="account"), state)
        self.assertEqual(self.states, [])
        self.assertEqual(state, {'bookmarks': {'competitor': {'resume_after': 'x'}}})


class TestOrderGuard(CheckpointTestCase):

    def test_out_of_order_records_stop_checkpoints_and_withdraw_written_one(self):
        keys = make_keys(9)
        # A source that ignores $orderby: page 1 happens to look ordered, page 2 is not.
        ordered = sorted(keys, key=sql_guid_sort_key)
        page_one = ordered[:3]
        rest = list(reversed(ordered[3:]))
        source = FakeSource(page_one + rest, page_size=3, honour_order=False)

        self.run_sync(make_stream(source), {})

        self.assertEqual(sorted(self.written_keys), sorted(keys))  # nothing lost
        bookmarks = [self.stream_bookmark(s) for s in self.states]
        self.assertEqual(bookmarks[0], {'resume_after': page_one[-1], 'resume_order': ORDER})
        # Withdrawn once the violation is seen, and no checkpoint is written afterwards.
        self.assertEqual(bookmarks[1:], [None])

    def test_checkpoint_is_withdrawn_immediately_so_a_later_interruption_cannot_resume_from_it(self):
        keys = make_keys(9)
        ordered = sorted(keys, key=sql_guid_sort_key)
        source = FakeSource(ordered[:3] + list(reversed(ordered[3:])), page_size=3,
                            honour_order=False, fail_on_request=3)

        self.run_sync(make_stream(source), {}, raises=InterruptedError_)

        self.assertEqual(len(self.states), 2)
        self.assertIsNotNone(self.stream_bookmark(self.states[0]))
        self.assertIsNone(self.stream_bookmark(self.states[-1]))

    def test_string_ordered_source_is_not_trusted(self):
        """A non-SQL-backed entity that sorts GUIDs as strings trips the guard."""
        keys = make_keys(12, seed=3)
        source = FakeSource(keys, page_size=4, sort_key=lambda k: k)
        self.run_sync(make_stream(source), {})
        self.assertEqual(sorted(self.written_keys), sorted(keys))
        # The violation is on page 1, before any checkpoint exists: nothing is ever emitted.
        self.assertEqual(self.states, [])

    def test_bad_keys_stop_checkpointing(self):
        for label, bad in (("missing", None), ("blank", ""), ("wrong type", 5), ("not a guid", "abc"),
                           ("trailing newline", make_keys(1, seed=99)[0] + "\n")):
            with self.subTest(bad=label):
                keys = make_keys(6)
                source = FakeSource(keys, page_size=3)
                original = source.make_request

                def make_request(method, endpoint, headers=None, params=None, _o=original, _b=bad, **kw):
                    response = _o(method, endpoint, headers=headers, params=params)
                    if response['value']:
                        response['value'][-1][PK] = _b
                    return response

                source.make_request = make_request
                stream = make_stream(source)
                stream.client.make_request.side_effect = make_request
                self.run_sync(stream, {})
                self.assertEqual(len(self.written_keys), 6)
                self.assertEqual([s for s in self.states if self.stream_bookmark(s)], [])

    def test_duplicate_key_is_treated_as_order_violation(self):
        keys = make_keys(6)
        source = FakeSource(keys + [keys[0]], page_size=3)
        self.run_sync(make_stream(source), {})
        self.assertTrue(all(self.stream_bookmark(s) is None for s in self.states[1:]))

    def test_violation_on_resumed_read_restarts_as_plain_full_load(self):
        keys = make_keys(8)
        source = FakeSource(keys, page_size=3, sort_key=lambda k: k, honour_order=True)
        # Saved position valid in shape, but the source orders differently.
        saved = sorted(keys)[2]
        state = {'bookmarks': {'competitor': {'resume_after': saved, 'resume_order': ORDER}}}

        self.run_sync(make_stream(source), state)

        # The read that restarted must cover every row, not just the tail.
        self.assertTrue(set(keys).issubset(set(self.written_keys)))
        self.assertNotIn('$orderby', source.requests[-1][1])
        self.assertIsNone(self.stream_bookmark(self.states[-1]))
        self.assertIsNone(self.stream_bookmark(state))


class TestFallbacks(CheckpointTestCase):

    def test_rejected_ordered_query_falls_back_to_plain_full_load(self):
        keys = make_keys(5)
        source = FakeSource(keys, page_size=2, reject_ordered=True)
        state = {'bookmarks': {'competitor': {'resume_after': keys[0], 'resume_order': ORDER}}}

        self.run_sync(make_stream(source), state)

        self.assertEqual(sorted(self.written_keys), sorted(keys))
        self.assertIn('$orderby', source.requests[0][1])
        self.assertEqual(source.requests[1][1], {})
        # Only the clearing state, never a checkpoint.
        self.assertEqual(self.states, [{'bookmarks': {}}])
        self.assertIsNone(self.stream_bookmark(state))

    def test_error_after_first_page_is_not_swallowed_and_keeps_checkpoint(self):
        keys = make_keys(9)
        source = FakeSource(keys, page_size=3)
        original = source.make_request
        calls = []

        def make_request(method, endpoint, headers=None, params=None, **kw):
            calls.append(endpoint)
            if len(calls) == 2:
                raise MSDynamics365CrmBadRequestError("later page rejected")
            return original(method, endpoint, headers=headers, params=params)

        stream = make_stream(source)
        stream.client.make_request.side_effect = make_request
        self.run_sync(stream, {}, raises=MSDynamics365CrmBadRequestError)
        self.assertEqual(len(self.states), 1)
        self.assertIsNotNone(self.stream_bookmark(self.states[0]))

    def test_non_query_errors_on_first_request_propagate(self):
        source = FakeSource(make_keys(3), page_size=2)
        stream = make_stream(source)
        stream.client.make_request.side_effect = MSDynamics365CrmInternalServerError("down")
        self.run_sync(stream, {}, raises=MSDynamics365CrmInternalServerError)
        self.assertEqual(self.states, [])

    def test_invalid_saved_state_is_ignored_without_crashing(self):
        keys = make_keys(4)
        cases = {
            'bookmarks not a dict': {'bookmarks': []},
            'stream bookmark not a dict': {'bookmarks': {'competitor': 'oops'}},
            'position missing': {'bookmarks': {'competitor': {'resume_order': ORDER}}},
            'position wrong type': {'bookmarks': {'competitor': {'resume_after': 5, 'resume_order': ORDER}}},
            'position not a guid': {'bookmarks': {'competitor': {'resume_after': 'zzz', 'resume_order': ORDER}}},
            'filter injection': {'bookmarks': {'competitor': {
                'resume_after': f"{keys[0]} or 1 eq 1", 'resume_order': ORDER}}},
            'trailing newline': {'bookmarks': {'competitor': {
                'resume_after': f"{keys[0]}\n", 'resume_order': ORDER}}},
            'order missing': {'bookmarks': {'competitor': {'resume_after': keys[0]}}},
            'different order': {'bookmarks': {'competitor': {'resume_after': keys[0], 'resume_order': 'name asc'}}},
        }
        for label, state in cases.items():
            with self.subTest(case=label):
                source = FakeSource(keys, page_size=10)
                self.run_sync(make_stream(source), copy.deepcopy(state))
                self.assertEqual(len(self.written_keys), 4)
                self.assertEqual(source.requests[0][1], {'$orderby': ORDER})


class TestGetTableTypes(unittest.TestCase):

    def test_maps_logical_names_to_table_types(self):
        client = MagicMock()
        client.make_request.return_value = {'value': [
            {'LogicalName': 'systemform', 'TableType': 'Standard'},
            {'LogicalName': 'aaduser', 'TableType': 'Virtual'},
            {'LogicalName': None, 'TableType': 'Standard'},
            {'LogicalName': 'noType'},
        ]}
        self.assertEqual(get_table_types(client),
                         {'systemform': 'Standard', 'aaduser': 'Virtual', 'noType': None})
        self.assertEqual(client.make_request.call_args.kwargs['params'],
                         {'$select': 'LogicalName,TableType'})

    def test_request_failure_or_malformed_response_means_nothing_is_known(self):
        client = MagicMock()
        client.make_request.side_effect = MSDynamics365CrmBadRequestError("no TableType")
        self.assertEqual(get_table_types(client), {})
        for response in (None, 'text', {}, {'value': 'x'}, MagicMock()):
            with self.subTest(response=response):
                client.make_request.side_effect = None
                client.make_request.return_value = response
                self.assertEqual(get_table_types(client), {})

    @patch('tap_ms_dynamics_365_crm.streams.streams.get_table_types')
    @patch('tap_ms_dynamics_365_crm.streams.streams.build_entity_metadata')
    @patch('tap_ms_dynamics_365_crm.streams.streams.flatten_entity_attributes')
    def test_get_streams_sets_table_type_on_full_table_streams_for_sync_only(
        self, mock_flatten, mock_build, mock_table_types
    ):
        mock_build.side_effect = lambda client: [{'LogicalName': 'systemform', 'Key': 'formid',
                                                  'EntitySetName': 'systemforms', 'Properties': {}}]
        mock_flatten.return_value = {'formid': {'type': 'Edm.Guid'}}
        mock_table_types.return_value = {'systemform': 'Standard'}
        client = MagicMock()
        client.max_pagesize = 5000
        client.config = {}

        streams = get_streams(client, create_schema=False)
        self.assertEqual(streams['systemform'].table_type, 'Standard')

        mock_table_types.reset_mock()
        with patch.object(BaseStream, 'check_access', return_value=True):
            streams = get_streams(client, create_schema=True)
        mock_table_types.assert_not_called()
        self.assertIsNone(streams['systemform'].table_type)


class TestHelpers(unittest.TestCase):

    def test_resume_filter_is_and_ed_with_existing_filter_in_parentheses(self):
        stream = make_stream(FakeSource([], 1))
        key = make_keys(1)[0]
        params = stream._build_params({'$filter': "a eq 1 or b eq 2", '$select': 'x'}, key)
        self.assertEqual(params['$filter'], f"(a eq 1 or b eq 2) and {PK} gt {key}")
        self.assertEqual(params['$orderby'], ORDER)
        self.assertEqual(params['$select'], 'x')

    def test_params_without_resume_have_no_filter(self):
        stream = make_stream(FakeSource([], 1))
        self.assertEqual(stream._build_params({}, None), {'$orderby': ORDER})

    def test_build_params_does_not_mutate_base_params(self):
        stream = make_stream(FakeSource([], 1))
        base = {'$filter': 'a eq 1'}
        stream._build_params(base, make_keys(1)[0])
        self.assertEqual(base, {'$filter': 'a eq 1'})

    def test_sql_guid_sort_key_follows_sql_server_not_string_order(self):
        first_in_string = "00000000-0000-0000-0000-000000000001"
        last_in_string = "ffffffff-0000-0000-0000-000000000000"
        self.assertLess(first_in_string, last_in_string)
        # SQL Server compares the last group first, so the order is reversed.
        self.assertLess(sql_guid_sort_key(last_in_string), sql_guid_sort_key(first_in_string))

    def test_guid_pattern_rejects_non_guid_values(self):
        self.assertTrue(GUID_PATTERN.match(make_keys(1)[0]))
        for value in ("", "abc", "{%s}" % make_keys(1)[0], make_keys(1)[0] + " or 1 eq 1",
                      make_keys(1)[0] + "\n", make_keys(1)[0] + "\r\n"):
            with self.subTest(value=value):
                self.assertFalse(GUID_PATTERN.match(value))

    def test_get_pages_reports_whether_more_pages_follow(self):
        source = FakeSource(make_keys(5), page_size=2)
        stream = make_stream(source)
        stream.url_endpoint = f"{BASE_URL}/competitors"
        flags = []
        for page in stream.get_pages():
            flags.append((len(page), stream.has_next_page))
        self.assertEqual(flags, [(2, True), (2, True), (1, False)])
