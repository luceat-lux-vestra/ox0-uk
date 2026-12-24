import unittest

import hub_projection as hp
import publication_index as idx
import public_evidence as evidence
from test_public_evidence import BLOG_KO, EK, feed, head


class PublicDateContractTests(unittest.TestCase):
    def test_all_iso_entry_points_accept_same_verified_offsets(self):
        for value, utc in (
            ("2026-12-23T14:00:00Z", "2026-12-23T14:00:00Z"),
            ("2026-12-23T23:00:00+09:00", "2026-12-23T14:00:00Z"),
            ("2026-12-23T23:59:59.123456+23:59", "2026-12-23T00:00:59.123456Z"),
            ("2026-12-23T00:00:00-23:59", "2026-12-23T23:59:00Z"),
        ):
            with self.subTest(value=value):
                self.assertEqual(evidence.iso_utc(value), utc)
                self.assertEqual(hp.exact_public_date(value), utc)
                # The index verifies the same syntax/offset but intentionally
                # preserves the input representation, as before.
                self.assertEqual(idx.verified_date(value), value)

    def test_all_iso_entry_points_reject_invalid_offsets_and_shapes(self):
        for value in (
            "2026-12-23T14:00:00+00:60",
            "2026-12-23T14:00:00-00:60",
            "2026-12-23T14:00:00+23:60",
            "2026-12-23T14:00:00-24:00",
            "2026-12-23T14:00:00+24:00",
            "2026-12-23T14:00:00+01:99",
            "2026-12-23T14:00:00+01:00:15",
            "2026-12-23T14:00:00",
            "2026-02-30T14:00:00Z",
            "0001-01-01T00:00:00+01:00",
            False, 0,
        ):
            for parse in (evidence.iso_utc, hp.exact_public_date, idx.verified_date):
                with self.subTest(value=value, consumer=parse.__name__), self.assertRaises(
                        (evidence.Blocked, hp.Blocked)):
                    parse(value)
        self.assertEqual(idx.verified_date(None), "")
        self.assertEqual(idx.verified_date(""), "")
        self.assertIsNone(hp.exact_public_date(None))
        self.assertIsNone(hp.exact_public_date(""))

    def test_rss_date_requires_one_complete_time_and_zone(self):
        for value, utc in (
            ("23 Dec 2026 14:00 GMT", "2026-12-23T14:00:00Z"),
            ("Wed, 23 Dec 26 14:00:00 +0900 (JST)", "2026-12-23T05:00:00Z"),
            ("Wed, 23 Dec 2026 14:00:00 EST", "2026-12-23T19:00:00Z"),
        ):
            record, = evidence.parse_blog_rss(feed(BLOG_KO,date=value),"ko",[BLOG_KO])
            self.assertEqual(record.published,utc)
        for value in (
            "Wed, 23 Dec 2026 14:00:00 +0900 15:00:00 GMT",
            "Wed, 23 Dec 2026 14:00:00 GMT +0900",
            "Wed, 23 Dec 2026 14:00:00",
            "Thu, 23 Dec 2026 14:00:00 GMT",
            "Wed, 23 Dec 2026 14:60:00 GMT",
            "Wed, 23 Dec 2026 14:00:00 -0000",
            "Wed, 23 Dec 2026 14:00:00 XYZ",
        ):
            with self.subTest(value=value),self.assertRaises(evidence.Blocked):
                evidence.parse_blog_rss(feed(BLOG_KO,date=value),"ko",[BLOG_KO])

    def test_source_evidence_rejects_malformed_numeric_zones(self):
        for malformed in ("+00:60", "-23:60", "+24:00"):
            with self.subTest(malformed=malformed), self.assertRaises(evidence.Blocked):
                evidence.parse_quartz_head("EK", EK, head(published="2026-12-23T14:00:00" + malformed))
        for zone, utc in (
            ("GMT", "2026-12-23T14:00:00Z"),
            ("+0900 (JST)", "2026-12-23T05:00:00Z"),
            ("-0530", "2026-12-23T19:30:00Z"),
        ):
            value = "Wed, 23 Dec 2026 14:00:00 " + zone
            record, = evidence.parse_blog_rss(feed(BLOG_KO, date=value), "ko", [BLOG_KO])
            self.assertEqual(record.published, utc)
        for zone in ("+0060", "-2360", "+2400", "+0099"):
            value = "Wed, 23 Dec 2026 14:00:00 " + zone
            with self.subTest(zone=zone), self.assertRaises(evidence.Blocked):
                evidence.parse_blog_rss(feed(BLOG_KO, date=value), "ko", [BLOG_KO])


if __name__ == "__main__":
    unittest.main()
