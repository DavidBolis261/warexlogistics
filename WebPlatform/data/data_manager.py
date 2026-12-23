import random
import json
import hashlib
import logging
import secrets
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

_SYDNEY_TZ = ZoneInfo('Australia/Sydney')


def _now():
    """Return the current Sydney local time as a naive datetime (no tz suffix)."""
    return datetime.now(_SYDNEY_TZ).replace(tzinfo=None)


logger = logging.getLogger(__name__)

# Build sentinel — if Railway is running this file, we'll see this in the logs.
_BUILD_VERSION = "2026-02-21-v2"
logger.info(f"[data_manager] loaded — build version {_BUILD_VERSION}")

import pandas as pd

from config.settings import wms_config
from data.local_store import LocalStore
from data.mock_data import generate_mock_orders, generate_mock_drivers, generate_mock_runs
from api.client import DotWmsClient
from api.fulfilment import upsert_fulfilment_request, cancel_sales_order
from api.receipts import upsert_asn_receipt, cancel_receipt as api_cancel_receipt
from api.inventory import upsert_item_master_data, delete_item_master_data
from api.stock import adjust_uld_stock, create_uld as api_create_uld, destroy_uld as api_destroy_uld, move_uld as api_move_uld
from utils.email_service import send_order_confirmation, send_status_update, is_email_configured
from api.logistics import create_kitting_job as api_create_kitting_job


