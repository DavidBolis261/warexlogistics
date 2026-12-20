import os
import re
import tempfile
import unittest
from unittest.mock import patch
from data.data_manager import DataManager
from data.recovery import request_code, reset_password
from streamlit.testing.v1 import AppTest


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, DATABASE_PATH=tmp.name+'/test.db', DATABASE_URL='',
                         WAREX_ADMIN_RECOVERY_EMAIL='admin@example.invalid',
                         RESEND_API_KEY='fake', EMAIL_FROM_ADDRESS='test@example.invalid')
        env.start()
        self.addCleanup(env.stop)
        post = patch('data.recovery.requests.post')
        self.post = post.start()
        self.addCleanup(post.stop)
        self.post.return_value.status_code = 200
        self.dm = DataManager()
        self.addCleanup(self.dm.store.conn.close)
        self.old = self.dm.create_admin('owner','original pass')['token']
        self.partner = self.dm.create_client('client','client password')['token']

    def code(self):
        email = self.post.call_args.kwargs['json']
        self.assertEqual(email['to'], ['admin@example.invalid'])
        self.assertIn('owner', email['html'])
        return re.search('<code>(.*?)</code>', email['html'])[1]

    def test_flow(self):
        app = AppTest.from_file('WebPlatform/app.py', default_timeout=15)
        app.query_params['portal']='partner'
        app.run()
        def click(label):
            next(b for b in app.button if b.label == label).click().run()
            self.assertFalse(app.exception)
        click('Forgot password?')
        click('Email reset code')
        click('Email reset code')
        self.post.assert_called_once()
        code = self.code()
        self.assertFalse(reset_password(self.dm,'x'*24,'another password'))
        for field,value in zip(app.text_input,[code,'another password','another password']):
            field.set_value(value)
        click('Reset password')
        self.assertTrue(app.success)
        self.assertFalse(self.dm.validate_session_token(self.old))
        self.assertTrue(self.dm.validate_session_token(self.partner))
        self.assertFalse(self.dm.authenticate('owner','original pass'))
        self.assertEqual(self.dm.authenticate('owner','another password')['role'],'admin')
        self.assertFalse(reset_password(self.dm, code,'third password'))

    def test_session_is_never_granted_by_url(self):
        app=AppTest.from_file('WebPlatform/app.py',default_timeout=15)
        app.query_params.update({'portal':'partner','token':self.old})
        app.run()
        self.assertFalse(app.exception)
        self.assertFalse(app.session_state['authenticated'])
        self.assertNotIn('token',app.query_params)
        next(x for x in app.text_input if x.label=='Username').set_value('owner')
        next(x for x in app.text_input if x.label=='Password').set_value('original pass')
        next(x for x in app.button if x.label=='Sign In').click().run()
        self.assertFalse(app.exception)
        self.assertTrue(app.session_state['authenticated'])
        self.assertNotIn('token',app.query_params)

    def test_expiry_and_ambiguous_account(self):
        self.assertTrue(request_code(self.dm))
        self.dm.access.execute('UPDATE admin_recovery SET expires=0')
        self.assertFalse(reset_password(self.dm,self.code(),'another password'))
        self.dm.create_admin('other','third password')
        self.assertFalse(request_code(self.dm))
        self.assertTrue(self.dm.validate_session_token(self.old))
