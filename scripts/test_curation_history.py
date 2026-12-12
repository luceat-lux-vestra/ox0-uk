"""Historical search partition completeness and budget regression tests."""
from datetime import datetime, timezone
import unittest

import curation_core as core
import github_source as gh
from test_focus_curation import fixture_policy, Scripted, search_page


NOW = datetime(2008, 1, 4, tzinfo=timezone.utc)
QUERY = "author:example is:issue is:public"


def item(identity, day):
    return {"id": identity, "created_at": day + "T00:00:00Z"}


class FakeSearch:
    def __init__(self, results):
        self.results = results
        self.calls = []

    def search(self, query):
        self.calls.append(query)
        result = self.results[query]
        if isinstance(result, Exception):
            raise result
        return result


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.p = fixture_policy()
        self.p["collection"]["max_history_queries"] = 5
        self.left = QUERY + " created:<2008-01-03"
        self.right = QUERY + " created:>=2008-01-03"

    def test_normal_query_no_extra_calls(self):
        rows = [item(1, "2008-01-03")]
        api = FakeSearch({QUERY: rows})
        self.assertEqual(gh.search_history(api, QUERY, NOW, self.p), rows)
        self.assertEqual(api.calls, [QUERY])

    def test_overflow_uses_disjoint_ranges_including_boundary(self):
        rows = [item(1, "2008-01-02"), item(2, "2008-01-03")]
        api = FakeSearch({QUERY: gh.SearchCapacityError(2),
                          self.left: rows[:1], self.right: rows[1:]})
        self.assertEqual(gh.search_history(api, QUERY, NOW, self.p), rows)
        self.assertEqual(api.calls, [QUERY, self.left, self.right])

    def test_recursive_overflow_preserves_open_lower_range(self):
        rows = [item(1, "2007-01-01"), item(2, "2008-01-02"), item(3, "2008-01-03")]
        api = FakeSearch({QUERY: gh.SearchCapacityError(3),
                          self.left: gh.SearchCapacityError(2),
                          QUERY + " created:<2008-01-02": rows[:1],
                          QUERY + " created:>=2008-01-02 created:<2008-01-03": rows[1:2],
                          self.right: rows[2:]})
        self.assertEqual(gh.search_history(api, QUERY, NOW, self.p), rows)

    def test_parent_child_count_mismatch_fails(self):
        api = FakeSearch({QUERY: gh.SearchCapacityError(3),
                          self.left: [item(1, "2008-01-02")],
                          self.right: [item(2, "2008-01-03")]})
        with self.assertRaisesRegex(core.CollectionError, "total changed"):
            gh.search_history(api, QUERY, NOW, self.p)

    def test_out_of_range_item_fails(self):
        api = FakeSearch({QUERY: gh.SearchCapacityError(2),
                          self.left: [item(1, "2008-01-03")],
                          self.right: [item(2, "2008-01-04")]})
        with self.assertRaisesRegex(core.CollectionError, "out-of-range"):
            gh.search_history(api, QUERY, NOW, self.p)

    def test_duplicate_across_partitions_fails(self):
        api = FakeSearch({QUERY: gh.SearchCapacityError(2),
                          self.left: [item(1, "2008-01-02")],
                          self.right: [item(1, "2008-01-03")]})
        with self.assertRaisesRegex(core.CollectionError, "duplicate"):
            gh.search_history(api, QUERY, NOW, self.p)

    def test_budget_and_single_day_overflow_fail(self):
        self.p["collection"]["max_history_queries"] = 1
        api = FakeSearch({QUERY: gh.SearchCapacityError(2)})
        with self.assertRaisesRegex(core.CollectionError, "budget exhausted"):
            gh.search_history(api, QUERY, NOW, self.p)
        self.p["collection"]["max_history_queries"] = 32
        api = FakeSearch({QUERY: gh.SearchCapacityError(2),
                          self.left: gh.SearchCapacityError(2),
                          QUERY + " created:<2008-01-02": gh.SearchCapacityError(2)})
        with self.assertRaisesRegex(core.CollectionError, "day exceeds capacity"):
            gh.search_history(api, QUERY, NOW, self.p)

    def test_other_collection_errors_do_not_split(self):
        api = FakeSearch({QUERY: core.CollectionError("incomplete search")})
        with self.assertRaisesRegex(core.CollectionError, "incomplete search"):
            gh.search_history(api, QUERY, NOW, self.p)
        self.assertEqual(api.calls, [QUERY])

    def test_only_first_page_overflow_is_capacity_error(self):
        api = Scripted([search_page(1001, 1)])
        with self.assertRaises(gh.SearchCapacityError) as caught:
            api.search(QUERY)
        self.assertEqual(caught.exception.count, 1001)
        api = Scripted([search_page(3, 1, 2), search_page(1001, 3)])
        with self.assertRaisesRegex(core.CollectionError, "total changed"):
            api.search(QUERY)


if __name__ == "__main__":
    unittest.main()
