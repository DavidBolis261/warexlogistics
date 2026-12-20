"""PostgreSQL dispatch transactions. Keep a copy in each Railway build root."""
from sqlalchemy import text


class DispatchConflict(ValueError):
    """An assignment or status changed since the caller last read it."""


def create_run(engine, run_id, zone, driver_id, ids):
    if not ids or len(set(ids)) != len(ids):
        raise DispatchConflict("Choose distinct stops.")
    params = dict(run=run_id, zone=zone, driver=driver_id, ids=list(ids), count=len(ids))
    with engine.begin() as db:
        name = db.scalar(text("SELECT name FROM drivers WHERE driver_id=:driver FOR UPDATE"), params)
        if not name:
            raise DispatchConflict("Select an existing driver.")
        rows = db.execute(text("""SELECT order_id FROM orders
            WHERE order_id=ANY(:ids) AND status IN ('pending','allocated')
            AND (COALESCE(driver_id,'')='' OR driver_id=:driver)
            ORDER BY order_id FOR UPDATE"""), params).all()
        # Check membership after obtaining order locks, in a fresh statement snapshot.
        if len(rows) != len(ids) or db.scalar(text("""SELECT EXISTS (
            SELECT FROM run_orders ro JOIN runs r USING(run_id)
            WHERE ro.order_id=ANY(:ids) AND r.status='active')"""), params):
            raise DispatchConflict("Some stops are already assigned or closed. Refresh and reselect.")
        db.execute(text("""INSERT INTO runs(run_id,zone,driver_id,driver_name,status,total_stops,completed)
            VALUES (:run,:zone,:driver,:name,'active',:count,0)"""), dict(params, name=name))
        db.execute(text("""INSERT INTO run_orders(run_id,order_id,stop_sequence,status)
            SELECT :run, id, position, 'pending' FROM unnest(CAST(:ids AS text[]))
            WITH ORDINALITY AS stops(id,position)"""), params)
        db.execute(text("""UPDATE orders SET driver_id=:driver,status='allocated',updated_at=CURRENT_TIMESTAMP
            WHERE order_id=ANY(:ids)"""), params)


def finish_run(db, run, cancel=False, automatic=False):
    params = {'run': run}
    row = db.execute(text("""SELECT driver_id,total_stops,status FROM runs
        WHERE run_id=:run FOR UPDATE"""), params).first()
    if not row or row.status != 'active':
        return False
    stops = db.execute(text("""SELECT o.status,o.driver_id FROM orders o JOIN run_orders ro USING(order_id)
        WHERE ro.run_id=:run ORDER BY o.order_id FOR UPDATE OF o"""), params).all()
    done = sum(stop.status == 'delivered' for stop in stops)
    finished = bool(stops) and len(stops) == row.total_stops and all(
        stop.driver_id == row.driver_id and stop.status in ('delivered','failed') for stop in stops)
    if cancel:
        db.execute(text("""UPDATE orders SET status='pending',driver_id=NULL,updated_at=CURRENT_TIMESTAMP
            WHERE driver_id=:driver AND status IN ('allocated','in_transit','pending')
            AND order_id IN (SELECT order_id FROM run_orders WHERE run_id=:run)"""),
            dict(params, driver=row.driver_id))
    elif not finished and not automatic:
        return False
    status = 'cancelled' if cancel else 'completed' if finished else 'active'
    db.execute(text("""UPDATE runs SET status=:status,completed=:done,updated_at=CURRENT_TIMESTAMP
        WHERE run_id=:run"""), dict(params, status=status, done=done))
    return True


def update_stop(engine, order_id, fields, expected_driver=None, expected_status=None, queue=False):
    allowed = {'driver_id','status','zone','proof_signature','proof_photo','delivery_notes','delivered_at',
               'address','address2','suburb','state','postcode','customer','instructions','special_instructions',
               'phone','email','service_level','parcels','weight','delivery_company','country'}
    if not fields or not fields.keys() <= allowed:
        raise ValueError('Unsupported order update')
    if 'special_instructions' in fields:
        fields['instructions'] = fields['special_instructions']
    args = dict(fields, oid=order_id)
    with engine.begin() as db:
        if fields.get('driver_id') and not db.scalar(text(
                'SELECT driver_id FROM drivers WHERE driver_id=:driver_id FOR KEY SHARE'), args):
            raise DispatchConflict('Driver unavailable. Refresh before retrying.')
        # Always acquire run locks before stop locks, including during cancellation.
        run = db.scalar(text("""SELECT r.run_id FROM runs r JOIN run_orders ro USING(run_id)
            WHERE ro.order_id=:oid AND r.status='active' FOR UPDATE OF r"""), args)
        old = db.execute(text("SELECT status,driver_id FROM orders WHERE order_id=:oid FOR UPDATE"), args).first()
        if not old or (expected_driver is not None and (old.driver_id or '') != expected_driver) or (
                expected_status is not None and old.status != expected_status):
            raise DispatchConflict("Assignment or status changed. Refresh before retrying.")
        if not run and db.scalar(text("""SELECT EXISTS (SELECT FROM run_orders ro JOIN runs r USING(run_id)
            WHERE ro.order_id=:oid AND r.status='active')"""), args):
            raise DispatchConflict("Run changed. Refresh before retrying.")
        if run and fields.get('driver_id', old.driver_id) != old.driver_id:
            raise DispatchConflict("Cancel the active run before changing this driver.")
        if 'driver_id' in fields and fields['driver_id'] != old.driver_id:
            if old.status in ('delivered','failed'):
                raise DispatchConflict('Closed stops keep their original driver.')
            if not fields['driver_id'] and old.status in ('allocated','in_transit'):
                fields['status'] = args['status'] = 'pending'
        if 'status' in fields and fields['status'] != old.status:
            if old.status in ('delivered','failed'):
                raise DispatchConflict('Closed stops cannot be reopened from this view.')
            if fields['status'] in ('allocated','in_transit') and not fields.get('driver_id',old.driver_id):
                raise DispatchConflict('Assign a driver first.')
            if run and fields['status'] == 'pending':
                raise DispatchConflict('Cancel the run before releasing this order.')
            if fields['status']=='delivered' and 'delivered_at' not in fields:
                from datetime import datetime
                from zoneinfo import ZoneInfo
                fields['delivered_at'] = args['delivered_at'] = datetime.now(ZoneInfo('Australia/Sydney')).replace(tzinfo=None)
        updates = ', '.join(f'{key}=:{key}' for key in fields)
        db.execute(text(f"UPDATE orders SET {updates},updated_at=CURRENT_TIMESTAMP WHERE order_id=:oid"), args)
        if run and 'status' in fields:
            finish_run(db, run, automatic=True)
        if queue and fields.get('status') and old.status != fields['status']:
            from data.outbox import enqueue
            enqueue(db, order_id, fields['status'])
        return old.status
