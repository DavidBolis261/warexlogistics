"""Explicit PostgreSQL pre-deploy step for the two Warex services."""
import os
from sqlalchemy import text


def migrate():
    if not os.getenv('DATABASE_URL'):
        raise RuntimeError('Set DATABASE_URL to the target PostgreSQL database.')
    os.environ.pop('WAREX_SCHEMA_MANAGED', None)
    from data.data_manager import DataManager
    from data.recovery import ensure_table
    from integrations.starshipit import StarshipitSync
    dm = DataManager()
    from data.outbox import migrate as migrate_mail
    migrate_mail(dm.store.engine)
    ensure_table(dm)
    StarshipitSync(dm)
    with dm.store.engine.connect().execution_options(isolation_level='AUTOCOMMIT') as db:
        for definition in (
            'idx_orders_tracking ON orders(tracking_number)',
            'idx_run_orders_order ON run_orders(order_id)',
            'idx_driver_phone ON drivers(phone)',
            'idx_messages_thread ON messages(driver_id,sent_at DESC,id DESC)',
            'idx_loc_history_driver_date ON driver_location_history(driver_id,recorded_at DESC)',
            'idx_driver_tokens_driver_id ON driver_tokens(driver_id)',
        ):
            db.execute(text('CREATE INDEX CONCURRENTLY IF NOT EXISTS ' + definition))
            name = definition.split(' ')[0]
            if not db.scalar(text("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)"),
                             {'name':name}):
                raise RuntimeError(f'Check incomplete index {name} before retrying.')


if __name__ == '__main__':
    migrate()
