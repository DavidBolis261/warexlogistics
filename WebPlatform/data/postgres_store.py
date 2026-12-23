"""
PostgreSQL data store for production use.
Automatically used when DATABASE_URL environment variable is present.
"""

import os
import pandas as pd
from datetime import datetime
from zoneinfo import ZoneInfo
from sqlalchemy import create_engine, text

_SYDNEY_TZ = ZoneInfo('Australia/Sydney')


def _now():
    return datetime.now(_SYDNEY_TZ).replace(tzinfo=None)
from threading import Lock

_engines = {}
_init_lock = Lock()
import logging

logger = logging.getLogger(__name__)


class PostgresStore:
    """PostgreSQL-based data store for production."""

    def __init__(self, database_url=None):
        """Initialize PostgreSQL connection."""
        self.database_url = database_url or os.environ.get('DATABASE_URL')

        if not self.database_url:
            raise ValueError("DATABASE_URL environment variable not set")

        # Use the installed driver explicitly; SQLAlchemy 2.1 changed its default.
        from sqlalchemy.engine import make_url
        self.database_url = make_url(self.database_url).set(drivername="postgresql+psycopg2")

        # Each service owns one bounded pool per process and database.
        key = (os.getpid(), self.database_url)
        with _init_lock:
            if key in _engines:
                self.engine = _engines[key]
                return
            self.engine = create_engine(
                self.database_url, pool_size=5, max_overflow=5, pool_timeout=10,
                pool_pre_ping=True, pool_recycle=900,
                connect_args={'connect_timeout': 10, 'options': '-c statement_timeout=30000'},
            )
            try:
                if os.getenv("WAREX_SCHEMA_MANAGED") != "1":
                    self._create_tables()
            except Exception:
                self.engine.dispose()
                raise
            _engines[key] = self.engine

    def _create_tables(self):
        """Create all necessary tables if they don't exist."""
        with self.engine.connect() as conn:
            # Orders table
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    customer TEXT,
                    email TEXT,
                    phone TEXT,
                    address TEXT,
                    suburb TEXT,
                    postcode TEXT,
                    state TEXT DEFAULT 'NSW',
                    parcels INTEGER DEFAULT 1,
                    service_level TEXT DEFAULT 'standard',
                    status TEXT DEFAULT 'pending',
                    zone TEXT,
                    driver_id TEXT,
                    instructions TEXT,
                    tracking_number TEXT,
                    order_date TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))

            # Drivers table
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS drivers (
                    driver_id TEXT PRIMARY KEY,
                    name TEXT,
                    vehicle_type TEXT,
                    plate TEXT,
                    status TEXT DEFAULT 'available',
                    current_zone TEXT,
                    phone TEXT,
                    deliveries_today INTEGER DEFAULT 0,
                    success_rate REAL DEFAULT 0.95,
                    rating REAL DEFAULT 4.5,
                    active_orders INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))

            # Runs table
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    zone TEXT,
                    driver_id TEXT,
                    driver_name TEXT,
                    status TEXT DEFAULT 'active',
                    total_stops INTEGER DEFAULT 0,
                    completed INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))

            # Run orders table
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS run_orders (
                    id SERIAL PRIMARY KEY,
                    run_id TEXT,
                    order_id TEXT,
                    stop_sequence INTEGER,
                    status TEXT DEFAULT 'pending',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))

            # Settings table
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))

            # Zones table
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS zones (
                    zone_name TEXT PRIMARY KEY,
                    suburbs TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))

            # Admin users table
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS admin_users (
                    username TEXT PRIMARY KEY,
                    password_hash TEXT,
                    salt TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))

            # Session tokens table
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS session_tokens (
                    token TEXT PRIMARY KEY,
                    username TEXT,
                    expires_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))

            # Driver auth tokens (persisted so they survive server restarts)
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS driver_tokens (
                    token TEXT PRIMARY KEY,
                    driver_id TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    expires_at TIMESTAMP NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))

            # API log table
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS api_log (
                    id SERIAL PRIMARY KEY,
                    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    operation TEXT,
                    endpoint TEXT,
                    request_summary TEXT,
                    success BOOLEAN,
                    status_code INTEGER,
                    response_body TEXT,
                    error_message TEXT
                )
            """))

            # Receipts table
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS receipts (
                    shipment_number TEXT PRIMARY KEY,
                    supplier TEXT,
                    expected_date TEXT,
                    status TEXT DEFAULT 'pending',
                    items_json TEXT,
                    pushed BOOLEAN DEFAULT FALSE,
                    wms_response TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))

            # Items table
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS items (
                    item_code TEXT PRIMARY KEY,
                    description TEXT,
                    barcode TEXT,
                    category TEXT,
                    unit_of_measure TEXT,
                    pushed BOOLEAN DEFAULT FALSE,
                    wms_response TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))

            # Driver location history table
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS driver_location_history (
                    id SERIAL PRIMARY KEY,
                    driver_id TEXT NOT NULL,
                    latitude DOUBLE PRECISION NOT NULL,
                    longitude DOUBLE PRECISION NOT NULL,
                    recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))

            # Messages table (driver ↔ admin messaging)
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS messages (
                    id SERIAL PRIMARY KEY,
                    driver_id TEXT NOT NULL,
                    driver_name TEXT,
                    body TEXT NOT NULL,
                    direction TEXT NOT NULL DEFAULT 'inbound',
                    is_read BOOLEAN DEFAULT FALSE,
                    sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))

            # Indexes
            conn.execute(text("CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS idx_orders_driver_id ON orders(driver_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS idx_orders_created_at ON orders(created_at DESC)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS idx_orders_status_created ON orders(status, created_at DESC)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS idx_orders_driver_status ON orders(driver_id, status)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS idx_run_orders_run_id ON run_orders(run_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS idx_messages_driver_id ON messages(driver_id)"))

            conn.commit()

        logger.info("✅ PostgreSQL tables created/verified")
        self._migrate_columns()

    def _migrate_columns(self):
        """Skip existing columns and fail visibly on a blocked migration."""
        migrations = [
            ('zones','max_stops','INTEGER DEFAULT 15'),
            ('zones','surcharge','NUMERIC(10,2) DEFAULT 0'),
            ('zones','postcodes',"TEXT DEFAULT ''"),
            ('orders', 'country', 'TEXT'),
            ('orders', 'address2', 'TEXT'),
            ('orders', 'delivery_company', 'TEXT'),
            ('orders', 'pickup_address', 'TEXT'),
            ('orders', 'pickup_suburb', 'TEXT'),
            ('orders', 'pickup_state', 'TEXT'),
            ('orders', 'pickup_postcode', 'TEXT'),
            ('orders', 'pickup_contact', 'TEXT'),
            ('orders', 'pickup_phone', 'TEXT'),

            # (table, column_name, column_definition)
            ('orders', 'proof_photo',          'TEXT'),
            ('orders', 'proof_signature',      'TEXT'),
            ('orders', 'delivery_notes',       'TEXT'),
            ('orders', 'special_instructions', 'TEXT'),
            ('orders', 'delivered_at',         'TIMESTAMP'),
            ('drivers', 'latitude',            'DOUBLE PRECISION'),
            ('drivers', 'longitude',           'DOUBLE PRECISION'),
            ('drivers', 'location_updated_at', 'TIMESTAMP'),
            ('drivers', 'pending_status',      'TEXT'),
            ('drivers', 'device_token',        'TEXT'),
            ('orders',  'weight',              'NUMERIC(10,2)'),
            ('admin_users', 'role',            "TEXT DEFAULT 'admin'"),
            ('admin_users', 'company_name',    'TEXT'),
        ]
        with self.engine.begin() as conn:
            conn.execute(text("SET LOCAL lock_timeout = '3s'"))
            existing = set(conn.execute(text("""
                SELECT table_name, column_name FROM information_schema.columns
                WHERE table_schema=current_schema()
            """)).tuples())
            for table, col, col_def in migrations:
                if (table, col) not in existing:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {col_def}"))

    def get_orders(self):
        """Get all orders."""
        from data.order_queries import orders
        return orders(self.engine)[0]

    def save_order(self, order_data, wms_response=None, pushed=False, queue=False):
        """Save an order."""
        # Creation is insert-only. A duplicate reference must never reset a delivery.
        columns = """order_id customer email phone address suburb postcode state parcels service_level
            status zone driver_id instructions tracking_number order_date created_at updated_at weight
            country address2 delivery_company pickup_address pickup_suburb pickup_state pickup_postcode
            pickup_contact pickup_phone special_instructions""".split()
        values = {key: order_data.get(key) for key in columns}
        values['special_instructions'] = values['special_instructions'] or values['instructions']
        with self.engine.begin() as db:
            if values['driver_id'] and not db.scalar(text(
                    'SELECT driver_id FROM drivers WHERE driver_id=:driver_id FOR KEY SHARE'), values):
                from data.dispatch import DispatchConflict
                raise DispatchConflict('Driver no longer exists. Refresh the driver list.')
            db.execute(text(f"INSERT INTO orders ({','.join(columns)}) VALUES "
                            f"({','.join(':' + key for key in columns)})"), values)

            if queue:
                from data.outbox import enqueue
                enqueue(db, order_data['order_id'], 'confirmation')

    def update_order_status(self, order_id, status, driver_id=None):
        """Update order status."""
        with self.engine.connect() as conn:
            if driver_id:
                conn.execute(text("""
                    UPDATE orders SET status = :status, driver_id = :driver_id, updated_at = CURRENT_TIMESTAMP
                    WHERE order_id = :order_id
                """), {'order_id': order_id, 'status': status, 'driver_id': driver_id})
            else:
                conn.execute(text("""
                    UPDATE orders SET status = :status, updated_at = CURRENT_TIMESTAMP
                    WHERE order_id = :order_id
                """), {'order_id': order_id, 'status': status})
            conn.commit()

    def allocate_pending(self, order_ids, driver_id):
        from data.dispatch import DispatchConflict
        if not order_ids:
            return
        args = dict(ids=list(order_ids), driver=driver_id)
        with self.engine.begin() as db:
            if not db.scalar(text("SELECT driver_id FROM drivers WHERE driver_id=:driver FOR UPDATE"),args):
                raise DispatchConflict('Driver unavailable. Refresh and try again.')
            locked = db.execute(text("""SELECT order_id FROM orders WHERE order_id=ANY(:ids)
                AND status='pending' AND (coalesce(driver_id,'')='' OR driver_id=:driver)
                ORDER BY order_id FOR UPDATE"""),args).all()
            if len(locked) != len(order_ids) or db.scalar(text("""SELECT EXISTS(SELECT FROM run_orders
                JOIN runs r USING(run_id) WHERE order_id=ANY(:ids) AND r.status='active')"""),args):
                raise DispatchConflict('Some orders are already assigned or closed. No changes saved.')
            db.execute(text("""UPDATE orders SET driver_id=:driver,status='allocated',
                updated_at=CURRENT_TIMESTAMP WHERE order_id=ANY(:ids)"""),args)

    def batch_update_order_status(self, order_ids, status, driver_id=None):
        """Update status for multiple orders in a single query."""
        if not order_ids:
            return
        ids_list = list(order_ids)
        with self.engine.connect() as conn:
            if driver_id:
                conn.execute(text("""
                    UPDATE orders SET status = :status, driver_id = :driver_id, updated_at = CURRENT_TIMESTAMP
                    WHERE order_id = ANY(:ids)
                """), {'status': status, 'driver_id': driver_id, 'ids': ids_list})
            else:
                conn.execute(text("""
                    UPDATE orders SET status = :status, updated_at = CURRENT_TIMESTAMP
                    WHERE order_id = ANY(:ids)
                """), {'status': status, 'ids': ids_list})
            conn.commit()

    def update_order_fields(self, order_id, **fields):
        """Update order fields."""
        if not fields:
            return

        set_clause = ', '.join([f"{k} = :{k}" for k in fields.keys()])
        fields['order_id'] = order_id

        with self.engine.connect() as conn:
            conn.execute(text(f"""
                UPDATE orders SET {set_clause}, updated_at = CURRENT_TIMESTAMP
                WHERE order_id = :order_id
            """), fields)
            conn.commit()

    def get_order_by_id(self, order_id):
        """Get order by ID."""
        result = pd.read_sql(
            "SELECT * FROM orders WHERE order_id = %(order_id)s",
            self.engine,
            params={'order_id': order_id}
        )
        # Return a plain dict (like local_store does) so callers can use .get()
        return result.iloc[0].to_dict() if not result.empty else None

    def get_order_by_tracking(self, tracking_number):
        """Get order by tracking number."""
        result = pd.read_sql(
            "SELECT order_id, tracking_number,status,created_at,suburb,state,postcode,service_level,parcels FROM orders WHERE tracking_number = %(tracking)s",
            self.engine,
            params={'tracking': tracking_number}
        )
        return result.iloc[0].to_dict() if not result.empty else None

    def tracking_number_exists(self, tracking_number):
        """Check if tracking number exists."""
        with self.engine.connect() as conn:
            result = conn.execute(text("""
                SELECT COUNT(*) as count FROM orders WHERE tracking_number = :tracking
            """), {'tracking': tracking_number})
            return result.fetchone()[0] > 0

    # Drivers
    def get_drivers(self):
        """Get all drivers with calculated statistics."""
        with self.engine.connect() as db:
            result = db.execute(text("""
                SELECT d.driver_id,d.name,d.vehicle_type,d.plate,d.status,d.current_zone,d.phone,
                    d.rating,d.created_at,d.latitude,d.longitude,d.location_updated_at,d.pending_status,
                    coalesce(s.active,0) AS active_orders,coalesce(s.today,0) AS deliveries_today,
                    coalesce(s.rate,d.success_rate) AS success_rate
                FROM drivers d LEFT JOIN (
                    SELECT driver_id, count(*) FILTER(WHERE status IN ('allocated','in_transit')) AS active,
                    count(*) FILTER(WHERE status='delivered' AND
                        COALESCE(delivered_at,updated_at)::date=:today) AS today,
                    avg((status='delivered')::int) FILTER(WHERE status IN ('delivered','failed'))::float AS rate
                    FROM orders WHERE driver_id IS NOT NULL GROUP BY driver_id
                ) s USING(driver_id) ORDER BY name
            """), {'today':_now().date()})
            return pd.DataFrame(result.fetchall(), columns=result.keys())

    def save_driver(self, driver_data):
        """Save a driver."""
        with self.engine.connect() as conn:
            conn.execute(text("""
                INSERT INTO drivers (
                    driver_id, name, vehicle_type, plate, status, current_zone, phone,
                    deliveries_today, success_rate, rating, active_orders, created_at
                ) VALUES (
                    :driver_id, :name, :vehicle_type, :plate, :status, :current_zone, :phone,
                    :deliveries_today, :success_rate, :rating, :active_orders, CURRENT_TIMESTAMP
                )
            """), {
                'driver_id': driver_data['driver_id'],
                'name': driver_data['name'],
                'vehicle_type': driver_data.get('vehicle_type', 'Van'),
                'plate': driver_data.get('plate', ''),
                'status': driver_data.get('status', 'available'),
                'current_zone': driver_data.get('current_zone', ''),
                'phone': driver_data.get('phone', ''),
                'deliveries_today': driver_data.get('deliveries_today', 0),
                'success_rate': driver_data.get('success_rate', 0.95),
                'rating': driver_data.get('rating', 4.5),
                'active_orders': driver_data.get('active_orders', 0),
            })
            conn.commit()

    def update_driver(self, driver_id, driver_data):
        """Update driver."""
        if not driver_data.keys() <= {'name','vehicle_type','plate','status','current_zone','phone'}:
            raise ValueError('Unsupported driver change.')
        fields = {k: v for k, v in driver_data.items()}
        fields['driver_id'] = driver_id

        set_clause = ', '.join([f"{k} = :{k}" for k in driver_data.keys()])

        with self.engine.connect() as conn:
            if 'phone' in fields:
                old = conn.scalar(text('SELECT phone FROM drivers WHERE driver_id=:driver_id FOR UPDATE'),fields)
                if old != fields['phone']:
                    for table in ('driver_tokens','driver_credentials'):
                        conn.execute(text(f'DELETE FROM {table} WHERE driver_id=:driver_id'),fields)
                    set_clause += ', device_token=NULL'
            conn.execute(text(f"""
                UPDATE drivers SET {set_clause} WHERE driver_id = :driver_id
            """), fields)
            conn.commit()

    def delete_driver(self, driver_id):
        """Delete driver."""
        with self.engine.connect() as conn:
            conn.execute(text("SELECT driver_id FROM drivers WHERE driver_id=:id FOR UPDATE"), {'id':driver_id})
            if conn.scalar(text("""SELECT EXISTS(SELECT FROM orders WHERE driver_id=:id
                AND status IN ('pending','allocated','in_transit'))"""), {'id':driver_id}):
                raise ValueError("Reassign unfinished orders before deleting this driver.")
            for table in ('driver_credentials', 'driver_tokens'):
                conn.execute(text(f"DELETE FROM {table} WHERE driver_id=:driver"), {'driver': driver_id})
            conn.execute(text("DELETE FROM drivers WHERE driver_id = :driver_id"), {'driver_id': driver_id})
            conn.commit()

    def update_driver_location(self, driver_id, latitude, longitude, timestamp=None):
        """Update driver's current location and append to history."""
        from datetime import datetime as dt

        if timestamp is None:
            timestamp = dt.now().isoformat()

        with self.engine.connect() as conn:
            conn.execute(text("""
                UPDATE drivers
                SET latitude = :latitude,
                    longitude = :longitude,
                    location_updated_at = :timestamp
                WHERE driver_id = :driver_id
            """), {
                'driver_id': driver_id,
                'latitude': latitude,
                'longitude': longitude,
                'timestamp': timestamp,
            })
            conn.execute(text("""
                INSERT INTO driver_location_history (driver_id, latitude, longitude, recorded_at)
                VALUES (:driver_id, :latitude, :longitude, :timestamp)
            """), {
                'driver_id': driver_id,
                'latitude': latitude,
                'longitude': longitude,
                'timestamp': timestamp,
            })
            conn.commit()

    def save_driver_device_token(self, driver_id: str, token: str):
        """Store the APNs device token for a driver so push notifications can be sent."""
        with self.engine.connect() as conn:
            conn.execute(text("""
                UPDATE drivers SET device_token = :token WHERE driver_id = :driver_id
            """), {'driver_id': driver_id, 'token': token})
            conn.commit()

    def get_driver_device_token(self, driver_id: str):
        """Return the stored APNs device token for a driver, or None."""
        try:
            with self.engine.connect() as conn:
                result = conn.execute(text(
                    "SELECT device_token FROM drivers WHERE driver_id = :driver_id"
                ), {'driver_id': driver_id})
                row = result.fetchone()
                return row[0] if row and row[0] else None
        except Exception:
            return None

    def get_driver_location_history(self, driver_id, date=None):
        """Return location history for a driver, optionally filtered to one date (YYYY-MM-DD)."""
        if date:
            return pd.read_sql(
                """
                SELECT driver_id, latitude, longitude, recorded_at
                FROM driver_location_history
                WHERE driver_id = %(driver_id)s
                  AND recorded_at >= (%(date)s::date::timestamp AT TIME ZONE 'Australia/Sydney') AT TIME ZONE 'UTC'
                  AND recorded_at < ((%(date)s::date+1)::timestamp AT TIME ZONE 'Australia/Sydney') AT TIME ZONE 'UTC'
                ORDER BY recorded_at ASC
                """,
                self.engine,
                params={'driver_id': driver_id, 'date': date},
            )
        return pd.read_sql(
            """
            SELECT driver_id, latitude, longitude, recorded_at
            FROM driver_location_history
            WHERE driver_id = %(driver_id)s
            ORDER BY recorded_at ASC
            """,
            self.engine,
            params={'driver_id': driver_id},
        )

    def driver_go_online(self, driver_id):
        """Set driver status to available and clear any pending offline request."""
        with self.engine.connect() as conn:
            conn.execute(text(
                "UPDATE drivers SET status = 'available', pending_status = NULL WHERE driver_id = :driver_id"
            ), {'driver_id': driver_id})
            conn.commit()

    def request_driver_offline(self, driver_id):
        """Mark driver as having a pending offline request awaiting admin approval."""
        with self.engine.connect() as conn:
            conn.execute(text(
                "UPDATE drivers SET pending_status = 'offline' WHERE driver_id = :driver_id"
            ), {'driver_id': driver_id})
            conn.commit()

    def approve_driver_offline(self, driver_id):
        """Admin approves the offline request — set status to offline and clear pending."""
        with self.engine.connect() as conn:
            conn.execute(text(
                "UPDATE drivers SET status = 'offline', pending_status = NULL WHERE driver_id = :driver_id"
            ), {'driver_id': driver_id})
            conn.commit()

    # Runs
    def get_runs(self):
        """Get all runs."""
        with self.engine.connect() as db:
            rows = db.execute(text("""SELECT r.*, CASE WHEN r.status='cancelled' THEN 0 ELSE (
                SELECT COUNT(*) FROM run_orders ro JOIN orders o USING(order_id)
                WHERE ro.run_id=r.run_id AND o.driver_id=r.driver_id AND o.status='failed'
            ) END AS failed_stops FROM (
                SELECT * FROM runs WHERE status='active'
                UNION ALL (SELECT * FROM runs WHERE status<>'active' ORDER BY created_at DESC LIMIT 10)
            ) r ORDER BY r.created_at DESC"""))
            return pd.DataFrame(rows.fetchall(), columns=rows.keys())

    def save_run(self, run_data):
        """Save a run."""
        with self.engine.connect() as conn:
            conn.execute(text("""
                INSERT INTO runs (
                    run_id, zone, driver_id, driver_name, status, total_stops, completed,
                    created_at, updated_at
                ) VALUES (
                    :run_id, :zone, :driver_id, :driver_name, :status, :total_stops, :completed,
                    :created_at, CURRENT_TIMESTAMP
                )
                ON CONFLICT (run_id) DO UPDATE SET
                    zone = EXCLUDED.zone,
                    driver_id = EXCLUDED.driver_id,
                    driver_name = EXCLUDED.driver_name,
                    status = EXCLUDED.status,
                    total_stops = EXCLUDED.total_stops,
                    completed = EXCLUDED.completed,
                    updated_at = CURRENT_TIMESTAMP
            """), {
                'run_id': run_data['run_id'],
                'zone': run_data.get('zone', ''),
                'driver_id': run_data.get('driver_id', ''),
                'driver_name': run_data.get('driver_name', ''),
                'status': run_data.get('status', 'active'),
                'total_stops': run_data.get('total_stops', 0),
                'completed': run_data.get('completed', 0),
                'created_at': run_data.get('created_at', _now().isoformat()),
            })
            conn.commit()

    def save_run_orders(self, run_id, order_ids):
        """Save run orders in a single batch insert."""
        if not order_ids:
            return
        rows = [{'run_id': run_id, 'order_id': oid, 'seq': seq} for seq, oid in enumerate(order_ids, 1)]
        with self.engine.connect() as conn:
            conn.execute(text("""
                INSERT INTO run_orders (run_id, order_id, stop_sequence, status)
                VALUES (:run_id, :order_id, :seq, 'pending')
            """), rows)
            conn.commit()

    def get_run_orders(self, run_id):
        """Get orders for a run."""
        return pd.read_sql(
            """
            SELECT ro.stop_sequence,o.order_id,o.customer,o.address,o.suburb,o.state,o.postcode,o.status,o.driver_id FROM orders o
            JOIN run_orders ro ON o.order_id = ro.order_id
            WHERE ro.run_id = %(run_id)s
            ORDER BY ro.stop_sequence
            """,
            self.engine,
            params={'run_id': run_id}
        )

    def update_run_status(self, run_id, status):
        """Update run status."""
        with self.engine.connect() as conn:
            conn.execute(text("""
                UPDATE runs SET status = :status, updated_at = CURRENT_TIMESTAMP
                WHERE run_id = :run_id
            """), {'run_id': run_id, 'status': status})
            conn.commit()

    def update_run_progress(self, run_id, completed):
        """Update run progress."""
        with self.engine.connect() as conn:
            conn.execute(text("""
                UPDATE runs SET completed = :completed, updated_at = CURRENT_TIMESTAMP
                WHERE run_id = :run_id
            """), {'run_id': run_id, 'completed': completed})
            conn.commit()

    def count_runs_today(self):
        """Count runs created today."""
        today = _now().strftime('%Y-%m-%d')
        with self.engine.connect() as conn:
            result = conn.execute(text("""
                SELECT COUNT(*) as count FROM runs
                WHERE DATE(created_at) = :today
            """), {'today': today})
            return result.fetchone()[0]

    # Settings
    def get_setting(self, key, default=None):
        """Get a setting."""
        with self.engine.connect() as conn:
            value = conn.scalar(text("SELECT value FROM settings WHERE key=:key"), {'key':key})
            return default if value is None else value

    def set_setting(self, key, value):
        """Set a setting."""
        with self.engine.connect() as conn:
            conn.execute(text("""
                INSERT INTO settings (key, value, updated_at)
                VALUES (:key, :value, CURRENT_TIMESTAMP)
                ON CONFLICT (key) DO UPDATE SET
                    value = EXCLUDED.value,
                    updated_at = CURRENT_TIMESTAMP
            """), {'key': key, 'value': value})
            conn.commit()

    def get_all_settings(self):
        """Get all settings."""
        result = pd.read_sql("SELECT key, value FROM settings", self.engine)
        return result.set_index('key')['value'].to_dict() if not result.empty else {}

    def set_settings_bulk(self, settings_dict):
        """Set multiple settings in a single transaction."""
        if not settings_dict:
            return
        rows = [{'key': k, 'value': str(v)} for k, v in settings_dict.items()]
        with self.engine.connect() as conn:
            conn.execute(text("""
                INSERT INTO settings (key, value, updated_at)
                VALUES (:key, :value, CURRENT_TIMESTAMP)
                ON CONFLICT (key) DO UPDATE SET
                    value = EXCLUDED.value,
                    updated_at = CURRENT_TIMESTAMP
            """), rows)
            conn.commit()

    # Zones
    def get_zones(self):
        """Get all zones."""
        with self.engine.connect() as db:
            result = db.execute(text("SELECT * FROM zones ORDER BY zone_name"))
            return pd.DataFrame(result.fetchall(),columns=result.keys())

    def save_zone(self, zone_data):
        from data.order_queries import suburbs
        import json
        values = dict(max_stops=15, surcharge=0, postcodes='')
        values.update(zone_data)
        values['suburbs'] = json.dumps(suburbs(zone_data.get('suburbs')))
        with self.engine.begin() as db:
            db.execute(text("""INSERT INTO zones(zone_name,suburbs,postcodes,surcharge,max_stops)
                VALUES (:zone_name,:suburbs,:postcodes,:surcharge,:max_stops)
                ON CONFLICT(zone_name) DO UPDATE SET suburbs=excluded.suburbs,
                postcodes=excluded.postcodes,surcharge=excluded.surcharge,max_stops=excluded.max_stops"""),values)

    def delete_zone(self, zone_name):
        """Delete a zone."""
        with self.engine.connect() as conn:
            conn.execute(text("DELETE FROM zones WHERE zone_name = :zone_name"), {'zone_name': zone_name})
            conn.commit()

    def seed_default_zones(self):
        """Seed default zones - only if zones table is empty."""
        zones_df = self.get_zones()
        if not zones_df.empty:
            return

        from config.constants import ZONE_MAPPING
        for zone_name, suburbs in ZONE_MAPPING.items():
            self.save_zone({
                'zone_name': zone_name,
                'suburbs': ','.join(suburbs)
            })

    # Admin authentication
    def get_admin_user(self, username):
        """Get admin user."""
        result = pd.read_sql(
            "SELECT * FROM admin_users WHERE username = %(username)s",
            self.engine,
            params={'username': username}
        )
        return result.iloc[0].to_dict() if not result.empty else None

    def create_admin_user(self, username, password_hash, salt, role='admin', company_name=''):
        """Create an admin or client user."""
        with self.engine.connect() as conn:
            conn.execute(text("""
                INSERT INTO admin_users (username, password_hash, salt, created_at, role, company_name)
                VALUES (:username, :password_hash, :salt, CURRENT_TIMESTAMP, :role, :company_name)
            """), {'username': username, 'password_hash': password_hash, 'salt': salt,
                   'role': role, 'company_name': company_name or ''})
            conn.commit()

    def session_summary(self, token):
        with self.engine.connect() as db:
            return db.execute(text("""SELECT a.role,
                coalesce((SELECT value FROM settings WHERE key='company_name'),'Warex Logistics') AS company,
                CASE WHEN a.role='admin' THEN (SELECT count(*) FROM messages
                    WHERE direction='inbound' AND NOT is_read) ELSE 0 END AS unread
                FROM session_tokens s JOIN admin_users a USING(username)
                WHERE s.token=:token AND s.expires_at>CURRENT_TIMESTAMP"""), {'token':token}).first()

    def get_role_for_token(self, token):
        """Return the role ('admin' or 'client') for a valid session token, or None."""
        with self.engine.connect() as conn:
            return conn.scalar(text("""SELECT a.role FROM session_tokens s
                JOIN admin_users a USING(username)
                WHERE s.token=:token AND s.expires_at>CURRENT_TIMESTAMP"""), {'token':token})

    def admin_user_count(self):
        """Count admin users."""
        with self.engine.connect() as conn:
            result = conn.execute(text("SELECT COUNT(*) as count FROM admin_users"))
            return result.fetchone()[0]

    # Session tokens
    def create_session_token(self, token, username, expires_at):
        """Create session token."""
        with self.engine.connect() as conn:
            conn.execute(text("""
                INSERT INTO session_tokens (token, username, expires_at, created_at)
                VALUES (:token, :username, :expires_at, CURRENT_TIMESTAMP)
            """), {'token': token, 'username': username, 'expires_at': expires_at})
            conn.commit()

    def get_session_token(self, token):
        """Get session token."""
        result = pd.read_sql(
            """
            SELECT * FROM session_tokens
            WHERE token = %(token)s AND expires_at > CURRENT_TIMESTAMP
            """,
            self.engine,
            params={'token': token}
        )
        return result.iloc[0].to_dict() if not result.empty else None

    def delete_session_token(self, token):
        """Delete session token."""
        with self.engine.connect() as conn:
            conn.execute(text("DELETE FROM session_tokens WHERE token = :token"), {'token': token})
            conn.commit()

    # Driver auth tokens (DB-backed so they survive server restarts)
    def save_driver_token(self, token, driver_id, phone, expires_at):
        """Persist a driver auth token to the database."""
        with self.engine.connect() as conn:
            conn.execute(text("""
                INSERT INTO driver_tokens (token, driver_id, phone, expires_at)
                VALUES (:token, :driver_id, :phone, :expires_at)
                ON CONFLICT (token) DO NOTHING
            """), {'token': token, 'driver_id': driver_id, 'phone': phone, 'expires_at': expires_at})
            conn.commit()

    def get_driver_token(self, token):
        """Return token data if valid and not expired, else None."""
        with self.engine.connect() as conn:
            result = conn.execute(text("""
                SELECT t.driver_id,t.phone,t.expires_at FROM driver_tokens t
                JOIN drivers d ON d.driver_id=t.driver_id AND d.phone=t.phone
                JOIN driver_credentials c ON c.driver_id=t.driver_id
                WHERE token = :token AND expires_at > CURRENT_TIMESTAMP
            """), {'token': token})
            row = result.fetchone()
        if row is None:
            return None
        return {'driver_id': row[0], 'phone': row[1], 'expires': str(row[2])}

    def delete_driver_token(self, token):
        """Invalidate a driver token."""
        with self.engine.connect() as conn:
            conn.execute(text("DELETE FROM driver_tokens WHERE token = :token"), {'token': token})
            conn.commit()

    def purge_expired_driver_tokens(self):
        """Remove expired tokens (called at login time to keep table lean)."""
        with self.engine.connect() as conn:
            conn.execute(text("DELETE FROM driver_tokens WHERE expires_at <= CURRENT_TIMESTAMP"))
            conn.commit()

    # API log
    def log_api_call(self, operation, endpoint, request_summary, success, status_code=None, response_body=None, error_message=None):
        """Log API call."""
        with self.engine.connect() as conn:
            conn.execute(text("""
                INSERT INTO api_log (
                    timestamp, operation, endpoint, request_summary,
                    success, status_code, response_body, error_message
                ) VALUES (
                    CURRENT_TIMESTAMP, :operation, :endpoint, :request_summary,
                    :success, :status_code, :response_body, :error_message
                )
            """), {
                'operation': operation,
                'endpoint': endpoint,
                'request_summary': request_summary,
                'success': success,
                'status_code': status_code,
                'response_body': response_body,
                'error_message': error_message
            })
            conn.commit()

    def get_api_log(self):
        """Get API log."""
        return pd.read_sql("SELECT * FROM api_log ORDER BY timestamp DESC LIMIT 100", self.engine)

    def clear_api_log(self):
        """Clear API log."""
        with self.engine.connect() as conn:
            conn.execute(text("DELETE FROM api_log"))
            conn.commit()

    # Receipts (WMS)
    def get_receipts(self):
        """Get all receipts."""
        return pd.read_sql("SELECT * FROM receipts ORDER BY created_at DESC", self.engine)

    def save_receipt(self, receipt_data, wms_response=None, pushed=False):
        """Save a receipt."""
        with self.engine.connect() as conn:
            conn.execute(text("""
                INSERT INTO receipts (
                    shipment_number, supplier, expected_date, status,
                    items_json, pushed, wms_response, created_at
                ) VALUES (
                    :shipment_number, :supplier, :expected_date, :status,
                    :items_json, :pushed, :wms_response, CURRENT_TIMESTAMP
                )
                ON CONFLICT (shipment_number) DO UPDATE SET
                    supplier = EXCLUDED.supplier,
                    expected_date = EXCLUDED.expected_date,
                    status = EXCLUDED.status,
                    items_json = EXCLUDED.items_json,
                    pushed = EXCLUDED.pushed,
                    wms_response = EXCLUDED.wms_response
            """), {
                'shipment_number': receipt_data['shipment_number'],
                'supplier': receipt_data.get('supplier', ''),
                'expected_date': receipt_data.get('expected_date', ''),
                'status': receipt_data.get('status', 'pending'),
                'items_json': receipt_data.get('items_json', '[]'),
                'pushed': pushed,
                'wms_response': str(wms_response) if wms_response else None
            })
            conn.commit()

    # Items
    def get_items(self):
        """Get all items."""
        return pd.read_sql("SELECT * FROM items ORDER BY created_at DESC", self.engine)

    def save_item(self, item_data, wms_response=None, pushed=False):
        """Save an item."""
        with self.engine.connect() as conn:
            conn.execute(text("""
                INSERT INTO items (
                    item_code, description, barcode, category, unit_of_measure,
                    pushed, wms_response, created_at
                ) VALUES (
                    :item_code, :description, :barcode, :category, :unit_of_measure,
                    :pushed, :wms_response, CURRENT_TIMESTAMP
                )
                ON CONFLICT (item_code) DO UPDATE SET
                    description = EXCLUDED.description,
                    barcode = EXCLUDED.barcode,
                    category = EXCLUDED.category,
                    unit_of_measure = EXCLUDED.unit_of_measure,
                    pushed = EXCLUDED.pushed,
                    wms_response = EXCLUDED.wms_response
            """), {
                'item_code': item_data['item_code'],
                'description': item_data.get('description', ''),
                'barcode': item_data.get('barcode', ''),
                'category': item_data.get('category', ''),
                'unit_of_measure': item_data.get('unit_of_measure', 'EA'),
                'pushed': pushed,
                'wms_response': str(wms_response) if wms_response else None
            })
            conn.commit()

    def delete_item(self, item_code):
        """Delete an item."""
        with self.engine.connect() as conn:
            conn.execute(text("DELETE FROM items WHERE item_code = :item_code"), {'item_code': item_code})
            conn.commit()

    # === Messages ===

    def save_message(self, driver_id, driver_name, body, direction='inbound'):
        """Save a driver↔admin message. direction: 'inbound' = driver→admin, 'outbound' = admin→driver."""
        sent_at = _now().isoformat()
        with self.engine.connect() as conn:
            result = conn.execute(text("""
                INSERT INTO messages (driver_id, driver_name, body, direction, is_read, sent_at)
                VALUES (:driver_id, :driver_name, :body, :direction, FALSE, :sent_at)
                RETURNING id
            """), {
                'driver_id': driver_id,
                'driver_name': driver_name,
                'body': body,
                'direction': direction,
                'sent_at': sent_at,
            })
            row = result.fetchone()
            conn.commit()
        return row[0] if row else None

    def get_messages_for_driver(self, driver_id, limit=100):
        """Get all messages for a specific driver (conversation thread)."""
        result = pd.read_sql(
            "SELECT * FROM messages WHERE driver_id = %(driver_id)s ORDER BY sent_at DESC, id DESC LIMIT %(limit)s",
            self.engine,
            params={'driver_id': driver_id, 'limit': limit},
        )
        return result.iloc[::-1].to_dict('records')

    def get_all_messages(self, limit=500):
        """Get all messages for the admin dashboard."""
        return pd.read_sql(
            "SELECT DISTINCT ON (driver_id) driver_id, driver_name FROM messages ORDER BY driver_id, sent_at DESC, id DESC",
            self.engine,
            params={'limit': limit},
        )

    def get_unread_count(self, driver_id=None):
        """Count unread inbound messages. Optionally filter by driver."""
        with self.engine.connect() as conn:
            if driver_id:
                result = conn.execute(text("""
                    SELECT COUNT(*) FROM messages
                    WHERE driver_id=:driver_id AND direction='inbound' AND is_read=FALSE
                """), {'driver_id': driver_id})
            else:
                result = conn.execute(text("""
                    SELECT COUNT(*) FROM messages WHERE direction='inbound' AND is_read=FALSE
                """))
            return result.fetchone()[0]

    def mark_messages_read(self, driver_id, ids):
        if ids:
            with self.engine.begin() as conn:
                conn.execute(text("""
                    UPDATE messages SET is_read=TRUE
                    WHERE driver_id=:driver AND direction='inbound'
                    AND NOT is_read AND id=ANY(:ids)
                """), {'driver': driver_id, 'ids': ids})

    def get_driver_unread_counts(self):
        """Return {driver_id: unread_count} for all drivers with unread messages."""
        result = pd.read_sql(
            "SELECT driver_id, COUNT(*) as cnt FROM messages WHERE direction='inbound' AND is_read=FALSE GROUP BY driver_id",
            self.engine,
        )
        return dict(zip(result['driver_id'], result['cnt']))
