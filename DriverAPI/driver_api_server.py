"""
Standalone Flask API server for the Sydney Metro Courier driver mobile app.
This runs separately from the Streamlit dashboard.

Usage:
    python driver_api_server.py

The API will be available at http://localhost:5000/api/driver/...
"""

import logging
import os
import sys

print("=" * 60, file=sys.stderr)
print("BUILD VERSION: 2026-03-16-v3", file=sys.stderr)
print("=" * 60, file=sys.stderr)

from flask import Flask
from flask_cors import CORS
from data.data_manager import DataManager
from api.driver_api import create_driver_api
from api.external_api import create_external_api

# Configure logging so every [email] line appears in stdout / Railway logs
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

# Initialize Flask app
app = Flask(__name__)

# Allow large request bodies (driver photo uploads can be several MB as base64)
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB

# Enable CORS for mobile app access
CORS(app, resources={
    r"/api/driver/*": {
        "origins": "*",
        "methods": ["GET", "POST", "PUT", "DELETE"],
        "allow_headers": ["Content-Type", "Authorization"],
    },
    r"/api/v1/*": {
        "origins": "*",
        "methods": ["GET", "POST"],
        "allow_headers": ["Content-Type", "X-API-Key"],
    },
})

# Initialize data manager
data_manager = DataManager()

# Register driver API routes
create_driver_api(app, data_manager)

# Register external partner API routes
from api.carrier_live import configure_live
if not configure_live(app, data_manager.store, os.environ):
    create_external_api(app, data_manager)

# Dormant unless separately enabled; does not create tables or operational orders.
from integrations.carrier_setup import configure_carrier_uat
configure_carrier_uat(app, data_manager.store, os.environ)

from integrations.starshipit_worker import start_worker
start_worker()

# Log driver timings without credentials, customer data or individual stop IDs.
from flask import g, request
from time import monotonic


@app.before_request
def start_driver_timer():
    if request.path.startswith('/api/driver/'):
        g.driver_started = monotonic()


@app.after_request
def log_driver_timing(response):
    if hasattr(g, 'driver_started'):
        logging.info('driver_route=%s status=%d elapsed_ms=%.1f',
                     request.url_rule.rule if request.url_rule else 'unknown',
                     response.status_code,(monotonic()-g.driver_started)*1000)
        response.headers['Cache-Control'] = 'no-store'
    return response


@app.get('/ready')
def readiness():
    try:
        from sqlalchemy import text
        with data_manager.store.engine.connect() as db:
            db.execute(text("""SELECT o.order_id,o.proof_photo,o.pickup_address,
                ro.stop_sequence,r.status,d.phone,c.password_hash
                FROM orders o, run_orders ro, runs r, drivers d, driver_credentials c LIMIT 0"""))
            if os.getenv('WAREX_EMAIL_QUEUE') == '1':
                db.execute(text('SELECT event_id FROM customer_email_jobs LIMIT 0'))
        return {'ready':True},200
    except Exception:
        return {'ready':False},503


# Health check endpoint
@app.route('/health', methods=['GET'])
def health_check():
    try:
        store = data_manager.store
        if hasattr(store, 'engine'):
            from sqlalchemy import text
            with store.engine.connect() as connection:
                connection.execute(text('SELECT 1'))
        else:
            store.conn.execute('SELECT 1')
    except Exception:
        return {'status': 'unhealthy', 'service': 'Warex Driver API'}, 503
    return {'status': 'healthy', 'service': 'Warex Driver API'}, 200

# API documentation endpoint
@app.route('/api/driver/docs', methods=['GET'])
def api_docs():
    """Simple API documentation."""
    return {
        'service': 'Warex Logistics Driver API',
        'version': '1.0.0',
        'endpoints': {
            'POST /api/driver/login': {
                'description': 'Authenticate driver using phone and dispatch-issued password',
                'body': {'phone': '0412345678', 'password': '<password>'},
                'response': {'token': '...', 'driver': {}}
            },
            'GET /api/driver/runs': {
                'description': 'Get all runs assigned to driver',
                'headers': {'Authorization': 'Bearer <token>'},
                'response': {'runs': [], 'total': 0}
            },
            'GET /api/driver/runs/<run_id>/stops': {
                'description': 'Get all stops for a specific run',
                'headers': {'Authorization': 'Bearer <token>'},
                'response': {'stops': [], 'total': 0}
            },
            'POST /api/driver/stops/<stop_id>/update': {
                'description': 'Update stop status',
                'headers': {'Authorization': 'Bearer <token>'},
                'body': {'status': 'delivered', 'notes': '...'},
                'response': {'success': True}
            },
            'GET /api/driver/profile': {
                'description': 'Get driver profile and stats',
                'headers': {'Authorization': 'Bearer <token>'},
                'response': {'driver': {}, 'stats': {}}
            },
            'POST /api/driver/logout': {
                'description': 'Logout and invalidate token',
                'headers': {'Authorization': 'Bearer <token>'},
                'response': {'success': True}
            }
        }
    }, 200


if __name__ == '__main__':
    # Railway provides PORT environment variable
    port = int(os.environ.get('PORT', os.environ.get('API_PORT', 5000)))
    host = os.environ.get('API_HOST', '0.0.0.0')

    # Detect if running on Railway
    is_production = os.environ.get('RAILWAY_ENVIRONMENT') is not None

    print("=" * 60)
    print("🚚 Sydney Metro Courier - Driver API Server")
    print("=" * 60)
    print(f"\n✅ Server starting on http://{host}:{port}")

    if is_production:
        print(f"🌐 Production mode - Railway deployment")
    else:
        print(f"📱 Mobile app can connect to: http://localhost:{port}/api/driver/...")
        print(f"📚 API docs available at: http://localhost:{port}/api/driver/docs")
        print(f"💚 Health check at: http://localhost:{port}/health")

    print("\n" + "=" * 60)
    print("\nPress CTRL+C to stop the server\n")

    # Run Flask app
    app.run(
        host=host,
        port=port,
        debug=not is_production,  # Disable debug in production
        use_reloader=not is_production  # Disable reloader in production
    )