class DataManager:
    """Unified data access layer.

    Decides between:
    - PostgreSQL (Production): when DATABASE_URL is set
    - SQLite (Development): local file-based database
    - Demo mode: use mock data generators
    """

    def __init__(self):
        # Auto-detect database type
        database_url = os.environ.get('DATABASE_URL')

        if database_url:
            from data.postgres_store import PostgresStore
            self.store = PostgresStore(database_url)
            print("✅ Using PostgreSQL database (Production)")
        else:
            self.store = LocalStore()
            print("✅ Using SQLite database (Development)")

        from data.access import AccessStore
        self.access = AccessStore(self.store)
        self._client = None
        # Optional override set by the Streamlit dashboard (e.g. 'demo').
        # Never set by the Flask API server — keeps Streamlit out of this class.
        self._mode_override = None  # type: str or None
        # Seed default zones on first init
        if not database_url or os.getenv("WAREX_SCHEMA_MANAGED") != "1":
            self.store.seed_default_zones()

    @property
    def client(self):
        if self._client is None and wms_config.is_configured:
            self._client = DotWmsClient(wms_config)
        return self._client

    @property
    def is_live(self):
        return wms_config.is_configured and self.client is not None

    @property
    def data_mode(self) -> str:
        # Explicit override wins (set by app.py after reading st.session_state)
        if self._mode_override:
            return self._mode_override
        # Otherwise infer from store type — works correctly in both Flask and Streamlit
        from data.postgres_store import PostgresStore
        if isinstance(self.store, PostgresStore):
            return 'live' if self.is_live else 'local'
        return 'local'

    def set_mode(self, mode: str) -> None:
        """Called by the Streamlit dashboard to set demo/live/local override."""
        self._mode_override = mode if mode in ('demo', 'live', 'local') else None

    # === Orders ===

    def get_orders(self):
        if self.data_mode == 'demo':
            return generate_mock_orders(50)
        return self.store.get_orders()

    def create_order(self, order_data):
        # Use tracking number as order ID
        tracking_number = self._generate_tracking_number()
        order_data['order_id'] = tracking_number
        order_data['tracking_number'] = tracking_number
        order_data['status'] = 'pending'
        order_data['created_at'] = _now().isoformat()
        order_data['updated_at'] = _now().isoformat()
        order_data['order_date'] = _now().strftime('%Y-%m-%d')

        wms_result = None
        pushed = False

        if self.data_mode == 'live':
            wms_result = upsert_fulfilment_request(self.client, order_data)
            pushed = wms_result.get('success', False)
            self.store.log_api_call(
                operation='UpsertFulfilmentRequest',
                endpoint=f"{wms_config.base_url}/UpsertFulfilmentRequest/",
                request_summary=f"Order {tracking_number} for {order_data['customer']}",
                success=pushed,
                status_code=wms_result.get('status_code'),
                response_body=json.dumps(wms_result.get('response', '')),
                error_message=wms_result.get('error'),
            )

        from data.outbox import enabled
        queue = bool(order_data.get('email') and enabled(self.store) and is_email_configured(self))
        if queue:
            self.store.save_order(order_data, queue=True)
        else:
            self.store.save_order(order_data, wms_response=wms_result, pushed=pushed)

        # Send confirmation email if configured and customer has email
        email_sent = False
        if not queue and order_data.get('email') and is_email_configured(self):
            result = send_order_confirmation(self, order_data)
            email_sent = result.get('success', False)

        # Push notification — fire when a driver is assigned at order creation time
        assigned_driver_id = order_data.get('driver_id', '').strip()
        if assigned_driver_id:
            try:
                from utils.push_notifications import send_push_notification
                device_token = self.store.get_driver_device_token(assigned_driver_id)
                if device_token:
                    logger.warning(f"[push] Sending new order notification to driver {assigned_driver_id}")
                    send_push_notification(
                        device_token,
                        title="📦 New Order Assigned",
                        body=f"A new delivery has been assigned to you.",
                    )
                else:
                    logger.warning(f"[push] No device token for driver {assigned_driver_id}")
            except Exception as exc:
                logger.warning(f"[push] Failed to notify driver {assigned_driver_id}: {exc}")

        return {
            'success': True,
            'order_id': tracking_number,
            'tracking_number': tracking_number,
            'wms_pushed': pushed,
            'email_sent': email_sent,
            'email_queued': queue,
            'mock': self.data_mode == 'demo',
        }

    def push_order_to_wms(self, order_data):
        if not self.is_live:
            return {'success': False, 'mock': True, 'error': 'WMS not configured'}

        result = upsert_fulfilment_request(self.client, order_data)
        self.store.log_api_call(
            operation='UpsertFulfilmentRequest',
            endpoint=f"{wms_config.base_url}/UpsertFulfilmentRequest/",
            request_summary=f"Push order {order_data.get('order_id', 'unknown')}",
            success=result.get('success', False),
            status_code=result.get('status_code'),
            response_body=json.dumps(result.get('response', '')),
            error_message=result.get('error'),
        )

        if result.get('success') and not hasattr(self.store, 'engine'):
            self.store.save_order(order_data, wms_response=result, pushed=True)

        return result

    def cancel_order(self, order_id):
        if self.is_live:
            result = cancel_sales_order(self.client, order_id)
            self.store.log_api_call(
                operation='CancelSalesOrder',
                endpoint=f"{wms_config.base_url}/CancelSalesOrder/",
                request_summary=f"Cancel order {order_id}",
                success=result.get('success', False),
                status_code=result.get('status_code'),
                response_body=json.dumps(result.get('response', '')),
                error_message=result.get('error'),
            )
            if not result.get('success'):
                return result

        self.update_order(order_id, skip_email=True, status='failed')
        return {'success': True}

    def allocate_order(self, order_id, driver_name):
        self.allocate_orders([order_id],driver_name)

    def allocate_orders(self, ids, driver_name):
        from data.dispatch import DispatchConflict
        drivers = self.get_drivers()
        match = drivers[(drivers.driver_id == driver_name) | (drivers.name == driver_name)]
        if len(match) != 1:
            raise DispatchConflict('Select a unique driver.')
        driver = match.iloc[0]['driver_id']
        if hasattr(self.store,'engine'):
            self.store.allocate_pending(ids, driver)
        else:
            self.store.batch_update_order_status(ids, 'allocated', driver_id=driver)
        try:
            from utils.push_notifications import send_push_notification
            token = self.store.get_driver_device_token(driver)
            if token:
                send_push_notification(token, title="Delivery assignment",
                                       body=f"{len(ids)} new deliveries assigned.")
        except Exception:
            logger.warning('Push unavailable for assigned driver')

    def update_order(self, order_id, skip_email=False, expected_driver=None, expected_status=None, **fields):
        """Update order fields (status, zone, driver_id, proof_photo, etc.).

        Pass ``skip_email=True`` when the caller will handle email dispatch
        independently (e.g. the iOS driver API, which calls /notify after
        uploading the proof photo).  Dashboard-triggered updates leave this
        False so the existing auto-email behaviour is preserved, but emails
        are only sent when the status actually transitions to a new value.
        """
        if fields.get('driver_id'):
            drivers = self.get_drivers()
            matches = drivers[(drivers['driver_id'] == fields['driver_id']) | (drivers['name'] == fields['driver_id'])]
            if len(matches) != 1:
                raise ValueError('Select a unique driver.')
            fields['driver_id'] = matches.iloc[0]['driver_id']
        from data.outbox import enabled
        new_status = fields.get('status') if not skip_email else None
        queue = bool(new_status and enabled(self.store) and is_email_configured(self))

        if hasattr(self.store, 'engine'):
            from data.dispatch import update_stop
            old_status = update_stop(self.store.engine, order_id, fields, expected_driver, expected_status, queue)
        else:
            old_status = (self.store.get_order_by_id(order_id) or {}).get('status')
            self.store.update_order_fields(order_id, **fields)
            if 'status' in fields:
                self.access.sync_run_progress()
        if 'status' in fields:
            if fields['status'] == 'delivered':
                try:
                    from integrations.starshipit import StarshipitSync
                    StarshipitSync(self).reconcile_deliveries()
                except Exception:
                    logger.error('Starshipit delivery queue needs retry; local delivery was saved.')

        # Step 2 — send email only when the status actually transitions to a
        # new value.  Prevents duplicate emails when multiple paths touch the
        # same order (e.g. dashboard sets in_transit, then driver scans).
        if not queue and new_status and new_status != old_status:
            try:
                self._try_send_status_email(order_id, new_status)
            except Exception as exc:
                logger.error(f"[email] uncaught exception for order {order_id}: {exc}", exc_info=True)

    def _try_send_status_email(self, order_id, new_status):
        """Best-effort email notification.  Isolated so it can never crash the caller."""
        logger.info(f"[email] order {order_id} status → {new_status}")

        if not is_email_configured(self):
            logger.warning(
                f"[email] skipped for order {order_id}: email not configured "
                f"(check RESEND_API_KEY env var, EMAIL_FROM_ADDRESS env var, and "
                f"email_notifications_enabled setting in the dashboard)"
            )
            return

        order_raw = self.store.get_order_by_id(order_id)

        # Defensive: handle Series, dict, or None from any store version
        if order_raw is None:
            logger.warning(f"[email] skipped for order {order_id}: order not found in DB")
            return

        # Ensure we always work with a plain dict — older postgres_store
        # versions returned a Pandas Series instead of a dict.
        if hasattr(order_raw, 'to_dict') and callable(order_raw.to_dict):
            order_dict = order_raw.to_dict()
        else:
            order_dict = dict(order_raw)

        to_email = order_dict.get('email', '') or ''
        if not to_email:
            logger.warning(f"[email] skipped for order {order_id}: no customer email on record")
            return

        logger.info(f"[email] sending '{new_status}' notification for order {order_id}")
        result = send_status_update(self, order_dict, new_status)
        if result.get('success'):
            logger.info(f"[email] sent successfully for order {order_id}")
        else:
            logger.warning(f"[email] send failed for order {order_id}: {result.get('error')}")

    # === Drivers ===

    def get_drivers(self):
        if self.data_mode == 'demo':
            return generate_mock_drivers(10)
        return self.store.get_drivers()

    def add_driver(self, driver_data):
        driver_id = f"DRV-{secrets.token_hex(8).upper()}"
        driver_data['driver_id'] = driver_id
        self.store.save_driver(driver_data)
        return {'success': True, 'driver_id': driver_id}

    def update_driver(self, driver_id, driver_data):
        self.store.update_driver(driver_id, driver_data)
        return {'success': True}

    def delete_driver(self, driver_id):
        self.store.delete_driver(driver_id)
        return {'success': True}

    def update_driver_location(self, driver_id, latitude, longitude, timestamp=None):
        """Update driver's current location for real-time tracking."""
        self.store.update_driver_location(driver_id, latitude, longitude, timestamp)
        return {'success': True}

    def get_driver_location_history(self, driver_id, date=None):
        """Return location history DataFrame for a driver on a given date (YYYY-MM-DD)."""
        if not hasattr(self.store, 'get_driver_location_history'):
            import pandas as pd
            return pd.DataFrame()
        return self.store.get_driver_location_history(driver_id, date=date)

    def driver_go_online(self, driver_id):
        """Driver accepts terms and goes online (status → available)."""
        self.store.driver_go_online(driver_id)
        return {'success': True}

    def request_driver_offline(self, driver_id):
        """Driver requests to go offline — pending admin approval."""
        self.store.request_driver_offline(driver_id)
        return {'success': True}

    def approve_driver_offline(self, driver_id):
        """Admin approves offline request — status → offline."""
        self.store.approve_driver_offline(driver_id)
        return {'success': True}

    def get_pending_offline_requests(self):
        """Return drivers who have a pending offline request."""
        drivers_df = self.get_drivers()
        if drivers_df.empty or 'pending_status' not in drivers_df.columns:
            return []
        pending = drivers_df[drivers_df['pending_status'] == 'offline']
        return pending.to_dict('records')

    # === Runs ===

    def get_runs(self):
        if self.data_mode == 'demo':
            return generate_mock_runs(15)
        runs = self.store.get_runs()
        if not runs.empty:
            # A failed attempt closes a stop without adding a successful delivery.
            finished = runs['completed'].fillna(0) + runs.get('failed_stops', 0)
            runs['progress'] = (finished / runs['total_stops'].replace(0, 1) * 100).clip(0, 100)
        return runs

    def create_run(self, zone, driver_id, driver_name, order_ids):
        today = _now().strftime('%y%m%d')
        run_id = f"RUN-{today}-{secrets.token_hex(6).upper()}"
        if hasattr(self.store, 'engine'):
            from data.dispatch import create_run, DispatchConflict
            try:
                create_run(self.store.engine, run_id, zone, driver_id, order_ids)
            except DispatchConflict as exc:
                return {'success': False, 'error': str(exc)}
        else:
            self.store.save_run(dict(run_id=run_id, zone=zone, driver_id=driver_id,
                                     driver_name=driver_name, status='active',
                                     total_stops=len(order_ids), completed=0))
            self.store.save_run_orders(run_id, order_ids)
            for oid in order_ids:
                self.store.update_order_status(oid, 'allocated', driver_id=driver_id)

        # Push notification — best-effort, never block the run creation
        try:
            from utils.push_notifications import notify_driver_new_run
            device_token = self.store.get_driver_device_token(driver_id)
            if device_token:
                logger.warning(f"[push] Sending notification to driver {driver_id} token ...{device_token[-6:]}")
                notify_driver_new_run(device_token, run_id, len(order_ids))
            else:
                logger.warning(f"[push] No device token for driver {driver_id} — iOS app needs to register")
        except Exception as exc:
            logger.warning(f"[push] Failed to notify driver {driver_id}: {exc}")

        return {'success': True, 'run_id': run_id}

    def update_run_progress(self, run_id, completed):
        self.store.update_run_progress(run_id, completed)
        return {'success': True}

    def complete_run(self, run_id):
        if hasattr(self.store, 'engine'):
            from data.dispatch import finish_run
            with self.store.engine.begin() as conn:
                return {'success': finish_run(conn, run_id)}
        orders = self.store.get_run_orders(run_id)
        if orders.empty or not orders.status.isin(['delivered', 'failed']).all():
            return {'success': False}
        self.access.sync_run_progress()
        return {'success': True}

    def cancel_run(self, run_id):
        if hasattr(self.store, 'engine'):
            from data.dispatch import finish_run
            with self.store.engine.begin() as conn:
                return {'success': finish_run(conn, run_id, cancel=True)}
        self.access.cancel_run(run_id)
        return {'success': True}

    def get_run_orders(self, run_id):
        return self.store.get_run_orders(run_id)

    # === Settings ===

    def get_setting(self, key, default=None):
        return self.store.get_setting(key, default)

    def get_all_settings(self):
        return self.store.get_all_settings()

    def save_settings(self, settings_dict):
        self.store.set_settings_bulk(settings_dict)

    # === Zones ===

    def get_zones(self):
        return self.store.get_zones()

    def save_zone(self, zone_data):
        self.store.save_zone(zone_data)

    def delete_zone(self, zone_name):
        self.store.delete_zone(zone_name)

    # === Receipts ===

    def get_receipts(self):
        if self.data_mode == 'demo':
            return pd.DataFrame()
        return self.store.get_receipts()

    def create_receipt(self, receipt_data):
        wms_result = None
        pushed = False

        if self.data_mode == 'live':
            wms_result = upsert_asn_receipt(self.client, receipt_data)
            pushed = wms_result.get('success', False)
            self.store.log_api_call(
                operation='UpsertASNReceipt',
                endpoint=f"{wms_config.base_url}/UpsertASNReceipt/",
                request_summary=f"Receipt {receipt_data['shipment_number']}",
                success=pushed,
                status_code=wms_result.get('status_code'),
                response_body=json.dumps(wms_result.get('response', '')),
                error_message=wms_result.get('error'),
            )

        self.store.save_receipt(receipt_data, wms_response=wms_result, pushed=pushed)
        return {
            'success': True,
            'wms_pushed': pushed,
        }

    def cancel_receipt(self, shipment_number, reason=''):
        if self.is_live:
            result = api_cancel_receipt(self.client, shipment_number, reason)
            self.store.log_api_call(
                operation='CancelReceiptJob',
                endpoint=f"{wms_config.base_url}/CancelReceiptJob/",
                request_summary=f"Cancel receipt {shipment_number}",
                success=result.get('success', False),
                status_code=result.get('status_code'),
                response_body=json.dumps(result.get('response', '')),
                error_message=result.get('error'),
            )
            return result
        return {'success': True, 'mock': True}

    # === Items ===

    def get_items(self):
        if self.data_mode == 'demo':
            return pd.DataFrame()
        return self.store.get_items()

    def upsert_item(self, item_data):
        wms_result = None
        pushed = False

        if self.data_mode == 'live':
            wms_result = upsert_item_master_data(self.client, item_data)
            pushed = wms_result.get('success', False)
            self.store.log_api_call(
                operation='UpsertItemMasterData',
                endpoint=f"{wms_config.base_url}/UpsertItemMasterData/",
                request_summary=f"Item {item_data['item_code']}",
                success=pushed,
                status_code=wms_result.get('status_code'),
                response_body=json.dumps(wms_result.get('response', '')),
                error_message=wms_result.get('error'),
            )

        self.store.save_item(item_data, wms_response=wms_result, pushed=pushed)
        return {'success': True, 'wms_pushed': pushed}

    def delete_item(self, item_code):
        if self.is_live:
            result = delete_item_master_data(self.client, item_code)
            self.store.log_api_call(
                operation='DeleteItemMasterData',
                endpoint=f"{wms_config.base_url}/DeleteItemMasterData/",
                request_summary=f"Delete item {item_code}",
                success=result.get('success', False),
                status_code=result.get('status_code'),
                response_body=json.dumps(result.get('response', '')),
                error_message=result.get('error'),
            )
            if not result.get('success'):
                return result

        self.store.delete_item(item_code)
        return {'success': True}

    # === Stock / ULD ===

    def adjust_stock(self, adjustment_data):
        if self.is_live:
            result = adjust_uld_stock(self.client, adjustment_data)
            self.store.log_api_call(
                operation='AdjustULDStock',
                endpoint=f"{wms_config.base_url}/AdjustULDStock/",
                request_summary=f"Adjust {adjustment_data['item_code']} on {adjustment_data['uld_barcode']}",
                success=result.get('success', False),
                status_code=result.get('status_code'),
                response_body=json.dumps(result.get('response', '')),
                error_message=result.get('error'),
            )
            return result
        return {'success': True, 'mock': True}

    def create_uld(self, uld_data):
        if self.is_live:
            result = api_create_uld(self.client, uld_data)
            self.store.log_api_call(
                operation='CreateULD',
                endpoint=f"{wms_config.base_url}/CreateULD/",
                request_summary=f"Create ULD {uld_data.get('barcode', 'auto')}",
                success=result.get('success', False),
                status_code=result.get('status_code'),
                response_body=json.dumps(result.get('response', '')),
                error_message=result.get('error'),
            )
            return result
        return {'success': True, 'mock': True}

    def destroy_uld(self, uld_barcode):
        if self.is_live:
            result = api_destroy_uld(self.client, uld_barcode)
            self.store.log_api_call(
                operation='DestroyULD',
                endpoint=f"{wms_config.base_url}/DestroyULD/",
                request_summary=f"Destroy ULD {uld_barcode}",
                success=result.get('success', False),
                status_code=result.get('status_code'),
                response_body=json.dumps(result.get('response', '')),
                error_message=result.get('error'),
            )
            return result
        return {'success': True, 'mock': True}

    def move_uld(self, uld_barcode, new_location):
        if self.is_live:
            result = api_move_uld(self.client, uld_barcode, new_location)
            self.store.log_api_call(
                operation='MoveULD',
                endpoint=f"{wms_config.base_url}/MoveULD/",
                request_summary=f"Move ULD {uld_barcode} to {new_location}",
                success=result.get('success', False),
                status_code=result.get('status_code'),
                response_body=json.dumps(result.get('response', '')),
                error_message=result.get('error'),
            )
            return result
        return {'success': True, 'mock': True}

    def create_kitting_job(self, job_data):
        if self.is_live:
            result = api_create_kitting_job(self.client, job_data)
            self.store.log_api_call(
                operation='UploadKitJob',
                endpoint=f"{wms_config.base_url}/UploadKitJob/",
                request_summary=f"Kitting job {job_data['pack_slip_number']}",
                success=result.get('success', False),
                status_code=result.get('status_code'),
                response_body=json.dumps(result.get('response', '')),
                error_message=result.get('error'),
            )
            return result
        return {'success': True, 'mock': True}

    # === WMS Inbound / Import ===

    def get_wms_open_jobs(self):
        """Fetch all open pack jobs from WMS."""
        if not self.is_live:
            return {'success': False, 'error': 'WMS not configured'}
        from api.pack_jobs import get_open_jobs
        result = get_open_jobs(self.client)
        self.store.log_api_call(
            operation='GetOpenPackJobsByTenant',
            endpoint=f"{wms_config.base_url}/GetOpenPackJobsByTenant/",
            request_summary='Fetch open pack jobs',
            success=result.get('success', False),
            status_code=result.get('status_code'),
            response_body=json.dumps(result.get('response', '')),
            error_message=result.get('error'),
        )
        return result

    def get_wms_job_manifest(self, pack_slip_number):
        """Fetch the full manifest for a single pack job."""
        if not self.is_live:
            return {'success': False, 'error': 'WMS not configured'}
        from api.pack_jobs import get_pack_job_manifest
        result = get_pack_job_manifest(self.client, pack_slip_number)
        self.store.log_api_call(
            operation='GetPackJobManifest',
            endpoint=f"{wms_config.base_url}/GetPackJobManifest/",
            request_summary=f'Manifest for {pack_slip_number}',
            success=result.get('success', False),
            status_code=result.get('status_code'),
            response_body=json.dumps(result.get('response', '')),
            error_message=result.get('error'),
        )
        return result

    def import_order_from_wms_manifest(self, manifest):
        """Import a single WMS pack job manifest as a new Warex order.

        Stores the pack slip number in the instructions field as [WMS:PACKSLIP]
        so duplicate imports can be detected on subsequent syncs.

        Returns dict with 'success', optionally 'skipped' if already imported.
        """
        pack_slip = (
            manifest.get('PackSlipNumber')
            or manifest.get('SalesOrderNumber')
            or manifest.get('OrderNumber')
            or str(manifest.get('JobID', ''))
        )
        if not pack_slip:
            return {'success': False, 'error': 'No PackSlipNumber in manifest'}

        # Duplicate check — scan existing orders for our WMS reference tag
        ref_tag = f'[WMS:{pack_slip}]'
        existing_orders = self.store.get_orders()
        if not existing_orders.empty and 'instructions' in existing_orders.columns:
            match = existing_orders[
                existing_orders['instructions'].fillna('').str.contains(ref_tag, regex=False)
            ]
            if not match.empty:
                return {'success': True, 'skipped': True, 'reason': 'already imported'}

        # Parse line items — WMS may return a single dict or a list
        lines = (
            manifest.get('Line')
            or manifest.get('Lines')
            or manifest.get('PackLines')
            or []
        )
        if isinstance(lines, dict):
            lines = [lines]

        # Use total quantity across all lines as parcel count
        parcel_count = 1
        try:
            total_qty = sum(int(l.get('Quantity', 1)) for l in lines if isinstance(l, dict))
            if total_qty > 0:
                parcel_count = total_qty
        except Exception:
            parcel_count = max(len(lines), 1)

        item_code = lines[0].get('ItemCode', 'PARCEL') if lines else 'PARCEL'

        extra_instructions = manifest.get('SpecialInstructions', '') or ''
        instructions = f'{ref_tag} {extra_instructions}'.strip()

        # Map carrier service name to a service level
        carrier = manifest.get('CarrierServiceName', '') or ''
        if 'express' in carrier.lower():
            service_level = 'express'
        elif 'economy' in carrier.lower():
            service_level = 'economy'
        else:
            service_level = 'standard'

        order_data = {
            'customer': manifest.get('DeliveryName') or manifest.get('CustomerCode', 'Unknown'),
            'delivery_company': manifest.get('CustomerCode', ''),
            'address': manifest.get('DeliveryAddress1', ''),
            'address2': manifest.get('DeliveryAddress2', ''),
            'suburb': manifest.get('DeliverySuburb', ''),
            'state': manifest.get('DeliveryState', 'NSW'),
            'postcode': str(manifest.get('DeliveryPostcode', '')),
            'country': manifest.get('DeliveryCountry', 'Australia'),
            'email': manifest.get('DeliveryEmail', ''),
            'phone': manifest.get('DeliveryPhone', ''),
            'parcels': parcel_count,
            'service_level': service_level,
            'item_code': item_code,
            'instructions': instructions,
            'special_instructions': instructions,
        }

        result = self.create_order(order_data)
        if result.get('success'):
            result['pack_slip_number'] = pack_slip
        return result

    def sync_orders_from_wms(self):
        """Fetch all open WMS pack jobs and import any that haven't been seen yet.

        Returns a summary dict: {imported, skipped, failed, errors, orders}.
        """
        summary = {'imported': 0, 'skipped': 0, 'failed': 0, 'errors': [], 'orders': []}

        jobs_result = self.get_wms_open_jobs()
        if not jobs_result.get('success'):
            return {'success': False, 'error': jobs_result.get('error', 'Failed to fetch open jobs')}

        # Parse jobs list — handle varying response shapes from the WMS
        resp = jobs_result.get('response', {})
        jobs = []
        if isinstance(resp, list):
            jobs = resp
        elif isinstance(resp, dict):
            for key in ('OpenJobsData', 'PackJobs', 'Jobs', 'PackingSlips', 'Results', 'Data', 'PackJob'):
                if key in resp:
                    val = resp[key]
                    jobs = val if isinstance(val, list) else [val]
                    break
            if not jobs and resp.get('PackSlipNumber'):
                jobs = [resp]  # single job returned at root level

        if not jobs:
            return {'success': True, **summary, 'message': 'No open jobs found in WMS'}

        for job in jobs:
            pack_slip = (
                job.get('PackSlipNumber')
                or job.get('SalesOrderNumber')
                or job.get('OrderNumber')
                or str(job.get('JobID', ''))
            )
            if not pack_slip:
                continue

            # GetPackJobManifest only works on closed jobs.
            # Import directly from the open jobs data which already contains
            # enough fields (DeliveryName, PackSlipNumber, OrderDate etc.).
            import_result = self.import_order_from_wms_manifest(job)
            if import_result.get('skipped'):
                summary['skipped'] += 1
            elif import_result.get('success'):
                summary['imported'] += 1
                summary['orders'].append({
                    'pack_slip': pack_slip,
                    'tracking_number': import_result.get('tracking_number'),
                })
            else:
                summary['failed'] += 1
                summary['errors'].append(f"{pack_slip}: {import_result.get('error')}")

        return {'success': True, **summary}

    # === Connection ===

    def test_wms_connection(self):
        if not self.is_live:
            return {'success': False, 'error': 'WMS not configured'}
        result = self.client.test_connection()
        self.store.log_api_call(
            operation='TestConnection',
            endpoint=wms_config.base_url,
            request_summary='Connection test',
            success=result.get('success', False),
            error_message=result.get('error'),
        )
        return result

    # === API Log ===

    def get_api_log(self):
        return self.store.get_api_log()

    def clear_api_log(self):
        self.store.clear_api_log()

    # === Tracking ===

    def _generate_tracking_number(self):
        """Generate a unique tracking number like WRX-2602-A3F7B1."""
        prefix = _now().strftime('%y%m')
        for _ in range(10):
            hex_part = secrets.token_hex(3).upper()
            tracking = f"WRX-{prefix}-{hex_part}"
            if not self.store.tracking_number_exists(tracking):
                return tracking
        raise RuntimeError("Failed to generate unique tracking number")

    def get_order_by_tracking(self, tracking_number):
        import re
        parcel = re.fullmatch(r'(WRX-[A-F0-9]{24})-(\d{3})', tracking_number)
        order = self.store.get_order_by_tracking(parcel[1] if parcel else tracking_number)
        if parcel and order and not 1 <= int(parcel[2]) <= int(order['parcels']):
            return None
        return order

    # === Authentication ===

    def _hash_password(self, password, salt=None):
        """Keep existing logins valid while using PBKDF2 for new passwords."""
        if salt is None:
            salt = 'pbkdf2-600k:' + secrets.token_hex(16)
        if salt.startswith('pbkdf2-600k:'):
            return hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 600000).hex(), salt
        pw_hash = hashlib.sha256((salt + password).encode('utf-8')).hexdigest()
        return pw_hash, salt

    def authenticate(self, username, password):
        """Verify username/password. Returns {'token', 'role', 'username'} if valid, None otherwise."""
        user = self.store.get_admin_user(username)
        if not user:
            return None
        import time
        from data.recovery import transaction
        params = dict(user=user['username'], now=int(time.time()), expiry=int(time.time())+900,
                      old=user['password_hash'], salt=user['salt'])
        with transaction(self.store) as execute:
            reserved = execute("""INSERT INTO login_attempts(username,failures,expires)
                VALUES (:user,1,:expiry) ON CONFLICT(username) DO UPDATE SET
                failures=CASE WHEN login_attempts.expires<=:now THEN 1 ELSE login_attempts.failures+1 END,
                expires=CASE WHEN login_attempts.expires<=:now THEN :expiry ELSE login_attempts.expires END
                WHERE login_attempts.expires<=:now OR login_attempts.failures<6""", params)
            if not reserved.rowcount:
                return None
        pw_hash, _ = self._hash_password(password, user['salt'])
        if not secrets.compare_digest(pw_hash, user['password_hash']):
            return None
        token = secrets.token_urlsafe(32)
        now = datetime.utcnow() if hasattr(self.store,'engine') else _now()
        params.update(token=token, expires=(now+timedelta(hours=12)).isoformat())
        params['pw'] = pw_hash
        if not user['salt'].startswith('pbkdf2-600k:'):
            params['pw'], params['salt'] = self._hash_password(password)
        with transaction(self.store) as execute:
            # Prevent issuing a session after a concurrent password reset.
            if not execute("""UPDATE admin_users SET password_hash=:pw,salt=:salt
                         WHERE username=:user AND password_hash=:old""", params).rowcount:
                return None
            execute('DELETE FROM login_attempts WHERE username=:user',params)
            execute("""INSERT INTO session_tokens(token,username,expires_at,created_at)
                    VALUES (:token,:user,:expires,CURRENT_TIMESTAMP)""", params)
        role = str(user.get('role') or 'admin')
        return {'token': token, 'role': role, 'username': user['username']}

    def get_role_for_token(self, token):
        """Return the role for a session token — used to restore role after page refresh."""
        if not token:
            return None
        try:
            return self.store.get_role_for_token(token)
        except Exception:
            return None

    def create_client(self, username, password, company_name=''):
        """Register a new client (partner) account."""
        if self.store.get_admin_user(username):
            return {'success': False, 'error': 'Username already taken'}
        if len(username) < 3:
            return {'success': False, 'error': 'Username must be at least 3 characters'}
        if len(password) < 8:
            return {'success': False, 'error': 'Password must be at least 8 characters'}
        pw_hash, salt = self._hash_password(password)
        self.store.create_admin_user(username, pw_hash, salt, role='client', company_name=company_name)
        token = secrets.token_urlsafe(32)
        expires = ((datetime.utcnow() if hasattr(self.store,'engine') else _now()) + timedelta(hours=12)).isoformat()
        self.store.create_session_token(token, username, expires)
        return {'success': True, 'token': token, 'role': 'client'}

    def validate_session_token(self, token):
        """Check if a session token is valid and not expired."""
        if not token:
            return False
        session = self.store.get_session_token(token)
        return session is not None

    def logout_token(self, token):
        """Invalidate a session token."""
        if token:
            self.store.delete_session_token(token)

    def create_admin(self, username, password):
        """Create an admin user. Returns dict with success and optional token."""
        if self.store.get_admin_user(username):
            return {'success': False, 'error': 'Username already exists'}
        pw_hash, salt = self._hash_password(password)
        self.store.create_admin_user(username, pw_hash, salt, role='admin')
        # Auto-login: create session token
        token = secrets.token_urlsafe(32)
        expires = ((datetime.utcnow() if hasattr(self.store,'engine') else _now()) + timedelta(hours=12)).isoformat()
        self.store.create_session_token(token, username, expires)
        return {'success': True, 'token': token, 'role': 'admin'}

    def admin_exists(self):
        """Check if any admin user exists."""
        return self.store.admin_user_count() > 0

    # === Messages ===

    def send_admin_reply(self, driver_id, driver_name, body):
        """Admin sends a message to a driver (direction='outbound')."""
        return self.store.save_message(driver_id, driver_name, body, direction='outbound')

    def get_messages_for_driver(self, driver_id, limit=100):
        """Get full conversation thread for a driver."""
        return self.store.get_messages_for_driver(driver_id, limit)

    def get_all_messages(self):
        """Get all messages (admin inbox)."""
        if self.data_mode == 'demo':
            return __import__('pandas').DataFrame()
        return self.store.get_all_messages()

    def get_unread_count(self):
        """Count unread inbound messages from drivers."""
        try:
            return self.store.get_unread_count()
        except Exception:
            return 0

    def get_driver_unread_counts(self):
        """Return {driver_id: unread_count} map."""
        try:
            return self.store.get_driver_unread_counts()
        except Exception:
            return {}

    def mark_messages_read(self, driver_id, thread):
        """Acknowledge only messages shown in this conversation."""
        try:
            self.store.mark_messages_read(driver_id, [int(m['id']) for m in thread if m['direction']=='inbound' and not m['is_read']])
        except Exception:
            pass
