import asyncio
import json
from types import SimpleNamespace

import pytest
from httpx import ConnectError
from pytest_mock import MockerFixture

import src.main as main

REAL_SLEEP = asyncio.sleep


class FakeServer:
    """Answers every request with the next status, and keeps repeating the last one.
    A status of None means that the request is left without an answer"""

    def __init__(self, *statuses) -> None:
        self.statuses = list(statuses)
        self.requests = 0

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b'\r\n\r\n')
        self.requests += 1
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if status is None:
            await REAL_SLEEP(1)
        else:
            writer.write(f'HTTP/1.1 {status} X\r\nContent-Length: 0\r\nConnection: close\r\n\r\n'.encode())
            await writer.drain()
        writer.close()

    async def start(self) -> str:
        self.server = await asyncio.start_server(self.handle, '127.0.0.1', 0)
        return f'http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}/'


@pytest.fixture
def env(mocker: MockerFixture, tmp_path) -> SimpleNamespace:
    """The whole run, with Telegram replaced by a list of messages"""
    fake = SimpleNamespace(messages=[], sleeps=[], online=True, bots={}, config={
        'token': 'fake',
        'chat_ids': ['1', '2'],
        'http_timeout': 0.2,
        'state_file': str(tmp_path / 'data' / 'state.json'),
    }, state_file=tmp_path / 'data' / 'state.json')

    async def request(message: str, chat_id: str) -> dict:
        if not fake.online:
            raise ConnectError('offline')
        fake.messages.append((chat_id, message))
        return {'ok': True}

    async def sleep(seconds: float) -> None:
        fake.sleeps.append(seconds)

    async def is_online() -> bool:
        return fake.online

    async def bot_checker(_: dict) -> dict:
        return fake.bots

    async def run(*urls: str) -> list:
        fake.messages.clear()
        mocker.patch.object(main, 'load', return_value={'get': list(urls)})
        await main.run_checks()
        return [message for chat_id, message in fake.messages if chat_id == '1']

    mocker.patch.object(main, 'config_map', fake.config)
    mocker.patch.object(main, 'make_request_to_telegram', request)
    mocker.patch.object(main, 'sleep', sleep)
    mocker.patch.object(main, 'is_online', is_online)
    mocker.patch.object(main, 'bot_checker', bot_checker)
    fake.run = run
    return fake


@pytest.mark.parametrize('statuses', [(502, 200), (502, 502, 200), (None, 200)])
async def test_short_failure_sends_nothing(env: SimpleNamespace, statuses: tuple) -> None:
    server = FakeServer(*statuses)
    assert await env.run(await server.start()) == []
    assert server.requests == len(statuses)


@pytest.mark.parametrize('status, reason', [(502, 'HTTP status 502'), (None, 'no answer within 0.2 seconds')])
async def test_lasting_failure_is_reported_with_the_reason(env: SimpleNamespace, status, reason: str) -> None:
    server = FakeServer(status)
    url = await server.start()
    assert await env.run(url) == [f'⚠️ The service {url} contacted via get results offline!\nReason: {reason}']
    assert server.requests == 3
    assert env.sleeps == [20, 20]


async def test_refused_connection_is_reported(env: SimpleNamespace) -> None:
    [message] = await env.run('http://127.0.0.1:1/')
    assert 'Reason: ConnectError' in message


async def test_every_outage_reaches_every_user(env: SimpleNamespace) -> None:
    urls = [await FakeServer(502).start() for _ in range(3)]
    env.bots = {'Dead': 'no response within 300 seconds'}
    assert len(await env.run(*urls)) == 4
    assert len(env.messages) == 8


async def test_one_message_down_and_one_back(env: SimpleNamespace) -> None:
    server = FakeServer(502)
    url = await server.start()
    assert len(await env.run(url)) == 1
    assert await env.run(url) == []

    state = json.loads(env.state_file.read_text())
    state[f'get {url}']['since'] -= 2 * 3600
    env.state_file.write_text(json.dumps(state))

    server.statuses = [200]
    assert await env.run(url) == [f'✅ The service {url} contacted via get is back online after 2h']
    assert await env.run(url) == []


