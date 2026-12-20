"""Run as a separate process only after migrating and verifying mail configuration."""
import logging
import time
from data.data_manager import DataManager
from data.outbox import enabled, process_one
from utils.email_service import is_email_configured

if __name__ == '__main__':
    manager = DataManager()
    if not enabled(manager.store) or not is_email_configured(manager):
        raise RuntimeError('Configure PostgreSQL, transactional email and WAREX_EMAIL_QUEUE first.')
    while True:
        try:
            if not process_one(manager):
                time.sleep(5)
        except Exception as exc:
            logging.error('Email worker retry after %s', type(exc).__name__)
            time.sleep(10)
