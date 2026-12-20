"""Admin-only order lists. Proof and signatures are fetched by ID on demand."""
import json
import csv
import pandas as pd
from sqlalchemy import text

FIELDS = """o.order_id,o.tracking_number,o.customer,o.phone,o.email,o.delivery_company,
    o.address,o.address2,o.suburb,o.state,o.postcode,o.country,o.parcels,o.weight,
    o.service_level,o.zone,o.status,o.driver_id,o.instructions,o.special_instructions,
    o.pickup_address,o.pickup_suburb,o.pickup_state,o.pickup_postcode,o.pickup_contact,
    o.pickup_phone,o.order_date,o.created_at,o.updated_at,o.delivered_at,o.delivery_notes"""


def suburbs(value):
    """Read historical comma lists, PostgreSQL array literals and JSON lists."""
    if isinstance(value, list):
        return value
    value = (value or '').strip()
    if value.startswith('['):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return parsed
        except ValueError:
            pass
    return [s.strip() for s in next(csv.reader([value.strip('{}')])) if s.strip()]


def zone_lookup(zones):
    return {suburb.strip().casefold(): row.zone_name for row in zones.itertuples()
            for suburb in suburbs(row.suburbs) if suburb.strip()}


def planning_zone(zone, suburb, lookup):
    return (zone or '').strip() or lookup.get((suburb or '').strip().casefold(), 'Unzoned')


def orders(engine, *, statuses=None, services=None, zones=None, lookup=None, driver=None,
           search='', sort='', page=1, size=None, unplanned=False, drivers=None):
    clauses, params = [], {}
    for key, values in [('status', statuses), ('service_level', services)]:
        if values:
            clauses.append(f'o.{key}=ANY(:{key})')
            params[key] = list(values)
    if zones:
        params.update(zones=list(zones), suburbs=[s for s, z in lookup.items() if z in zones],
                      mapped=list(lookup), fallback='Unzoned' in zones)
        clauses.append("""(trim(o.zone)=ANY(:zones) OR (coalesce(trim(o.zone),'')=''
            AND (lower(trim(o.suburb))=ANY(:suburbs) OR (:fallback AND
              NOT (lower(trim(coalesce(o.suburb,'')))=ANY(:mapped))))))""")
    if drivers:
        clauses.append('o.driver_id=ANY(:drivers)')
        params['drivers'] = drivers
    if driver:
        clauses.append('o.driver_id=:driver')
        params['driver'] = driver
    if search:
        params['q'] = search.lower()
        clauses.append("strpos(lower(concat_ws(' ',o.order_id,o.customer,o.tracking_number,o.address,o.suburb)),:q)>0")
    if unplanned:
        clauses.append("""NOT EXISTS (SELECT FROM run_orders ro JOIN runs r USING(run_id)
            WHERE ro.order_id=o.order_id AND r.status='active')""")
    where = ' AND '.join(clauses) or 'TRUE'
    ordering = {
        'Created (oldest)': 'o.created_at ASC',
        'Service Level': "array_position(ARRAY['express','standard','economy'],o.service_level)",
        'Status': "array_position(ARRAY['pending','allocated','in_transit','delivered','failed'],o.status)",
    }.get(sort, 'o.created_at DESC')
    with engine.connect() as db:
        total = None
        limit = ''
        if size:
            total = db.scalar(text(f'SELECT count(*) FROM orders o WHERE {where}'), params)
            page = max(1, min(page, (total + size - 1) // size))
            params.update(size=size, offset=(page - 1) * size)
            limit = 'LIMIT :size OFFSET :offset'
        rows = db.execute(text(f"""SELECT {FIELDS} FROM orders o WHERE {where}
            ORDER BY {ordering} NULLS LAST,o.order_id {limit}"""), params)
        df = pd.DataFrame(rows.fetchall(), columns=rows.keys())
    return df, total


def dashboard(engine, today):
    with engine.connect() as db:
        stats = db.execute(text("""SELECT count(*) AS total,
            count(*) FILTER (WHERE status='pending') AS pending,
            count(*) FILTER (WHERE status='in_transit') AS transit,
            count(*) FILTER (WHERE status='delivered') AS delivered,
            count(*) FILTER (WHERE order_date=:today) AS today
            FROM orders"""), {'today': today}).one()
        rows = db.execute(text(f"""SELECT {FIELDS} FROM orders o WHERE status='pending'
            ORDER BY created_at DESC LIMIT 6"""))
        return pd.DataFrame(rows.fetchall(), columns=rows.keys()), stats