async def test_outage_saved_by_an_overlapping_run_is_not_repeated(env: SimpleNamespace, mocker: MockerFixture) -> None:
    env.config['bots_to_check'] = [{'username': 'Dead'}]
    env.bots = {'Dead': 'no response within 300 seconds'}
    first_bot_checker = main.bot_checker

    async def slow_bot_checker(config: dict) -> dict:
        mocker.patch.object(main, 'bot_checker', first_bot_checker)
        await main.run_checks()
        return env.bots

    mocker.patch.object(main, 'bot_checker', slow_bot_checker)
    assert len(await env.run()) == 1


async def test_offline_machine_blames_nobody(env: SimpleNamespace) -> None:
    url = await FakeServer(502).start()
    env.online = False
    assert await env.run(url) == []
    assert json.loads(env.state_file.read_text() if env.state_file.exists() else '{}') == {}

    env.online = True
    assert len(await env.run(url)) == 1


async def test_undelivered_message_is_sent_by_the_next_run(env: SimpleNamespace, mocker: MockerFixture) -> None:
    url = await FakeServer(502).start()
    delivered = main.make_request_to_telegram
    mocker.patch.object(main, 'make_request_to_telegram', side_effect=ConnectError('broken'))
    assert await env.run(url) == []

    mocker.patch.object(main, 'make_request_to_telegram', delivered)
    assert len(await env.run(url)) == 1


async def test_removed_service_is_forgotten(env: SimpleNamespace) -> None:
    server = FakeServer(502)
    url = await server.start()
    await env.run(url)
    await env.run(await FakeServer(200).start())
    server.statuses = [200]
    assert await env.run(url) == []


@pytest.mark.parametrize('content', ['', '{"get', '[]'])
async def test_broken_state_file_is_ignored(env: SimpleNamespace, content: str) -> None:
    env.state_file.parent.mkdir()
    env.state_file.write_text(content)
    assert len(await env.run(await FakeServer(502).start())) == 1


async def test_unwritable_state_file_does_not_stop_the_run(env: SimpleNamespace, tmp_path) -> None:
    (tmp_path / 'file').write_text('')
    env.config['state_file'] = str(tmp_path / 'file' / 'state.json')
    assert len(await env.run(await FakeServer(502).start())) == 1


@pytest.mark.parametrize('answers, delivered, waits', [
    ([{'ok': False, 'error_code': 429, 'parameters': {'retry_after': 7}}, {'ok': True}], True, [7]),
    ([{'ok': False, 'error_code': 403, 'description': 'blocked'}], False, []),
    ([{'ok': False, 'error_code': 502}] * 3, False, [5, 5]),
])
async def test_send_message(env: SimpleNamespace, mocker: MockerFixture, answers, delivered, waits) -> None:
    mocker.patch.object(main, 'make_request_to_telegram', side_effect=answers)
    assert await main.send_message('A message', '1') is delivered
    assert env.sleeps == waits


async def test_is_online(mocker: MockerFixture) -> None:
    mocker.patch.object(main, 'TELEGRAM_API', await FakeServer(404).start())
    assert await main.is_online()
    mocker.patch.object(main, 'TELEGRAM_API', 'http://127.0.0.1:1/')
    assert not await main.is_online()


async def test_ping_without_an_answer(mocker: MockerFixture) -> None:
    mocker.patch.object(main.subprocess, 'call', side_effect=main.subprocess.TimeoutExpired('ping', 10))
    assert await main.check_service('http://example.com', 'ping') == 'no answer to ping within 10 seconds'


async def test_unknown_method() -> None:
    with pytest.raises(ValueError):
        await main.check_service('http://example.com', 'post')
