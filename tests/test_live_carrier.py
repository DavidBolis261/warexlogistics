import hashlib
import subprocess
import json
import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from flask import Flask
from sqlalchemy import text
from pypdf import PdfReader

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'DriverAPI'))
from api.carrier_live import configure_live
from data.postgres_store import PostgresStore


@unittest.skipUnless(os.getenv('WAREX_TEST_PG'), 'requires disposable PostgreSQL database')
class LiveCarrier(unittest.TestCase):
    def test_booking_lifecycle(self):
        store=PostgresStore(os.environ['WAREX_TEST_PG'])
        app=Flask(__name__)
        app.testing=True
        credentials=[dict(partner_id=k,token_sha256=hashlib.sha256((k*40).encode()).hexdigest()) for k in 'ab']
        configure_live(app,store,dict(CARRIER_LIVE_ENABLED='true',
                       CARRIER_LIVE_CREDENTIALS_JSON=json.dumps(credentials)))
        loc=dict(suburb='WINDSOR',postcode='2756',country='AU',state='NSW')
        quote=dict(origin=dict(loc,suburb='KATOOMBA',postcode='2780'),destination=loc,
                   parcels=[dict(actual_weight_kg='1'),dict(actual_weight_kg='5.1')])
        body=dict(quote,sender=dict(name='Sender',address='1 Warehouse St'),
                  recipient=dict(name='Receiver',address='2 Example St',address2='Unit 3',
                                 email='test@example.invalid',phone='0400000000'),reference='ref')
        client=app.test_client()
        headers={'X-API-Key':'a'*40,'Idempotency-Key':os.urandom(12).hex()}
        url='/api/v1/orders'
        self.assertEqual(client.post(url,json=body,headers={'X-API-Key':'u'*40}).status_code,403)
        self.assertEqual(client.post(url,json=body,headers={'X-API-Key':'a'*40}).status_code,400)
        rate=client.post('/api/v1/rates',headers=headers,json=quote)
        self.assertEqual(rate.json['total_aud'],'13.80')
        self.assertFalse(rate.json['test'])
        with ThreadPoolExecutor(4) as pool:
            results=list(pool.map(lambda _:app.test_client().post(url,json=body,headers=headers),range(4)))
        self.assertEqual(sorted(r.status_code for r in results),[200,200,200,201])
        self.assertEqual(len({r.json['tracking_number'] for r in results}),1)
        tracking=results[0].json['tracking_number']
        self.assertEqual(client.post(url,json=dict(body,reference='different'),headers=headers).status_code,409)
        booking=url+'/'+tracking
        for suffix in ('','/label','/track'):
            self.assertEqual(client.get(booking+suffix,headers={'X-API-Key':'b'*40}).status_code,404)
        self.assertEqual(client.get(booking,headers=headers).json['status'],'pending')
        pdf=PdfReader(BytesIO(client.get(booking+'/label',headers=headers).data))
        self.assertEqual(len(pdf.pages),2)
        self.assertNotIn('TEST ONLY',pdf.pages[0].extract_text())
        self.assertIn(tracking+'-002',pdf.pages[1].extract_text())
        self.assertNotIn(b'TEST ONLY',client.get(booking+'/label?format=html',headers=headers).data)
        row=store.get_order_by_id(tracking)
        self.assertEqual(row['pickup_suburb'],'KATOOMBA')
        self.assertEqual(row['parcels'],2)
        self.assertIn('Unit 3',row['address'])
        # Use the real dashboard code in its own service root, then drive the API.
        script = """
import os,sys
from data.data_manager import DataManager
from data.order_queries import orders
tracking=sys.argv[1]
dm=DataManager()
dm.set_mode('local')
eligible,_=orders(dm.store.engine,unplanned=True,statuses=['pending','allocated'],search=tracking)
assert eligible.order_id.tolist()==[tracking]
assert dm.get_order_by_tracking(tracking+'-002')['tracking_number']==tracking
assert dm.get_order_by_tracking(tracking+'-003') is None
driver=dm.add_driver(dict(name='Synthetic driver',phone=tracking))['driver_id']
dm.access.set_driver_password(driver,'synthetic password')
run=dm.create_run('Unzoned',driver,'Synthetic driver',[tracking])
assert run['success']
print(run['run_id'])
"""
        result = subprocess.run([sys.executable,'-c',script,tracking],cwd=Path(__file__).resolve().parents[1]/'WebPlatform',
            env=dict(PATH=os.environ['PATH'],PYTHONPATH=os.getenv('PYTHONPATH',''),DATABASE_URL=os.environ['WAREX_TEST_PG'],
                     PYTHONDONTWRITEBYTECODE='1'),capture_output=True,text=True,check=True)
        run=result.stdout.strip().splitlines()[-1]
        self.assertEqual(client.get(booking+'/track',headers=headers).json['current_status'],'allocated')
        from data.data_manager import DataManager
        from data.access import AccessStore
        from api.driver_api import create_driver_api
        manager=DataManager.__new__(DataManager)
        manager.store=store
        manager.access=AccessStore(store)
        manager._mode_override='local'
        driver_app=Flask('driver')
        driver_app.testing=True
        create_driver_api(driver_app,manager)
        driver=driver_app.test_client()
        from unittest.mock import patch
        with patch.dict(os.environ,{'ENABLE_DRIVER_LOGIN':'true'}):
            login=driver.post('/api/driver/login',json=dict(phone=tracking,password='synthetic password'))
        self.assertEqual(login.status_code,200)
        auth={'Authorization':'Bearer '+login.json['token']}
        self.assertEqual(driver.get('/api/driver/profile',headers=auth).status_code,200)
        stops=driver.get('/api/driver/runs/'+run+'/stops',headers=auth)
        self.assertEqual([s['id'] for s in stops.json['stops']],[tracking])
        update='/api/driver/stops/'+tracking+'/update'
        with patch('data.data_manager.is_email_configured',return_value=False):
            self.assertEqual(driver.post(update,headers=auth,json={'status':'inProgress'}).status_code,200)
        self.assertEqual(client.get(booking+'/track',headers=headers).json['current_status'],'in_transit')
        self.assertEqual(driver.post(update,headers=auth,json={'status':'delivered'}).status_code,200)
        self.assertEqual(driver.post(update,headers=auth,json={'status':'failed'}).status_code,409)
        self.assertEqual(driver.get('/api/driver/runs?status=active',headers=auth).json['total'],0)
        self.assertEqual(client.post(url,json=body,headers=headers).json['tracking_number'],tracking)
        self.assertEqual(client.get(booking+'/track',headers=headers).json['current_status'],'delivered')
