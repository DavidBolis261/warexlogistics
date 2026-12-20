"""Partner-scoped live carrier routes. The legacy API stays off in carrier mode."""
import json
import secrets
from datetime import datetime, timezone
from decimal import Decimal
from functools import wraps

from flask import Blueprint, Response, jsonify, request
from sqlalchemy import text

from api.carrier_preview import normalise_order, rate_body, UATStore, Conflict
from integrations.carrier_setup import identity_resolver
from integrations.carrier_coverage import load_coverage, COVERAGE_VERSION
from integrations.carrier_labels import parcel_ids, render_labels
from integrations.draft_rates import calculate_rate


def configure_live(app, store, env):
    if env.get('CARRIER_LIVE_ENABLED', '').lower() != 'true':
        return False
    if env.get('EXTERNAL_API_KEY'):
        raise ValueError('Legacy API and carrier API cannot share the same routes.')
    records = json.loads(env['CARRIER_LIVE_CREDENTIALS_JSON'])
    resolve = identity_resolver(records)
    test_keys = json.loads(env.get('CARRIER_UAT_CREDENTIALS_JSON', '[]'))
    if {r['token_sha256'] for r in records} & {r['token_sha256'] for r in test_keys}:
        raise ValueError('Separate credentials are required for production and UAT.')
    coverage = load_coverage(COVERAGE_VERSION)
    with store.engine.begin() as conn:
        conn.execute(text("""CREATE TABLE IF NOT EXISTS carrier_live_bookings (
            partner TEXT NOT NULL, request_key TEXT NOT NULL, digest TEXT NOT NULL,
            tracking TEXT UNIQUE NOT NULL, snapshot TEXT NOT NULL,
            PRIMARY KEY(partner,request_key))"""))
    app.register_blueprint(routes(store.engine, resolve, coverage))
    return True


def street(contact):
    return ' '.join(filter(None, [contact['address'], contact.get('address2')]))


def save_order(conn, tracking, body):
    sender, recipient = body['sender'], body['recipient']
    origin, dest = body['origin'], body['destination']
    notes = body['instructions']
    if body['reference']:
        notes += ' [REF:' + body['reference'] + ']'
    params = dict(id=tracking, customer=recipient['name'], email=recipient['email'],
                  phone=recipient['phone'], address=street(recipient), suburb=dest['suburb'],
                  state=dest['state'], postcode=dest['postcode'], notes=notes,
                  pickup=street(sender), contact=sender['name'], origin=origin['suburb'],
                  region=origin['state'], postal=origin['postcode'], count=len(body['parcels']),
                  weight=sum(Decimal(p['actual_weight_kg']) for p in body['parcels']))
    conn.execute(text("""INSERT INTO orders (
        order_id,tracking_number,customer,email,phone,address,suburb,state,postcode,country,
        special_instructions,instructions,pickup_address,pickup_contact,pickup_suburb,
        pickup_state,pickup_postcode,parcels,weight,service_level,status,zone,driver_id,
        order_date,created_at,updated_at)
        VALUES (:id,:id,:customer,:email,:phone,:address,:suburb,:state,:postcode,'Australia',
        :notes,:notes,:pickup,:contact,:origin,:region,:postal,:count,:weight,'standard',
        'pending','','',to_char(CURRENT_TIMESTAMP AT TIME ZONE 'Australia/Sydney','YYYY-MM-DD'),
        CURRENT_TIMESTAMP AT TIME ZONE 'Australia/Sydney',CURRENT_TIMESTAMP AT TIME ZONE 'Australia/Sydney')"""), params)


def lookup(conn, partner, tracking):
    row = conn.execute(text("""SELECT b.snapshot,o.status,o.updated_at,o.delivered_at
        FROM carrier_live_bookings b JOIN orders o ON o.order_id=b.tracking
        WHERE b.partner=:partner AND b.tracking=:tracking"""),
        dict(partner=partner, tracking=tracking)).mappings().first()
    if row:
        return dict(json.loads(row['snapshot']), status=row['status'],
                    updated=row['updated_at'], delivered=row['delivered_at'])


