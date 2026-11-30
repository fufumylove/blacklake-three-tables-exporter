import gzip
import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from deploy.build_corporate_geoip import build
from portal_tools.site_analytics.corporate_context import locate_ip, region_label


class CorporateGeoIPTests(unittest.TestCase):
    def test_bounded_offline_lookup_both_families_and_gaps(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder)/'source.csv.gz'
            dest = Path(folder)/'city.sqlite'
            rows = ('8.8.8.0,8.8.8.255,NA,US,California,Mountain View,0,0\n'
                    '2001:4860::,2001:4860::ffff,NA,US,California,Mountain View,0,0\n').encode()
            source.write_bytes(gzip.compress(rows))
            checksum = hashlib.sha1(rows).hexdigest()
            with self.assertRaises(ValueError): build(source,dest,expected_sha1='invalid',release='test')
            self.assertFalse(dest.exists())
            meta = build(source,dest,expected_sha1=checksum,release='test')
            self.assertEqual(meta['records'],2)
            for ip in ['8.8.8.0','8.8.8.255','2001:4860::','2001:4860::ffff']:
                self.assertEqual(locate_ip(dest,ip)['city'],'Mountain View')
            for ip in ['8.8.7.255','8.8.9.0','2001:4860::1:0']:
                self.assertEqual(locate_ip(dest,ip)['geo_status'],'not_found')
            for ip in ['127.0.0.1','192.168.1.10','::1']:
                self.assertEqual(locate_ip(dest,ip)['geo_status'],'non_public')
            self.assertEqual(locate_ip(dest,'invalid')['geo_status'],'unavailable')
            self.assertEqual(locate_ip(Path(folder)/'missing','8.8.8.8')['geo_status'],'unavailable')
            self.assertFalse((Path(folder)/'missing').exists())
            with sqlite3.connect(dest) as db:
                self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertIn('美国',region_label(locate_ip(dest,'8.8.8.8')))
            with self.assertRaises(ValueError): build(source,dest,expected_sha1=checksum,release='test')

    def test_overlap_rejected_without_publishing_partial_database(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder)/'bad.gz';dest = Path(folder)/'city.sqlite'
            rows = ('8.8.8.0,8.8.8.255,NA,US,,,0,0\n8.8.8.100,8.8.9.0,NA,US,,,0,0\n').encode()
            source.write_bytes(gzip.compress(rows))
            with self.assertRaises(ValueError): build(source,dest,expected_sha1=hashlib.sha1(rows).hexdigest(),release='test')
            self.assertFalse(dest.exists())
            self.assertFalse(dest.with_suffix('.building').exists())
