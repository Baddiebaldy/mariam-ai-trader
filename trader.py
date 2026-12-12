#!/usr/bin/env python3
"""Paper-only educational trading automation; standard library, Python 3.10+."""
import argparse
import datetime as dt
import json
import logging
import os
import time
from decimal import Decimal
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

PAPER = 'https://paper-api.alpaca.markets'
DATA = 'https://data.alpaca.markets'
SYMBOL = 'SPY'
ORDER_DOLLARS = Decimal('50')
NY = ZoneInfo('America/New_York')
LOG = logging.getLogger('paper-trader')


def signal(closes):
    if len(closes) < 20:
        raise ValueError('Need at least 20 completed daily bars')
    fast = sum(closes[-5:]) / 5
    slow = sum(closes[-20:]) / 20
    return ('BUY' if fast > slow else 'SELL' if fast < slow else 'HOLD'), fast, slow


def api(base, path, *, query=None, body=None, missing_ok=False):
    if base not in (PAPER, DATA):
        raise ValueError('Unexpected API endpoint')
    if body is not None and (base != PAPER or path != '/v2/orders'):
        raise ValueError('Only paper orders may be submitted')
    key = os.environ.get('APCA_API_KEY_ID')
    secret = os.environ.get('APCA_API_SECRET_KEY')
    if not key or not secret:
        raise RuntimeError('Set your PAPER API key and secret as environment variables.')
    url = base + path + ('?' + urlencode(query) if query else '')
    headers = {'APCA-API-KEY-ID': key, 'APCA-API-SECRET-KEY': secret,
               'Accept': 'application/json', 'Content-Type': 'application/json'}
    req = Request(url, data=json.dumps(body).encode() if body is not None else None,
                  headers=headers, method='POST' if body is not None else 'GET')
    try:
        with urlopen(req, timeout=20) as res:
            return json.load(res)
    except HTTPError as exc:
        if exc.code == 404 and missing_ok:
            return None
        # Avoid printing credentials, headers, or complete request contents.
        raise RuntimeError(f'API HTTP {exc.code} on {path}') from None


def run_once():
    clock = api(PAPER, '/v2/clock')
    if not clock['is_open']:
        LOG.info('Regular market closed; no order.')
        return
    now = dt.datetime.fromisoformat(clock['timestamp'].replace('Z', '+00:00')).astimezone(NY)
    # Trade only 10:00–15:00 New York time, and only when broker clock is open.
    if not (dt.time(10) <= now.time() < dt.time(15)):
        LOG.info('Outside strategy trading window; no order.')
        return
    account = api(PAPER, '/v2/account')
    if account.get('trading_blocked') or account.get('account_blocked') or account.get('status') != 'ACTIVE':
        LOG.warning('Account unavailable for trading; no order.')
        return
    start = (now.date() - dt.timedelta(days=70)).isoformat()
    result = api(DATA, f'/v2/stocks/{SYMBOL}/bars', query={
        'timeframe': '1Day', 'start': start, 'end': now.isoformat(),
        'limit': 1000, 'adjustment': 'all', 'feed': 'iex', 'sort': 'asc'})
    if result.get('next_page_token'):
        raise RuntimeError('Unexpected paginated bars; refusing to trade.')
    bars = []
    for bar in result.get('bars') or []:
        day = dt.datetime.fromisoformat(bar['t'].replace('Z', '+00:00')).astimezone(NY).date()
        if day < now.date():
            bars.append((day, float(bar['c'])))
    bars.sort()
    if not bars or (now.date() - bars[-1][0]).days > 4:
        LOG.warning('Missing or stale price history; no order.')
        return
    decision, fast, slow = signal([b[1] for b in bars])
    LOG.info('%s signal=%s 5-day=%.2f 20-day=%.2f; last bar=%s', SYMBOL, decision, fast, slow, bars[-1][0])
    order_id = f'mariam-paper-{SYMBOL}-{now.date().isoformat()}'
    if api(PAPER, '/v2/orders:by_client_order_id', query={'client_order_id': order_id}, missing_ok=True):
        LOG.info('Already submitted an order today; no new order.')
        return
    orders = api(PAPER, '/v2/orders', query={'status': 'open', 'symbols': SYMBOL, 'limit': 100})
    if orders:
        LOG.info('Open order exists; no new order.')
        return
    position = api(PAPER, f'/v2/positions/{SYMBOL}', missing_ok=True)
    if position and (position.get('side') != 'long' or Decimal(position['qty']) <= 0):
        LOG.warning('Unexpected position; no order.')
        return
    body = {'symbol': SYMBOL, 'type': 'market', 'time_in_force': 'day', 'client_order_id': order_id}
    if decision == 'BUY' and position is None:
        if Decimal(account['cash']) < ORDER_DOLLARS or Decimal(account['buying_power']) < ORDER_DOLLARS:
            LOG.info('Insufficient simulated cash; no order.')
            return
        asset = api(PAPER, f'/v2/assets/{SYMBOL}')
        if not asset.get('tradable') or not asset.get('fractionable'):
            LOG.warning('Symbol not available for fractional paper trading; no order.')
            return
        body.update(side='buy', notional=str(ORDER_DOLLARS))
    elif decision == 'SELL' and position:
        body.update(side='sell', qty=str(position['qty']))
    else:
        LOG.info('No change to position.')
        return
    order = api(PAPER, '/v2/orders', body=body)
    LOG.info('Paper order submitted: %s %s; status=%s; order ID=%s', body['side'], SYMBOL, order.get('status'), order.get('id'))


def self_test():
    assert signal(list(range(1, 21)))[0] == 'BUY'
    assert signal(list(range(20, 0, -1)))[0] == 'SELL'
    assert signal([100] * 20)[0] == 'HOLD'
    try:
        signal([1] * 19)
    except ValueError:
        pass
    else:
        raise AssertionError('Insufficient-data check failed')
    assert PAPER == 'https://paper-api.alpaca.markets'
    print('Offline signal tests passed. No account accessed and no orders sent.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--self-test', action='store_true')
    group.add_argument('--once', action='store_true')
    group.add_argument('--check', action='store_true')
    group.add_argument('--run', action='store_true')
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s',
                        handlers=[logging.StreamHandler(), logging.FileHandler('paper_trader.log')])
    if not os.environ.get('APCA_API_KEY_ID') or not os.environ.get('APCA_API_SECRET_KEY'):
        parser.error('Set PAPER account API credentials first. See README.')
    if args.check:
        account = api(PAPER, '/v2/account')
        print('Paper account connection successful. Status:', account.get('status', 'unknown'))
        return
    while True:
        try:
            run_once()
        except Exception as exc:
            LOG.error('Cycle failed; no further action this cycle: %s', exc)
            if args.once:
                raise SystemExit(1) from None
        if args.once:
            break
        time.sleep(900)


if __name__ == '__main__':
    main()
