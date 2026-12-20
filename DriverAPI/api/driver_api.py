"""
REST API endpoints for the Sydney Metro Courier driver mobile app.
Provides authentication and data access for drivers.
"""

from flask import Flask, request, jsonify
from functools import wraps
import secrets
import os
from datetime import datetime, timedelta, timezone
import logging
import pandas as pd
import base64
import io
from PIL import Image
from data.dispatch import DispatchConflict


def validated_image(value):
    if not isinstance(value, str) or len(value) > 5600000:
        raise ValueError
    encoded = value.split(',', 1)[-1] if value.startswith('data:image/') else value
    raw = base64.b64decode(encoded, validate=True)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError
    with Image.open(io.BytesIO(raw), formats=['PNG','JPEG']) as photo:
        if photo.width * photo.height > 16000000 or getattr(photo, 'n_frames', 1) != 1:
            raise ValueError
        photo.verify()
    with Image.open(io.BytesIO(raw)) as photo:
        photo.load()
    return encoded



def _now():
    """Return current UTC time (timezone-aware). Stored as UTC to avoid server tzdata DST issues."""
    return datetime.now(timezone.utc)

logger = logging.getLogger(__name__)


def create_driver_api(app: Flask, data_manager):
    """Register driver API routes with the Flask app."""

    # ── Token helpers ─────────────────────────────────────────────────────────

    def _get_token(token):
        return data_manager.store.get_driver_token(token)

    def _delete_token(token):
        data_manager.store.delete_driver_token(token)

    # ── Auth decorator ────────────────────────────────────────────────────────

    def require_auth(f):
        """Decorator to require valid authentication token."""
        @wraps(f)
        def decorated_function(*args, **kwargs):
            token = request.headers.get('Authorization', '').replace('Bearer ', '')

            if not token:
                return jsonify({'error': 'Unauthorized', 'message': 'Missing token'}), 401

            token_data = _get_token(token)
            if not token_data:
                return jsonify({'error': 'Unauthorized', 'message': 'Invalid or expired token'}), 401

            # Check expiration
            try:
                expires = datetime.fromisoformat(str(token_data['expires']))
                # Tokens stored before the UTC migration are naive — treat them as UTC
                if expires.tzinfo is None:
                    expires = expires.replace(tzinfo=timezone.utc)
                if expires < _now():
                    _delete_token(token)
                    return jsonify({'error': 'Unauthorized', 'message': 'Token expired'}), 401
            except (ValueError, KeyError):
                _delete_token(token)
                return jsonify({'error': 'Unauthorized', 'message': 'Invalid token data'}), 401

            request.driver_id = token_data['driver_id']
            request.driver_phone = token_data['phone']
            return f(*args, **kwargs)
        return decorated_function

    # ── Login ─────────────────────────────────────────────────────────────────

    @app.route('/api/driver/login', methods=['POST'])
    def driver_login():
        """
        Authenticate a driver using their phone number and dispatch-issued password.

        Request body:
        {
            "phone": "0412345678",
            "password": "your-driver-password"
        }
        """
        data = request.get_json(silent=True) or {}
        if os.environ.get('ENABLE_DRIVER_LOGIN', 'true').lower() != 'true':
            return jsonify({'error': 'Driver sign-in is temporarily unavailable during restoration'}), 503
        if not isinstance(data, dict):
            return jsonify({'error': 'A JSON object is required'}), 400
        phone = str(data.get('phone') or '').strip()

        if not phone or len(phone)>64 or len(str(data.get('password','')))>256:
            return jsonify({'error': 'Phone number is required'}), 400

        matches = data_manager.access.execute(
            'SELECT * FROM drivers WHERE phone=:phone LIMIT 2', {'phone':phone}, True)
        if len(matches) != 1:
            return jsonify({'error': 'Invalid phone number or password'}), 401
        driver = matches[0]
        token = secrets.token_urlsafe(32)
        expires = _now() + timedelta(days=30)
        issue = dict(token=token,phone=phone,expires=expires.isoformat())
        if not data_manager.access.verify_driver(driver['driver_id'], str(data.get('password', '')),issue=issue):
            return jsonify({'error': 'Invalid phone number or password'}), 401

        # Purge stale tokens periodically (on every login)
        try:
            if hasattr(data_manager.store, 'purge_expired_driver_tokens'):
                data_manager.store.purge_expired_driver_tokens()
        except Exception:
            pass

        driver_response = {
            'id': driver['driver_id'],
            'name': driver['name'],
            'phone': driver['phone'],
            'vehicleType': driver['vehicle_type'],
            'plateNumber': driver.get('plate', ''),
            'rating': float(driver.get('rating', 4.5)),
            'totalDeliveries': int(driver.get('deliveries_today', 0)),
            'successRate': float(driver.get('success_rate', 0.95)),
            'status': driver.get('status', 'offline'),
            'pendingStatus': driver.get('pending_status') or '',
            'currentZone': driver.get('current_zone', '')
        }

        return jsonify({
            'success': True,
            'token': token,
            'driver': driver_response,
            'expires_at': expires.isoformat()
        }), 200

    # ── Runs ──────────────────────────────────────────────────────────────────

    @app.route('/api/driver/runs', methods=['GET'])
    @require_auth
    def get_driver_runs():
        """Get delivery run for the authenticated driver."""
        driver_id = request.driver_id

        runs = []
        for row in data_manager.access.driver_runs(driver_id):
            runs.append({
                'id':row['run_id'], 'runNumber':row['run_id'], 'zone':row.get('zone') or '',
                'date':str(row['created_at']), 'status':row['status'].title(),
                'totalStops':int(row['actual_stops']), 'completedStops':int(row['delivered']),
                'estimatedDuration':int(row['actual_stops'])*600, 'totalDistance':0,
            })
        unplanned = data_manager.access.unplanned_count(driver_id)
        if unplanned:
            runs.insert(0, {'id':'unplanned','runNumber':'Unplanned deliveries','zone':'Assigned directly',
                'date':_now().isoformat(),'status':'Active','totalStops':unplanned,
                'completedStops':0,'estimatedDuration':unplanned*600,'totalDistance':0})
        requested_status = request.args.get('status','').lower()
        if requested_status:
            runs = [run for run in runs if run['status'].lower() == requested_status]
        return jsonify({'runs':runs,'total':len(runs)}),200

    # ── Stops ─────────────────────────────────────────────────────────────────

    @app.route('/api/driver/runs/<run_id>/stops', methods=['GET'])
    @require_auth
    def get_run_stops(run_id):
        """Get all delivery stops (orders) for the driver."""
        driver_id = request.driver_id

        driver_orders = data_manager.access.driver_run_orders(driver_id, run_id)

        if driver_orders.empty:
            return jsonify({'stops': [], 'total': 0}), 200

        # Map backend statuses to mobile app stop statuses (vectorized)
        status_map = {'in_transit': 'inProgress', 'delivered': 'delivered', 'failed': 'failed'}
        driver_orders = driver_orders.reset_index(drop=True)
        driver_orders['stop_status'] = driver_orders['status'].map(status_map).fillna('pending')

        stops_list = [
            {
                'id': row['order_id'],
                'sequenceNumber': seq,
                'status': row['stop_status'],
                'order': {
                    'id': row['order_id'],
                    'orderNumber': row['order_id'],
                    'customer': {
                        'id': f"C-{seq}",
                        'name': row.get('customer') or 'Customer',
                        'phone': row.get('phone') or '',
                        'email': row.get('email') or '',
                    },
                    'address': {
                        'street': ' '.join(filter(None, [row.get('address'),row.get('address2')])),
                        'suburb': row.get('suburb') or '',
                        'postcode': row.get('postcode') or '',
                        'state': row.get('state') or 'NSW',
                        'latitude': None,
                        'longitude': None,
                    },
                    'parcels': int(row.get('parcels') or 1),
                    'serviceLevel': row.get('service_level') or 'standard',
                    'specialInstructions': row.get('special_instructions') or '',
                    'createdAt': row.get('created_at') or _now().isoformat(),
                },
            }
            for seq, row in enumerate(driver_orders.to_dict('records'), start=1)
        ]

        return jsonify({'stops': stops_list, 'total': len(stops_list)}), 200

    # ── Stop update (status + optional media) ─────────────────────────────────

    @app.route('/api/driver/stops/<stop_id>/update', methods=['POST'])
    @require_auth
    def update_stop_status(stop_id):
        """
        Update the status and/or proof-of-delivery media for a stop.

        Both `status` and media fields are optional independently:
        - Status-only call: { "status": "delivered", "notes": "..." }
        - Media-only call:  { "photo": "<base64>", "signature": "<base64>" }
        - Combined call:    { "status": "delivered", "photo": "<base64>", ... }

        At least one of status or media must be present.
        """
        matches = data_manager.access.execute(
            'SELECT status FROM orders WHERE order_id=:id AND driver_id=:driver',
            {'id':stop_id,'driver':request.driver_id},True)
        if not matches:
            return jsonify({'error':'Stop not found'}),404
        order = matches[0]
        raw_data = request.get_json(force=True, silent=True)
        if not isinstance(raw_data, dict):
            # JSON parsing failed — log details for debugging
            content_len = request.content_length or 0
            content_type = request.content_type or 'unknown'
            logger.error(
                f"[stop] {stop_id} update — JSON parse failed. "
                f"content_type={content_type} content_length={content_len}"
            )
            return jsonify({
                'error': 'Invalid JSON body',
                'content_type': content_type,
                'content_length': content_len,
            }), 400

        data = raw_data

        new_status = data.get('status')
        failure_reason = data.get('failureReason')
        notes = data.get('notes', '')
        photo_b64 = data.get('photo')
        signature_b64 = data.get('signature')

        if any(value is not None and not isinstance(value, str)
               for value in (new_status, failure_reason, notes, photo_b64, signature_b64)):
            return jsonify({'error': 'Invalid delivery fields'}), 400
        if len(notes or '') > 4000 or len(failure_reason or '') > 500:
            return jsonify({'error': 'Delivery notes too long'}), 400
        has_status = bool(new_status)
        has_media = bool(photo_b64 or signature_b64)

        if not has_status and not has_media:
            logger.warning(
                f"[stop] {stop_id} update — 400: no status and no media. "
                f"Keys received: {list(data.keys())}"
            )
            return jsonify({'error': 'At least one of status or media must be provided'}), 400

        update_fields = {}

        if has_status:
            # Map mobile statuses to backend statuses
            status_map = {
                'pending': 'allocated',
                'inProgress': 'in_transit',
                'delivered': 'delivered',
                'failed': 'failed',
            }
            if new_status not in status_map:
                return jsonify({'error': 'Invalid delivery status'}), 400
            backend_status = status_map[new_status]
            current = order['status']
            if current in ('delivered','failed') and backend_status != current or (
                    current == 'in_transit' and backend_status == 'allocated'):
                return jsonify({'error': 'Delivery status has changed. Contact dispatch.'}), 409
            if backend_status == 'failed' and failure_reason:
                notes = f"Failure: {failure_reason}\n{notes or ''}".strip()
            if current != backend_status:
                update_fields['status'] = backend_status
            if notes:
                update_fields['delivery_notes'] = notes
            # Record delivery timestamp when marking as delivered (Sydney local time)
            if backend_status == 'delivered' and current != backend_status:
                from zoneinfo import ZoneInfo
                update_fields['delivered_at'] = _now().astimezone(ZoneInfo('Australia/Sydney')).replace(tzinfo=None).isoformat()

        if has_media:
            try:
                if photo_b64:
                    update_fields['proof_photo'] = validated_image(photo_b64)
                if signature_b64:
                    update_fields['proof_signature'] = validated_image(signature_b64)
            except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
                return jsonify({'error': 'Use valid JPEG or PNG images up to 4 MB each.'}), 400

        # For 'delivered' skip the auto-email here — the iOS app calls /notify
        # separately after uploading the proof photo so the photo appears in the
        # delivery confirmation email.  All other status changes (in_transit,
        # failed, allocated) auto-send the email from update_order.
        backend_status_value = update_fields.get('status', '')
        skip_email = (backend_status_value == 'delivered')

        try:
            if update_fields:
                data_manager.update_order(stop_id, skip_email=skip_email, expected_driver=request.driver_id,
                                          expected_status=order['status'], **update_fields)
        except DispatchConflict:
            return jsonify({'error':'Refresh this delivery before retrying.'}), 409
        except Exception as exc:
            logger.error('Stop update failed: %s',type(exc).__name__)
            return jsonify({'error': 'Failed to update stop'}), 500

        logger.info(
            f"[stop] {stop_id} updated — status={new_status or '(none)'} "
            f"photo={'yes' if photo_b64 else 'no'} sig={'yes' if signature_b64 else 'no'}"
        )

        return jsonify({
            'success': True,
            'message': f'Stop {stop_id} updated',
        }), 200

    # ── Profile ───────────────────────────────────────────────────────────────

    @app.route('/api/driver/profile', methods=['GET'])
    @require_auth
    def get_driver_profile():
        """Get the authenticated driver's profile information."""
        driver_id = request.driver_id

        matches = data_manager.access.execute(
            'SELECT * FROM drivers WHERE driver_id=:id', {'id': driver_id}, True)
        if not matches:
            return jsonify({'error':'Driver not found'}), 404
        driver = matches[0]
        from zoneinfo import ZoneInfo
        today = _now().astimezone(ZoneInfo("Australia/Sydney")).date().isoformat()
        stats = data_manager.access.execute("""SELECT
            COUNT(CASE WHEN status='delivered' THEN 1 END) AS delivered,
            COUNT(CASE WHEN status='failed' THEN 1 END) AS failed,
            COUNT(CASE WHEN status IN ('allocated','in_transit') THEN 1 END) AS active,
            COUNT(CASE WHEN status='delivered' AND substr(CAST(COALESCE(delivered_at,updated_at) AS TEXT),1,10)=:day THEN 1 END) AS today
            FROM orders WHERE driver_id=:id""", {'day':today,'id':driver_id}, True)[0]
        total_delivered = stats['delivered']
        deliveries_today = stats['today']
        driver['active_orders'] = stats['active']
        if total_delivered + stats['failed']:
            driver['success_rate'] = total_delivered / (total_delivered + stats['failed'])

        return jsonify({
            'driver': {
                'id': driver['driver_id'],
                'name': driver['name'],
                'phone': driver['phone'],
                'vehicleType': driver['vehicle_type'],
                'plateNumber': driver.get('plate', ''),
                'rating': float(driver.get('rating', 4.5)),
                'status': driver.get('status', 'offline'),
                'pendingStatus': driver.get('pending_status') or '',
                'currentZone': driver.get('current_zone', '')
            },
            'stats': {
                'deliveriesToday': deliveries_today,
                'totalDeliveries': total_delivered,
                'successRate': float(driver.get('success_rate', 0.95)),
                'activeOrders': int(driver.get('active_orders', 0))
            }
        }), 200

    # ── Explicit email trigger (called by iOS app after delivery) ─────────────

    @app.route('/api/driver/stops/<stop_id>/notify', methods=['POST'])
    @require_auth
    def notify_customer(stop_id):
        """
        Explicitly trigger a customer notification email for a stop.
        The iOS app calls this right after a successful status update so the
        email send is visible in logs and can be retried independently.

        Request body: { "status": "delivered" }  (optional — defaults to 'delivered')
        """
        rows = data_manager.access.execute(
            'SELECT * FROM orders WHERE order_id=:id AND driver_id=:driver',
            {'id':stop_id,'driver':request.driver_id},True)
        order = rows[0] if rows else None
        if order is None:
            return jsonify({'error': 'Stop not found'}), 404
        from utils.email_service import send_status_update, is_email_configured

        data = request.get_json() or {}
        new_status = data.get('status', 'delivered') if isinstance(data, dict) else None
        if new_status != 'delivered' or order['status'] != new_status:
            return jsonify({'error':'Only confirmed deliveries can be notified.'}), 409

        if not is_email_configured(data_manager):
            logger.warning(f"[email/notify] email not configured for stop {stop_id}")
            return jsonify({
                'success': False,
                'error': 'Email not configured on server',
            }), 200  # 200 so iOS doesn't show an error toast

        try:
            order_dict = dict(order)
            to_email = order_dict.get('email', '')
            if not to_email:
                logger.warning(f"[email/notify] no customer email for order {stop_id}")
                return jsonify({'success': False, 'error': 'No customer email'}), 200

            from data.outbox import enabled, enqueue
            if enabled(data_manager.store):
                with data_manager.store.engine.begin() as db:
                    enqueue(db, stop_id, 'delivered')
                return jsonify({'success': True, 'queued': True}), 200
            logger.info(f"[email/notify] sending '{new_status}' email for order {stop_id}")
            # Include the proof photo (if already uploaded) so it appears inline
            # in the delivery confirmation email.
            proof_photo = order_dict.get('proof_photo') or order_dict.get('photo')
            result = send_status_update(data_manager, order_dict, new_status, proof_photo=proof_photo)

            if result.get('success'):
                logger.info(f"[email/notify] sent for order {stop_id}")
                return jsonify({'success': True}), 200
            else:
                logger.warning(f"[email/notify] ❌ failed: {result.get('error')}")
                return jsonify({'success': False, 'error': 'Notification failed'}), 200

        except Exception as exc:
            logger.error(f"[email/notify] exception for {stop_id}: {exc}", exc_info=True)
            return jsonify({'success': False, 'error': 'Request failed'}), 500

    # ── Driver location ────────────────────────────────────────────────────────

    @app.route('/api/driver/location', methods=['POST'])
    @require_auth
    def update_driver_location():
        """
        Update driver's current location for real-time tracking.

        Request body:
        {
            "latitude": -33.8688,
            "longitude": 151.2093,
            "timestamp": "2024-01-01T12:00:00Z"
        }
        """
        driver_id = request.driver_id
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'error':'A JSON object is required'}),400

        latitude = data.get('latitude')
        longitude = data.get('longitude')
        timestamp = data.get('timestamp')

        if latitude is None or longitude is None:
            return jsonify({'error': 'Latitude and longitude are required'}), 400

        try:
            latitude, longitude = float(latitude), float(longitude)
            if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
                raise ValueError
            instant = datetime.fromisoformat(timestamp.replace('Z','+00:00')) if timestamp else _now()
            if instant.tzinfo:
                instant = instant.astimezone(timezone.utc).replace(tzinfo=None)
            timestamp = instant.isoformat()
        except (AttributeError, TypeError, OverflowError, ValueError):
            return jsonify({'error':'Invalid coordinates or timestamp'}),400

        data_manager.update_driver_location(
            driver_id=driver_id,
            latitude=latitude,
            longitude=longitude,
            timestamp=timestamp
        )

        return jsonify({
            'success': True,
            'message': 'Location updated'
        }), 200

    # ── Device Token (APNs Push Notifications) ────────────────────────────────

    @app.route('/api/driver/device-token', methods=['POST'])
    @require_auth
    def register_device_token():
        """
        Register or update the APNs device token for this driver.

        Request body:
        {
            "token": "<hex device token from Apple>"
        }
        """
        driver_id = request.driver_id
        data = request.get_json() or {}
        token = (data.get('token') or '').strip()

        if not token:
            return jsonify({'error': 'token is required'}), 400

        try:
            data_manager.store.save_driver_device_token(driver_id, token)
        except Exception as exc:
            logger.warning(f"[device-token] Failed to save for {driver_id}: {exc}")
            return jsonify({'success': False, 'error': 'Request failed'}), 500

        logger.info('Device registration updated')
        return jsonify({'success': True}), 200

    # ── Messages ──────────────────────────────────────────────────────────────

    @app.route('/api/driver/messages', methods=['GET'])
    @require_auth
    def get_driver_messages():
        """Get all messages for the authenticated driver (full conversation thread)."""
        driver_id = request.driver_id
        store = data_manager.store
        try:
            before = request.args.get('before', type=int)
            if 'before' in request.args and (not before or before<1 or before>2147483647):
                return jsonify({'error':'Invalid message cursor'}),400
            messages = store.get_messages_for_driver(driver_id, limit=200, before=before)
        except Exception as exc:
            logger.error(f"[messages] get failed for {driver_id}: {exc}", exc_info=True)
            return jsonify({'error': 'Failed to load messages'}), 500

        # Mark outbound messages as read (driver has fetched them)
        try:
            store.mark_messages_read(driver_id, [int(m['id']) for m in messages if m['direction']=='outbound' and not m['is_read']])
        except Exception:
            pass

        serialized = []
        for m in messages:
            serialized.append({
                'id': m.get('id'),
                'driverId': m.get('driver_id'),
                'body': m.get('body'),
                'direction': m.get('direction'),
                'sentAt': str(m.get('sent_at', '')),
                'isRead': bool(m.get('is_read', False)),
            })

        return jsonify({'messages': serialized, 'total': len(serialized)}), 200

    @app.route('/api/driver/messages', methods=['POST'])
    @require_auth
    def send_driver_message():
        """Send a message from the driver to admin (direction = 'inbound')."""
        driver_id = request.driver_id
        data = request.get_json(force=True, silent=True) or {}
        if not isinstance(data,dict) or not isinstance(data.get('body'),str) or len(data['body'])>4000:
            return jsonify({'error':'Send a text message up to 4000 characters.'}),400
        body = data['body'].strip()

        if not body:
            return jsonify({'error': 'Message body is required'}), 400

        # Get driver name for display in dashboard
        store = data_manager.store
        names = data_manager.access.execute('SELECT name FROM drivers WHERE driver_id=:id',{'id':driver_id}, True)
        if not names:
            return jsonify({'error':'Driver unavailable'}),404
        driver_name = names[0]['name']

        try:
            msg_id = store.save_message(
                driver_id=driver_id,
                driver_name=driver_name,
                body=body,
                direction='inbound',
            )
        except Exception as exc:
            logger.error(f"[messages] save failed for {driver_id}: {exc}", exc_info=True)
            return jsonify({'error': 'Failed to send message'}), 500

        logger.info(f"[messages] driver {driver_id} sent message id={msg_id}")
        return jsonify({'success': True, 'id': msg_id}), 200

    # ── Online / Offline status ────────────────────────────────────────────────

    @app.route('/api/driver/go-online', methods=['POST'])
    @require_auth
    def driver_go_online():
        """
        Driver accepts pre-shift declarations and goes online.
        Sets status = 'available' and clears any pending_status.
        """
        driver_id = request.driver_id
        try:
            data_manager.driver_go_online(driver_id)
        except Exception as exc:
            logger.error(f"[go-online] error for {driver_id}: {exc}", exc_info=True)
            return jsonify({'error': 'Failed to update status'}), 500

        logger.info(f"[go-online] driver {driver_id} is now online")
        return jsonify({'success': True, 'status': 'available'}), 200

    @app.route('/api/driver/request-offline', methods=['POST'])
    @require_auth
    def driver_request_offline():
        """
        Driver requests to go offline — requires admin approval.
        Sets pending_status = 'offline' while status remains 'available'.
        """
        driver_id = request.driver_id
        try:
            data_manager.request_driver_offline(driver_id)
        except Exception as exc:
            logger.error(f"[request-offline] error for {driver_id}: {exc}", exc_info=True)
            return jsonify({'error': 'Failed to update status'}), 500

        logger.info(f"[request-offline] driver {driver_id} requested offline (pending admin approval)")
        return jsonify({'success': True, 'status': 'pending_offline'}), 200

    # ── Logout ────────────────────────────────────────────────────────────────

    @app.route('/api/driver/logout', methods=['POST'])
    @require_auth
    def driver_logout():
        """Logout and invalidate the current token."""
        token = request.headers.get('Authorization', '').replace('Bearer ', '')
        _delete_token(token)
        return jsonify({'success': True, 'message': 'Logged out successfully'}), 200

    return app
