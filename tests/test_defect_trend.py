import json
import os
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import defect_trend as trend
import generate_defect_dashboard as g

SYNC = "2026-12-22T16:00:00+09:00"


def defect(created="2026-12-16", closed=None):
    props = {"상태": {"type":"status", "status":{"name":"종료"}},
             "심각도": {"type":"select", "select":{"name":"Critical"}}}
    if closed:
        props["종료일"] = {"type":"date", "date":{"start":closed}}
    return g.normalize_page({"id":"A", "created_time":created, "properties":props,
                             "last_edited_time":"2026-12-22T00:00:00Z"})


@patch.dict(os.environ, QA_COMPANY_HOLIDAYS="")
class TrendTests(unittest.TestCase):
    def test_001_002_weekend(self):
        self.assertEqual(trend.business_days(date(2026,12,22)),
                         ["2026-12-"+n for n in ("16","17","18","21","22")])
        self.assertEqual(trend.business_days(date(2026,12,20))[-1], "2026-12-18")

    def test_003_004_calendar(self):
        self.assertEqual(trend.business_days(date(2026,3,2))[-1], "2026-02-27")
        self.assertEqual(trend.business_days(date(2027,1,1))[0], "2026-12-24")
        os.environ["QA_COMPANY_HOLIDAYS"] = "2026-12-22"
        self.assertEqual(trend.business_days(date(2026,12,22))[-1], "2026-12-21")

    def test_008_009_010_019_dates(self):
        row = defect("2026-12-15T15:00:00Z","2026-12-20T15:00:00Z")
        self.assertEqual(g.date_key("2026-12-15T14:59:59Z"), "2026-12-15")
        t = trend.aggregate([row,defect("2026-12-20","2026-12-20") | {"id":"B"}],SYNC)
        self.assertEqual([d["new"] for d in t["days"]], [1,0,0,0,0])
        self.assertEqual([d["closed"] for d in t["days"]], [0,0,0,1,0])
        self.assertEqual((t["new"],t["critical"],t["closed"],t["average"]),(1,1,1,0.2))

    def test_011_012_dedup_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"defects.json"
            old = defect("2026-12-01","2026-12-15")
            path.write_text(json.dumps(dict(identity="db",status="ok",syncedAt="2026-12-15T23:00:00+09:00",data=[old])))
            new = dict(old,status="Reopen",stage="등록")
            rows = trend.collect(g.NormalizedRows([new,new.copy()]),path,"db",SYNC)
            self.assertEqual(len(rows),1)
            self.assertEqual(rows[0]["_changes"][0][-2:],["종료","Reopen"])
            self.assertIsNone(trend.aggregate(rows,SYNC)["delta"])
            path.write_text(json.dumps({"identity":"db","days":{"2026-12-15":{"한패스":0,"GoHanpass":0}}}))
            self.assertFalse(trend.verified_boundaries(path,"other"))
            snapshots = trend.verified_boundaries(path,"db")
            t = trend.aggregate(rows,SYNC,{**snapshots["ALL"],"2026-12-22":1})
            self.assertEqual((t["delta"],t["new"],t["closed"]),(1,0,0))
            with self.assertRaises(ValueError):
                trend.collect(g.NormalizedRows([new,old]),path,"db",SYNC)

    def test_013_014_no_estimates(self):
        row = defect()
        self.assertEqual(row["closedDate"],"")
        self.assertIsNone(trend.aggregate([row],SYNC)["closed"])
        self.assertIsNone(trend.closure_counts([dict(row,closedDate="2026-12-22")]))
        self.assertEqual(trend.aggregate([],SYNC)["new"],0)
        self.assertEqual(trend.aggregate([],SYNC)["average"],0)
        self.assertIn("error",trend.aggregate([],"2040-01-01T00:00:00Z"))
