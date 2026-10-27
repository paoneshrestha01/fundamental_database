import sys
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'scripts')]
import scrape_and_alert as scraper
announcement_map = scraper.announcement_map
fiscal_year_start = scraper.fiscal_year_start
from pead_metrics_lib import compute_sue_for_symbol, event_metrics, recency_metrics, add_scores
from export_stock_screener import build_screener, send_discord_file
from price_history import load_ohlcv, PriceDataUnavailable, find_symbol_file, PriceHistory


class PeadTests(unittest.TestCase):
    def test_disclosure_matching(self):
        record = dict(symbol='ENL', title='4th quarter report of ENL',
                      message='Emerging Nepal Limited has published its fourth quarter report of the fiscal year 2082/83',
                      date='2026-08-13')
        records = [record, dict(record, date='2026-08-15'), dict(record, symbol='OTHER', date='2026-08-01')]
        records += [dict(record, title='Cash dividend', message='Dividend for fiscal year 2082/83', date='2026-07-01')]
        self.assertEqual(announcement_map(records, 'ENL'), {(2082, 4): '2026-08-13'})
        self.assertEqual(fiscal_year_start('082/083'), 2082)
        self.assertEqual(fiscal_year_start('2082-2083'), 2082)
        self.assertEqual(announcement_map([dict(record, date='2083-08-13', message='fiscal year 2082/84')], 'ENL'), {})

    def test_migration_and_preserve_dates(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/'test.db'
            conn = scraper.init_db(path)
            conn.execute('ALTER TABLE fundamentals DROP COLUMN announcementDate')
            conn.commit()
            conn.close()
            conn = scraper.init_db(path)
            conn.close()
            conn = scraper.init_db(path)
            report = dict(fiscal_year='082/083', quarter='q4', eps=2.7)
            notice = dict(symbol='ENL', title='4th quarter report', message='fiscal year 2082/83', date='2026-08-13')
            with patch.object(scraper, 'fetch_reports', return_value=[report]), patch.object(scraper, 'fetch_announcements', return_value=[notice]):
                scraper.scrape_symbol('ENL', 207, conn, 'now')
            with patch.object(scraper, 'fetch_reports', return_value=[report]), patch.object(scraper, 'fetch_announcements', side_effect=ValueError('bad response')):
                self.assertIn('announcement_fetch_failed', scraper.scrape_symbol('ENL', 207, conn, 'later')[2])
            self.assertEqual(conn.execute('SELECT announcementDate FROM fundamentals').fetchone()[0], '2026-08-13')
            conn.close()

    def test_all_active_including_no_report(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/'test.db'
            conn = scraper.init_db(path)
            conn.executemany('INSERT INTO stocks(id,symbol,sector,is_delisted,is_merged) VALUES(?,?,?,?,?)',
                             [(1,'NO_REPORT',1,0,0),(2,'ENL',6,0,0),(3,'OLD',1,1,0),(4,'MERGED',1,0,1),(5,'FUND',13,0,0)])
            row = scraper.row_from_quarter('ENL',2,dict(fiscal_year='082/083',quarter='q4',eps=2.7,announcementDate='2026-08-13'),'now')
            conn.execute(scraper.INSERT_SQL,row)
            conn.commit(); conn.close()
            result = build_screener(path,None,pd.Timestamp('2026-09-20')).set_index('Symbol')
            self.assertEqual(set(result.index), {'NO_REPORT','ENL'})
            self.assertEqual(result.loc['ENL','Days Since Announcement'],38)
            self.assertEqual(result.loc['NO_REPORT','Report Status'],'no_quarterly_report')
            self.assertTrue(result['Composite Score'].isna().all())

    def test_sue_independent_arithmetic(self):
        data = pd.DataFrame([{'_fy': y, '_q': q, 'eps': (y-2070)**2 + q*(y-2070)**3/100}
                             for y in range(2070,2077) for q in range(1,5)])
        result = compute_sue_for_symbol(data,'eps')
        i = len(data)-1
        prior = data[(data._q==4) & (data._fy>=2072) & (data._fy<2076)].eps.to_numpy()
        expected = prior[-1] + np.diff(prior).mean()
        self.assertAlmostEqual(result.iloc[i].eps_expected, expected)
        surprises = result.iloc[:i].eps_surprise.dropna().to_numpy()
        self.assertAlmostEqual(result.iloc[i].eps_sue,(data.iloc[i].eps-expected)/np.std(surprises))
        diffs = [data.iloc[j].eps-data.iloc[j-4].eps for j in range(i-8,i)]
        self.assertAlmostEqual(result.iloc[i].eps_seasonal_sue,(data.iloc[i].eps-data.iloc[i-4].eps)/np.std(diffs,ddof=1))
        changed = data.copy(); changed.loc[i,'eps'] += 1000
        earlier = compute_sue_for_symbol(changed,'eps').iloc[:i]
        pd.testing.assert_series_equal(earlier.eps_sue,result.iloc[:i].eps_sue)

    def test_missing_season_and_zero_variance(self):
        data = pd.DataFrame([{'_fy':y,'_q':q,'eps':1.0} for y in range(2070,2078) for q in range(1,5)])
        result = compute_sue_for_symbol(data,'eps')
        self.assertTrue(result.eps_sue.isna().all())
        data = data[~((data._fy==2076)&(data._q==4))]
        self.assertTrue(pd.isna(compute_sue_for_symbol(data,'eps').iloc[-1].eps_surprise))

    def test_ear_shared_dates_and_completion(self):
        dates = pd.date_range('2026-08-01',periods=10)
        stock = pd.DataFrame({'close':np.arange(100.,110.)},index=dates)
        market = pd.DataFrame({'close':np.arange(200.,210.)},index=dates)
        result = event_metrics(stock,market,dates[5],dates[-1])
        self.assertAlmostEqual(result['EAR (%)'],((106/102-1)-(206/202-1))*100)
        self.assertEqual(result['EAR Start Date'],'2026-08-03')
        self.assertEqual(event_metrics(stock.drop(dates[3]),market,dates[5],dates[-1])['EAR Status'],'missing_stock_event_sessions')
        self.assertEqual(event_metrics(stock,market,dates[5],dates[5])['EAR Status'],'incomplete_event_window')
        self.assertEqual(event_metrics(stock,market,dates[5],dates[4])['EAR Status'],'future_announcement')

    def test_rr_past_only_full_history_and_ties(self):
        dates = pd.date_range('2025-01-01','2026-09-20')
        prices = pd.DataFrame({'close':100.},index=dates)
        event = pd.Timestamp('2026-08-13')
        prices.loc['2026-08-14':,'close'] = 10000
        self.assertEqual(recency_metrics(prices,event)['value'],1.0)
        self.assertEqual(recency_metrics(prices.loc['2026-07-01':],event)['status'],'insufficient_52_week_history')
        past_gap = prices.drop(prices.loc['2026-07-01':'2026-08-13'].index)
        self.assertEqual(recency_metrics(past_gap,event)['status'],'stale_or_missing_prices')

    def test_incomplete_scores_not_ranked(self):
        df = pd.DataFrame({'Symbol':['A','B','C'],'SUE (EPS)':[1.,2.,100.],
                           'EAR (%)':[1.,2.,np.nan],'Recency Ratio (RR)':[.3,.9,1.],
                           'Days Since Announcement':[3,30,2], 'SUE Seasonal 8Q (EPS)':[1.,2.,3.],
                           'SUE (Net Profit)':[1.,2.,3.]})
        result = add_scores(df).set_index('Symbol')
        self.assertTrue(pd.isna(result.loc['C','Composite Score']))
        self.assertTrue(result.loc['A','Recent Complete Signal'])
        self.assertFalse(result.loc['B','Recent Complete Signal'])

    def test_prices_and_lfs(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'ENL_adjusted.csv'
            p.write_text('version https://git-lfs.github.com/spec/v1\n')
            with self.assertRaises(PriceDataUnavailable): load_ohlcv(p)
            p.write_text('time,close\n2026-08-13,100\n2026-08-14,110\n')
            self.assertEqual(len(load_ohlcv(p)),2)
            for name in ['ENL_2026_08_13_adjusted.csv','ENL_2026_09_20_adjusted.csv']:
                (Path(d)/name).touch()
            self.assertEqual(find_symbol_file(Path(d),'ENL').name,'ENL_2026_09_20_adjusted.csv')

    def test_discord_failure(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'s.csv'; p.write_text('Symbol\nENL\n')
            with patch('export_stock_screener.requests.post') as post:
                post.return_value.status_code=429
                with self.assertRaisesRegex(RuntimeError,'HTTP 429'):
                    send_discord_file('https://example.invalid',p,'test')

    def test_duplicate_fiscal_alias_conflict(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'db.sqlite'
            conn=scraper.init_db(path)
            conn.execute("INSERT INTO stocks(id,symbol,sector) VALUES(1,'DDBL',1)")
            for fy,eps in [('074/75',3.22),('074/075',31.95)]:
                conn.execute(scraper.INSERT_SQL,scraper.row_from_quarter('DDBL',1,
                    dict(fiscal_year=fy,quarter='q2',eps=eps),'now'))
            conn.commit(); conn.close()
            frame=build_screener(path,None,pd.Timestamp('2026-09-20'))
            self.assertEqual(len(frame),1)
            self.assertTrue(pd.isna(frame.iloc[0]['New EPS']))
            self.assertEqual(frame.iloc[0]['Duplicate Fiscal Rows'],2)

    def test_announcement_pagination(self):
        with patch.object(scraper,'api_get',side_effect=[
            {'results':[{'id':1}],'next':'https://chukul.com/api/report/?symbol=ENL&page=2'},
            {'results':[{'id':2}],'next':None}]) as get:
            self.assertEqual(scraper.fetch_announcements('ENL'),[{'id':1},{'id':2}])
            self.assertEqual(get.call_args_list[1].args[0],'report/?symbol=ENL&page=2')

    def test_bad_closes_are_gaps_not_fatal(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'SMH_adjusted.csv'
            p.write_text('time,close\n2026-08-01,100\n2026-08-02,0\n2026-08-03,-5\n2026-08-04,inf\n2026-08-05,bad\n2026-08-06,110\n')
            prices=load_ohlcv(p)
            self.assertEqual(len(prices),6)
            self.assertEqual(prices.close.isna().sum(),4)
            self.assertEqual(prices.attrs['invalid_close_rows'],4)
            market=pd.DataFrame({'close':200.},index=prices.index)
            self.assertEqual(event_metrics(prices,market,prices.index[4],prices.index[-1])['EAR Status'],'missing_stock_event_sessions')
            self.assertEqual(recency_metrics(prices,prices.index[-1])['status'],'invalid_close_in_52_week_window')

    def test_bad_dates_and_duplicate_conflicts_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'SMH_adjusted.csv'
            p.write_text('time,close\nnot-a-date,100\n2026-08-01,100\n2026-08-01,110\n2026-08-02,120\n')
            prices=load_ohlcv(p)
            self.assertEqual(prices.attrs['invalid_date_rows'],1)
            self.assertEqual(prices.attrs['duplicate_date_rows'],2)
            self.assertTrue(pd.isna(prices.close.iloc[0]))
            self.assertEqual(recency_metrics(prices,pd.Timestamp('2026-08-03'))['status'],'unlocatable_invalid_date_rows')

    def test_bad_file_does_not_block_other_stocks(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d)
            (folder/'SMH_adjusted.csv').write_text('wrong,columns\n1,2\n')
            (folder/'ENL_adjusted.csv').write_text('time,close\n2026-08-13,100\n')
            prices=PriceHistory(folder,folder)
            self.assertIsNone(prices.get('SMH'))
            self.assertIn('missing date/close columns',prices.errors['SMH'])
            self.assertEqual(prices.get('ENL').close.iloc[0],100)

    def test_export_retains_stock_with_bad_prices(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d)
            conn=scraper.init_db(folder/'db.sqlite')
            conn.execute("INSERT INTO stocks(id,symbol,sector) VALUES(1,'SMH',1)")
            conn.commit(); conn.close()
            (folder/'SMH_adjusted.csv').write_text('time,close\n2026-09-20,0\n')
            frame=build_screener(folder/'db.sqlite',PriceHistory(folder,folder),pd.Timestamp('2026-09-20'))
            self.assertEqual(frame.iloc[0]['Symbol'],'SMH')
            self.assertEqual(frame.iloc[0]['Invalid Close Rows'],1)
            self.assertTrue(pd.isna(frame.iloc[0]['Latest Price Date']))
            self.assertTrue(pd.isna(frame.iloc[0]['Composite Score']))


if __name__=='__main__':
    unittest.main()