def book(engine, partner, key, body, coverage):
    digest = UATStore.digest(body)
    with engine.begin() as conn:
        # Serialize retries for this partner/key, including across worker processes.
        conn.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key,0))'),
                     {'key':partner + ':' + key})
        prior = conn.execute(text("""SELECT tracking,digest FROM carrier_live_bookings
            WHERE partner=:p AND request_key=:k"""), dict(p=partner,k=key)).first()
        if prior:
            if prior.digest != digest:
                raise Conflict('Idempotency key already used with different input.')
            record = lookup(conn, partner, prior.tracking)
            if not record:
                raise Conflict('Original booking unavailable. Contact Warex.')
            return prior.tracking, record, True
        rate = calculate_rate(rate_body(body), coverage)
        if not rate['quote_ready']:
            return None, rate, False
        tracking = 'WRX-' + secrets.token_hex(12).upper()
        # Reject unprintable bookings before committing a dispatch order.
        render_labels(body, tracking, 'pdf', test=False)
        record = dict(request=body, rate=rate, created_at=datetime.now(timezone.utc).isoformat())
        save_order(conn, tracking, body)
        conn.execute(text("""INSERT INTO carrier_live_bookings
            (partner,request_key,digest,tracking,snapshot) VALUES (:p,:k,:d,:t,:s)"""),
            dict(p=partner,k=key,d=digest,t=tracking,s=json.dumps(record)))
        return tracking, dict(record,status='pending'), False


def envelope(tracking, record, replayed=False):
    return dict(success=True, test=False, tracking_number=tracking, status=record['status'],
                parcel_ids=parcel_ids(tracking,len(record['request']['parcels'])),
                created_at=record['created_at'], rate=record['rate'], replayed=replayed)


def routes(engine, resolve, coverage):
    bp = Blueprint('carrier_live', __name__, url_prefix='/api/v1')

    def guarded(fn):
        @wraps(fn)
        def handle(*args, **kwargs):
            identity = resolve(request)
            if not identity:
                return jsonify(error='Production API key required.'), 403
            if (request.content_length or 0) > 65536:
                return jsonify(error='Request exceeds 64 KiB.'), 413
            try:
                return fn(identity.partner_id, *args, **kwargs)
            except Conflict as exc:
                return jsonify(error=str(exc)), 409
            except ValueError as exc:
                return jsonify(error=str(exc)), 400
        return handle

    def quote_status(rate):
        if 'origin_or_destination_outside_configured_coverage' in rate['unresolved_rules']:
            return 422
        return 200 if rate['quote_ready'] else 409

    @bp.post('/rates')
    @guarded
    def rates(partner):
        rate = calculate_rate(request.get_json(silent=True), coverage)
        return jsonify(dict(rate,test=False)), quote_status(rate)

    @bp.post('/orders')
    @guarded
    def create(partner):
        key = request.headers.get('Idempotency-Key','')
        if not 1 <= len(key) <= 128 or any(not 33 <= ord(c) <= 126 for c in key):
            return jsonify(error='Supply a printable Idempotency-Key of 1-128 characters.'), 400
        body = normalise_order(request.get_json(silent=True))
        for group in [body['sender'],body['recipient'],body['origin'],body['destination'],body]:
            for value in group.values():
                if isinstance(value,str) and ('<' in value or '>' in value or '\x00' in value):
                    return jsonify(error='Invalid text in shipment.'), 400
        tracking, record, replayed = book(engine,partner,key,body,coverage)
        if not tracking:
            return jsonify(error='Shipment is not quotable.',test=False,rate=record), quote_status(record)
        return jsonify(envelope(tracking,record,replayed)), 200 if replayed else 201

    @bp.get('/orders/<tracking>')
    @bp.get('/orders/<tracking>/<action>')
    @guarded
    def retrieve(partner, tracking, action=None):
        with engine.connect() as conn:
            record = lookup(conn,partner,tracking)
        if not record or action not in (None,'track','label'):
            return jsonify(error='Booking not found.'), 404
        if action is None:
            return jsonify(envelope(tracking,record))
        if action == 'track':
            status = record['status']
            events = [dict(status='pending',occurred_at=record['created_at'],description='Booking received')]
            if status != 'pending':
                stamp = record['delivered'] if status=='delivered' else None
                stamp = stamp or record['updated']
                events.append(dict(status=status,occurred_at=stamp.isoformat() if stamp else None,
                                   description=status.replace('_',' ').title()))
            return jsonify(test=False,tracking_number=tracking,current_status=status,events=events)
        fmt = request.args.get('format','pdf')
        if fmt not in ('pdf','html') or set(request.args)-{'format'}:
            return jsonify(error='Choose pdf or html.'),400
        content = render_labels(record['request'],tracking,fmt,test=False)
        return Response(content,mimetype='application/pdf' if fmt=='pdf' else 'text/html',
                        headers={'Content-Disposition':'attachment; filename="warex-labels.'+fmt+'"',
                                 'X-Content-Type-Options':'nosniff',
                                 'Content-Security-Policy':"default-src 'none'; img-src data:; style-src 'unsafe-inline'"})

    @bp.after_request
    def no_cache(response):
        response.headers['Cache-Control']='no-store'
        return response
    return bp
