"""Run from the repository root with PostgreSQL binaries on PATH. No Railway access."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

BASE = '11a44978650b51bf1f601d41926b8da09f29c21c'
ROOT = Path(__file__).resolve().parents[1]


def main():
    os.chdir(ROOT)
    subprocess.run(['git','diff','--exit-code',BASE,'--','DriverAPI/api/carrier_live.py',
                    'DriverAPI/api/carrier_preview.py','DriverAPI/integrations/carrier*',
                    'DriverAPI/integrations/draft_rates.py','DriverAPI/resources'],check=True)
    with tempfile.TemporaryDirectory(prefix='dispatch-',dir='/tmp') as folder:
        env = {key: os.environ[key] for key in ('HOME','PATH','PYTHONPATH','LANG') if key in os.environ}
        env.update(PYTHONDONTWRITEBYTECODE='1', PYTHON_DOTENV_DISABLED='1',
                   WAREX_TEST_PG=f'postgresql://localhost/postgres?host={folder}')
        def run(*args):
            subprocess.run(args,env=env,check=True)
        data = str(Path(folder)/'pg')
        run('initdb','-D',data,'--auth-local=peer','--auth-host=reject','--encoding=UTF8','--locale=C')
        # Private 0700 socket only. Map this OS user to the restricted test role.
        import getpass
        ident = Path(data)/'pg_ident.conf'
        ident.write_text(f'ui "{getpass.getuser()}" warex_ui\n')
        hba = Path(data)/'pg_hba.conf'
        hba.write_text('local postgres warex_ui peer map=ui\n'+hba.read_text())
        run('pg_ctl','-D',data,'-l',folder+'/postgres.log','-o',f"-h '' -k {folder} -c unix_socket_permissions=0700",'-w','start')
        try:
            run(sys.executable,'-m','unittest','discover','-s','tests')
            run(sys.executable,'-m','unittest','discover','-s','WebPlatform','-p','test_[ad]*.py')
            run(sys.executable,'tools/dashboard_smoke.py')
        finally:
            run('pg_ctl','-D',data,'-w','stop')


if __name__ == '__main__':
    main()
