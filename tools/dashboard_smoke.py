"""Synthetic UI exercise for the disposable cluster created by check_dispatch.py."""
import os
import secrets
import sys
import time
from unittest.mock import patch

sys.path.insert(0,os.path.abspath('WebPlatform'))
from sqlalchemy import event, text
from streamlit.testing.v1 import AppTest
from data.data_manager import DataManager
from migrate import migrate


def main():
    url = os.environ['WAREX_TEST_PG']
    if not url.startswith('postgresql://localhost/postgres?host=/tmp/dispatch-'):
        raise RuntimeError('Use check_dispatch.py with its private cluster.')
    os.environ['DATABASE_URL'] = url
    migrate()
    owner = DataManager()
    with owner.store.engine.begin() as db:
        db.execute(text("CREATE ROLE warex_ui LOGIN"))
        db.execute(text("GRANT USAGE ON SCHEMA public TO warex_ui"))
        db.execute(text("GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO warex_ui"))
        db.execute(text("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO warex_ui"))
        db.execute(text("""INSERT INTO drivers(driver_id,name,status,phone,latitude,longitude)
            VALUES ('dt','Test driver','available','123',-33.86,151.2)"""))
        db.execute(text("""INSERT INTO orders(order_id,customer,address,suburb,postcode,status,
            service_level,parcels,driver_id,proof_photo)
            SELECT 'ex-'||i,'Example','Street','WINDSOR','2756',
            (ARRAY['pending','allocated','delivered','failed','in_transit'])[1+i%5],'standard',1,
            CASE WHEN i%5=0 THEN '' ELSE 'dt' END,
            CASE WHEN i%5=2 THEN repeat('x',262144) END FROM generate_series(1,10000) i"""))
    os.environ.update(DATABASE_URL=url+'&user=warex_ui',WAREX_SCHEMA_MANAGED='1')
    dm = DataManager()
    session = dm.create_admin('qa'+secrets.token_hex(4),secrets.token_urlsafe(24))
    dm.create_run('Unzoned','dt','Test driver',['ex-5'])
    dm.create_client('partner'+secrets.token_hex(4), secrets.token_urlsafe(24))
    statements = []
    event.listen(dm.store.engine,'before_cursor_execute',
                 lambda conn,cur,stmt,*args: statements.append(stmt.strip().split()[0]))
    app = AppTest.from_file('WebPlatform/app.py', default_timeout=25)
    app.session_state['session_token'] = session['token']
    app.session_state['authenticated'] = True

    def check(widget, label):
        statements.clear()
        start = time.monotonic()
        widget.run()
        print(label,round(1000*(time.monotonic()-start)),'ms',len(statements),'queries')
        assert not app.exception, [x.message for x in app.exception]
        # Opening an unread conversation is allowed to acknowledge visible messages.
        assert set(statements) <= ({'SELECT','UPDATE'} if 'Messages' in label else {'SELECT'}), statements

    with patch('requests.sessions.Session.request',side_effect=AssertionError('No external calls')):
        check(app,'First dashboard')
        options = app.sidebar.radio[0].options
        assert len(options) >= 15
        for name in options:
            check(app.sidebar.radio[0].set_value(name),name)
            if 'Orders' in name:
                check(next(x for x in app.button if x.label=='Next').click(),'Page two')
                check(next(x for x in app.text_input if x.label=='Search orders').set_value('ex-5'),'Order search')
                check(next(x for x in app.text_input if x.label=='Search orders').set_value(''),'Reset search')
            if 'Orders' in name or 'Settings' in name or 'Driver Tracking' in name:
                for view in app.main.radio[0].options[1:]:
                    check(app.main.radio[0].set_value(view),view)


if __name__ == '__main__':
    main()
