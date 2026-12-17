#!/usr/bin/python3

from httpx import AsyncClient, HTTPError, TimeoutException, codes # Yes, we could use requests but httpx supports async tasks and HTTP/2!
from .state import load_state, save_state
from .telegram_checker import bot_checker
from asyncio import TimeoutError as AsyncTimeoutError, gather, run, sleep, to_thread, wait_for
import platform    # For getting the operating system name
import subprocess  # For executing a shell command
from typing import Any, Optional
from urllib import parse
from time import time
from json import load
import yaml

TELEGRAM_API = 'https://api.telegram.org'

#try to open settings.yaml otherwise use settings.yaml.dist as config file
try:
    with open('config/settings.yaml', 'r', encoding='utf-8') as yaml_config:
        config_map = yaml.load(yaml_config, Loader=yaml.SafeLoader)
except FileNotFoundError:
    with open('config/settings.yaml.dist', 'r', encoding='utf-8') as yaml_config:
        config_map = yaml.load(yaml_config, Loader=yaml.SafeLoader)

def get_token() -> str:
    return config_map['token']

def get_users() -> list[str]:
    return config_map['chat_ids']

def get_setting(name: str, default: Any) -> Any:
    value = config_map.get(name)
    return default if value is None else value


# The checks return the reason of the failure, or None when the service is up

async def check_get(url: str) -> Optional[str]:
    timeout = get_setting('http_timeout', 15)
    try:
        async with AsyncClient(http2=True, follow_redirects=True, timeout=timeout) as client:
            r = await wait_for(client.get(url), timeout)
    except (TimeoutException, AsyncTimeoutError):
        return f'no answer within {timeout} seconds'
    except Exception as e:
        return f'{type(e).__name__} {e}'.strip()

    return None if codes.is_success(r.status_code) else f'HTTP status {r.status_code}'


def check_ping(host: str) -> Optional[str]:
    param = '-n' if platform.system().lower() == 'windows' else '-c'
    command = ['ping', param, '1', host]

    try:
        return None if subprocess.call(command, timeout=10) == 0 else 'no answer to ping'
    except subprocess.TimeoutExpired:
        return 'no answer to ping within 10 seconds'


def obtain_hostname(url: str) -> str:
    url_obj = parse.urlparse(url)
    return url_obj.netloc.replace('www.', '')


async def check_service(url: str, method: str) -> Optional[str]:
    match method:
        case 'get':
            return await check_get(url)
        case 'ping':
            return await to_thread(check_ping, obtain_hostname(url))
        case _:
            raise ValueError(f'Unknown method {method} in urls.json')


async def is_online() -> bool:
    try:
        async with AsyncClient(timeout=10) as client:
            await client.get(TELEGRAM_API)
        return True
    except HTTPError as e:
        print(f'Telegram cannot be reached: {type(e).__name__}')
        return False


async def check_services(services: list[tuple[str, str]]) -> dict:
    """Checks every (url, method), and checks again the ones that fail before giving them as down"""
    results = {}
    pending = services

    for attempt in range(max(1, get_setting('check_attempts', 3))):
        if attempt > 0:
            await sleep(get_setting('retry_delay', 20))

        reasons = await gather(*(check_service(*service) for service in pending))
        results.update(zip(pending, reasons))

        for (url, method), reason in zip(pending, reasons):
            if reason is None:
                print(f'✅ Execution of {method} with address {url} succeeded')
            else:
                print(f'❌ Execution of {method} with address {url} failed: {reason}')

        pending = [service for service in pending if results[service] is not None]
        if not pending:
            break

    return results


async def make_request_to_telegram(message: str, chat_id: str) -> dict:
    url = f'{TELEGRAM_API}/bot{get_token()}/sendMessage'

    async with AsyncClient(http2=True) as client:
        res = await client.post(url, json={'chat_id': chat_id, 'text': message})
        return res.json()


async def send_message(message: str, chat_id: str) -> bool:
    for attempt in range(3):
        if attempt > 0:
            await sleep(wait)

        wait = 5
        try:
            tg_res = await make_request_to_telegram(message, chat_id)
        except (HTTPError, ValueError) as e:
            print(f'Could not send the message to {chat_id}: {type(e).__name__}')
            continue

        if tg_res['ok']:
            print(f'Message sent successfully to {chat_id}')
            return True

        print(f'Telegram refused the message to {chat_id}: {tg_res.get("description")}')
        if tg_res.get('error_code') == 429:
            wait = min(tg_res.get('parameters', {}).get('retry_after', 30), 60)
        elif tg_res.get('error_code', 0) < 500:
            return False

    return False


async def notify_users(message: str) -> bool:
    """Returns whether the message reached at least one user"""
    return any([await send_message(message, chat_id) for chat_id in get_users()])


def format_duration(seconds: float) -> str:
    minutes = max(1, round(seconds / 60))
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    parts = [f'{value}{unit}' for value, unit in ((days, 'd'), (hours, 'h'), (minutes, 'm')) if value]
    return ' '.join(parts)


async def handle_results(results: dict, known_services: list[tuple[str, str]], checked_at: float) -> None:
    """Sends a message for every service that went down or came back since the previous run"""
    if any(results.values()) and not await is_online():
        print('This machine is offline, the failed checks are ignored')
        results = {service: reason for service, reason in results.items() if reason is None}

    # Loaded only now because another run can have changed it during the checks, which last minutes
    state_file = get_setting('state_file', 'data/state.json')
    # A service removed from the settings must not be announced as back if it is added again later
    known_keys = {f'{method} {service}' for service, method in known_services}
    state = {key: outage for key, outage in load_state(state_file).items() if key in known_keys}

    for (service, method), reason in results.items():
        key = f'{method} {service}'
        outage = state.get(key)

        if reason is not None:
            if outage is None:
                outage = state[key] = {'since': checked_at, 'notified': False}
            if not outage['notified']:
                outage['notified'] = await notify_users(
                    f'⚠️ The service {service} contacted via {method} results offline!\nReason: {reason}')
        elif outage is not None:
            duration = format_duration(time() - outage['since'])
            if not outage['notified'] or await notify_users(
                    f'✅ The service {service} contacted via {method} is back online after {duration}'):
                del state[key]

        save_state(state_file, state)


async def run_checks() -> None:
    with open('src/urls.json', 'r') as f:
        urls_list = load(f)

    services = [(url, method) for method, urls in urls_list.items() for url in urls]
    bots = [(f'@{bot["username"]}', 'Telegram') for bot in config_map.get('bots_to_check') or [] if 'username' in bot]

    checked_at = time()
    await handle_results(await check_services(services), services + bots, checked_at)

    checked_at = time()
    bot_results = await bot_checker(config_map)
    await handle_results({(f'@{name}', 'Telegram'): reason for name, reason in bot_results.items()}, services + bots, checked_at)


def main() -> None:
    run(run_checks())


def init() -> None:
    if __name__ == '__main__':
        main() 


init()
