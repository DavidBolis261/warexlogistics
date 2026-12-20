"""Opt-in PostgreSQL customer email queue. Never handles carrier requests."""
import os
import hashlib
from sqlalchemy import text


def enabled(store):
    return hasattr(store, 'engine') and os.getenv('WAREX_EMAIL_QUEUE') == '1'


def migrate(engine):
    with engine.begin() as db:
        db.execute(text("""CREATE TABLE IF NOT EXISTS customer_email_jobs (
            event_id TEXT PRIMARY KEY, order_id TEXT NOT NULL, kind TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
            due TIMESTAMPTZ NOT NULL DEFAULT now(), created TIMESTAMPTZ NOT NULL DEFAULT now())"""))
        db.execute(text("""CREATE INDEX IF NOT EXISTS idx_customer_email_due
            ON customer_email_jobs(due) WHERE state IN ('queued','sending')"""))


def enqueue(db, order_id, kind):
    # One customer notification per delivery milestone, including repeated /notify requests.
    event = hashlib.sha256(f'{order_id}:{kind}'.encode()).hexdigest()
    db.execute(text("""INSERT INTO customer_email_jobs(event_id,order_id,kind)
        SELECT :event,order_id,:kind FROM orders WHERE order_id=:id AND COALESCE(email,'')<>''
        AND (:kind='confirmation' OR status=:kind) ON CONFLICT DO NOTHING"""),
        dict(id=order_id, kind=kind, event=event))


def process_one(dm):
    from utils.email_service import send_order_confirmation, send_status_update
    engine = dm.store.engine
    with engine.begin() as db:
        job = db.execute(text("""UPDATE customer_email_jobs SET state='sending',
            attempts=attempts+1,due=now()+interval '5 minutes'
            WHERE event_id=(SELECT event_id FROM customer_email_jobs
                WHERE state IN ('queued','sending') AND due<=now()
                ORDER BY due,created LIMIT 1 FOR UPDATE SKIP LOCKED)
            RETURNING *, created<now()-interval '12 hours' AS expired""")).mappings().first()
    if not job:
        return False
    state = 'blocked' if job['attempts'] >= 5 else 'queued'
    try:
        order = dm.store.get_order_by_id(job['order_id'])
        kind = job['kind']
        if job['expired'] or job['attempts'] > 5:
            state = 'blocked'
        elif not order or (kind != 'confirmation' and order['status'] != kind):
            state = 'superseded'
        else:
            order['_mail_event'] = job['event_id']
            result = (send_order_confirmation(dm, order) if kind == 'confirmation' else
                      send_status_update(dm, order, kind, proof_photo=order.get('proof_photo')))
            if result.get('success'):
                state = 'sent'
    finally:
        with engine.begin() as db:
            db.execute(text("""UPDATE customer_email_jobs
                SET state=:state,due=now()+:delay*interval '1 second'
                WHERE event_id=:event AND attempts=:attempt AND state='sending'"""),
                dict(state=state, event=job['event_id'], attempt=job['attempts'],
                     delay=min(1800, 30 * 2**min(job['attempts'],6))))
    return True
