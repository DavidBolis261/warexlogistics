"""Integration checks. Run separately from DriverAPI to isolate the two data packages."""
import os
import secrets
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from data.data_manager import DataManager
from data.dispatch import DispatchConflict
from data.run_progress import stop_summary
from data.order_queries import orders, planning_zone, zone_lookup
from data.outbox import process_one, enqueue
from migrate import migrate
from views.print_labels import parcel_labels


@unittest.skipUnless(os.getenv('WAREX_TEST_PG'), 'requires disposable PostgreSQL')
class DispatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = patch.dict(os.environ, {'DATABASE_URL':os.environ['WAREX_TEST_PG']},clear=True)
        cls.env.start()
        cls.addClassCleanup(cls.env.stop)
        migrate()
        os.environ['WAREX_SCHEMA_MANAGED']='1'
        cls.dm = DataManager()
        cls.dm.set_mode('local')
        cls.engine = cls.dm.store.engine

    def setUp(self):
        offline = patch('requests.sessions.Session.request', side_effect=AssertionError('network disabled'))
        offline.start()
        self.addCleanup(offline.stop)
        self.driver = self.dm.add_driver(dict(name='Dispatch Test'))['driver_id']
        self.token = secrets.token_hex(6)
        self.orders = [self.dm.create_order(dict(customer='Test '+self.token, address='Street',
            address2='Unit 2',suburb='WINDSOR',state='NSW',country='Australia',
            delivery_company='Company',special_instructions='Gate A',pickup_contact='Sender',
            pickup_address='Depot',pickup_suburb='Katoomba',parcels=2,service_level='standard'))['order_id']
            for i in range(2)]

    def test_dispatch_and_parallel_creation(self):
        def book(_):
            return self.dm.create_run('Unzoned',self.driver,'Dispatch Test',self.orders)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(book,range(2)))
        self.assertEqual(sum(r['success'] for r in results),1)
        run = next(r['run_id'] for r in results if r['success'])
        self.assertEqual(self.dm.get_run_orders(run).order_id.tolist(),self.orders)
        self.assertFalse(self.dm.complete_run(run)['success'])
        self.dm.update_order(self.orders[0],status='failed',skip_email=True)
        self.assertFalse(self.dm.complete_run(run)['success'])
        halfway = self.dm.get_runs().set_index('run_id').loc[run]
        self.assertEqual((halfway.progress, halfway.completed, halfway.failed_stops), (50, 0, 1))
        self.dm.update_order(self.orders[1],status='delivered',skip_email=True)
        row=self.dm.get_runs().set_index('run_id').loc[run]
        self.assertEqual((row.status,row.completed,row.progress),('completed',1,100))
        self.assertEqual(stop_summary(row), '2/2 stops finished · 1 delivered · 1 failed')
        self.assertFalse(self.dm.cancel_run(run)['success'])
        self.assertEqual(self.dm.store.get_order_by_id(self.orders[0])['status'],'failed')

    def test_cancelled_run_does_not_inherit_a_later_failure(self):
        run = self.dm.create_run('CBD',self.driver,'Dispatch Test',self.orders)['run_id']
        self.assertTrue(self.dm.cancel_run(run)['success'])
        other = self.dm.create_run('CBD',self.driver,'Dispatch Test',self.orders)['run_id']
        for oid in self.orders:
            self.dm.update_order(oid,status='failed',skip_email=True)
        rows = self.dm.get_runs().set_index('run_id')
        self.assertEqual(stop_summary(rows.loc[run]), '0 delivered · 2 originally assigned')
        self.assertEqual(rows.loc[run].failed_stops, 0)
        self.assertEqual(rows.loc[other].progress, 100)
        self.assertEqual(stop_summary(rows.loc[other]), '2/2 stops finished · 0 delivered · 2 failed')

    def test_stale_assignment_and_cancel(self):
        run = self.dm.create_run('CBD',self.driver,'Dispatch Test',self.orders)['run_id']
        self.dm.update_order(self.orders[0],status='failed',skip_email=True)
        with self.assertRaises(DispatchConflict):
            self.dm.update_order(self.orders[1],driver_id='')
        self.assertTrue(self.dm.cancel_run(run)['success'])
        with self.assertRaises(DispatchConflict):
            self.dm.update_order(self.orders[1],expected_driver=self.driver,status='delivered')
        self.assertEqual(self.dm.store.get_order_by_id(self.orders[0])['status'],'failed')
        self.assertEqual(self.dm.store.get_order_by_id(self.orders[1])['status'],'pending')

    def test_summaries_and_zones(self):
        self.assertIs(self.engine,DataManager().store.engine)
        lookup=zone_lookup(self.dm.get_zones())
        self.assertEqual(planning_zone('', ' BONDI ',lookup),'Eastern Suburbs')
        self.assertEqual(planning_zone('Custom','BONDI',lookup),'Custom')
        self.assertEqual(planning_zone('', 'WINDSOR',lookup),'Unzoned')
        pages=[]
        for page in (1,2):
            df,total=orders(self.engine,search=self.token,zones=['Unzoned'],lookup=lookup,size=1,page=page)
            self.assertEqual(total,2)
            self.assertNotIn('proof_photo',df)
            self.assertEqual(df.iloc[0].pickup_address,'Depot')
            self.assertEqual(df.iloc[0].special_instructions,'Gate A')
            self.assertEqual(df.iloc[0].delivery_company,'Company')
            self.assertEqual(df.iloc[0].address2,'Unit 2')
            pages.extend(df.order_id)
        self.assertCountEqual(pages,self.orders)
        with self.assertRaises(IntegrityError):
            self.dm.store.save_driver(dict(driver_id=self.driver,name='Replacement'))

    def test_bulk_assignment_is_atomic(self):
        self.dm.store.allocate_pending([self.orders[0]],self.driver)
        with self.assertRaises(DispatchConflict):
            self.dm.store.allocate_pending(self.orders,self.driver)
        self.assertEqual(self.dm.store.get_order_by_id(self.orders[1])['status'],'pending')

    def test_driver_revocation(self):
        self.dm.access.set_driver_password(self.driver,'local password')
        self.dm.store.save_driver_token(self.token,self.driver,'','2099-01-01')
        self.assertIsNotNone(self.dm.store.get_driver_token(self.token))
        self.dm.access.disable_driver_access(self.driver)
        self.assertIsNone(self.dm.store.get_driver_token(self.token))
        self.assertFalse(self.dm.access.verify_driver(self.driver,'local password'))

    def test_zone_roundtrip(self):
        self.dm.save_zone(dict(zone_name=self.token,suburbs=[self.token],max_stops=7,postcodes='2756',surcharge=0))
        zones=self.dm.get_zones()
        self.assertEqual(zone_lookup(zones)[self.token],self.token)
        self.assertEqual(zones.set_index('zone_name').loc[self.token,'max_stops'],7)

    def test_messages(self):
        with self.engine.begin() as db:
            db.execute(text("""INSERT INTO messages(driver_id,body)
                SELECT :id, i::text FROM generate_series(1,205) i"""),dict(id=self.driver))
        thread=self.dm.get_messages_for_driver(self.driver)
        self.assertEqual([thread[0]['body'],thread[-1]['body']],['106','205'])
        self.dm.mark_messages_read(self.driver,thread)
        self.assertEqual(self.dm.store.get_unread_count(self.driver),105)

    def test_email_retry_and_dedup(self):
        oid=self.orders[0]
        with self.engine.begin() as db:
            db.execute(text("UPDATE orders SET email='test@example.invalid' WHERE order_id=:id"),{'id':oid})
            for _ in range(2):
                enqueue(db,oid,'confirmation')
        with patch('utils.email_service.send_order_confirmation',side_effect=[{'success':False},{'success':True}]) as send:
            process_one(self.dm)
            with self.engine.begin() as db:
                db.execute(text("UPDATE customer_email_jobs SET due=now() WHERE order_id=:id"),{'id':oid})
            process_one(self.dm)
            self.assertEqual(send.call_count,2)
            self.assertEqual(send.call_args_list[0].args[1]['_mail_event'],send.call_args_list[1].args[1]['_mail_event'])
        with self.engine.connect() as db:
            self.assertEqual(db.execute(text('SELECT state FROM customer_email_jobs WHERE order_id=:id'),{'id':oid}).scalars().all(),['sent'])

    def test_sessions_and_login_limits(self):
        self.dm.create_admin(self.token,'example local password')
        token=self.dm.authenticate(self.token,'example local password')['token']
        self.assertEqual(self.dm.get_role_for_token(token),'admin')
        for _ in range(6):
            self.assertIsNone(self.dm.authenticate(self.token,'incorrect'))
        self.assertIsNone(self.dm.authenticate(self.token,'example local password'))

    def test_parcel_labels_and_shared_transactions(self):
        tracking='WRX-'+'A'*24
        labels=list(parcel_labels(dict(order_id=tracking,tracking_number=tracking,parcels=2)))
        self.assertEqual([p['order_id'] for p in labels],[tracking+'-001',tracking+'-002'])
        root=Path(__file__).resolve().parents[1]
        for module in ('dispatch.py','outbox.py'):
            self.assertEqual((root/'WebPlatform/data'/module).read_bytes(),(root/'DriverAPI/data'/module).read_bytes())
