"""Disposable offline UI acceptance fixture; never opens a broker session."""
from pathlib import Path
from tempfile import TemporaryDirectory
import argparse
import math
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))

import shioaji
import uvicorn
from fastapi.staticfiles import StaticFiles
import dashboard
from mock_runtime import MockRuntime
from mock_config import MockConfig
from config_io import dumps_config


def forbidden(*args,**kwargs):
    raise RuntimeError('Offline preview: live broker construction is forbidden')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port',type=int,default=8787)
    parser.add_argument('--core-peak-points',type=float,default=0,
                        help='Optional synthetic favorable tick move for core Fibonacci UI acceptance')
    args=parser.parse_args()
    if not math.isfinite(args.core_peak_points) or args.core_peak_points < 0:
        parser.error('--core-peak-points must be finite and nonnegative')
    shioaji.Shioaji=forbidden
    with TemporaryDirectory(prefix='shioaji-core-preview-') as folder:
        folder=Path(folder)
        settings=folder/'trading.ini'
        settings.write_text(dumps_config({'auto_entry_enabled':True,'auto_exit_enabled':False,
            'core_position':{'profit_lock_trigger_points':1000,'profit_lock_giveback_ratio':.5}}),encoding='utf-8')
        runtime=MockRuntime(folder/'preview.db',settings_path=settings,config=MockConfig())
        service=runtime.service
        st=service.positions.supertrend(runtime.broker.contract.code)
        action='Buy' if st['direction']==1 else 'Sell'
        for role in ('core','swing'):
            service.place_order(dict(contract_code=runtime.broker.contract.symbol,action=action,quantity=1,
                price=0,price_type='MKT',order_type='IOC',simulation=True,confirmed=True,position_role=role))
            runtime.sync()
        if args.core_peak_points:
            core=service.positions.cores()[0]
            direction=1 if core['action']=='Buy' else -1
            extreme=core['avg_fill_price']+direction*args.core_peak_points
            if extreme <= 0:
                parser.error('synthetic extreme must be positive')
            runtime.broker.publish(extreme)
            runtime.sync()
            # Pull back from the high-water mark; reference levels must remain.
            runtime.broker.publish(core['avg_fill_price']+direction*args.core_peak_points*.8)
            runtime.sync()
        dashboard.CONFIG.update(db_path=runtime.db_path,control_db_path=runtime.db_path,code='TMFR1',mode='mock')
        dashboard.app.state.mock_runtime=runtime
        dashboard.app.mount('/static',StaticFiles(directory=str(dashboard.WEB_DIR)),name='core-preview-static')
        server=uvicorn.Server(uvicorn.Config(dashboard.app,host='127.0.0.1',port=args.port,log_level='warning'))
        @dashboard.app.post('/__preview_shutdown')
        def shutdown_preview():
            server.should_exit=True
            return {'mode':'mock','stopping':True}
        print(f'Offline paused core/wave fixture: http://127.0.0.1:{args.port}/',flush=True)
        try:
            server.run()
        finally:
            runtime.close()


if __name__=='__main__':
    main()
