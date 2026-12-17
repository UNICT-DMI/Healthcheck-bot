from types import SimpleNamespace

import pytest
from pyrogram.errors import FloodWait, InternalServerError, PeerFlood, UsernameNotOccupied
from pytest_mock import MockerFixture

import src.telegram_checker as tg


class FakeApp:
    """Delivers each scheduled response after the given seconds of fake time"""

    def __init__(self, mocker: MockerFixture, responses: dict) -> None:
        self.now = 0
        self.responses = responses
        mocker.patch.object(tg, 'monotonic', lambda: self.now)
        mocker.patch.object(tg, 'sleep', self.sleep)

    async def send_message(self, chat_id: str, text: str) -> None:
        if isinstance(self.responses.get(chat_id), Exception):
            raise self.responses[chat_id]

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        for name, response in self.responses.items():
            if isinstance(response, tuple) and self.now - seconds < response[0] <= self.now:
                message = SimpleNamespace(from_user=SimpleNamespace(username=name), text=response[1])
                await tg.check_welcome(None, message)


def bot(username: str) -> dict:
    return {'username': username, 'command': '/start', 'expected_response': 'Hello'}


async def check(mocker: MockerFixture, responses: dict, bots: list, **settings) -> tuple[dict, int]:
    app = FakeApp(mocker, responses)
    mocker.patch.object(tg, 'config_map', {'bots_to_check': bots, **settings})
    return await tg.main(app), app.now


async def test_stops_waiting_when_every_bot_answered(mocker: MockerFixture) -> None:
    results, elapsed = await check(mocker, {'One': (1, 'Hello!'), 'Two': (3, 'Hello!')}, [bot('One'), bot('Two')])
    assert results == {'One': None, 'Two': None}
    assert elapsed == 3


async def test_bot_busy_with_a_long_job_is_up(mocker: MockerFixture) -> None:
    # On 2026-12-16 an epub conversion kept epub_to_pdf_bot busy for 248 seconds during the check
    results, _ = await check(mocker, {'Epub': (248, 'Hello!')}, [bot('Epub')])
    assert results == {'Epub': None}


async def test_silent_bot_is_down(mocker: MockerFixture) -> None:
    results, elapsed = await check(mocker, {'One': (1, 'Hello!')}, [bot('One'), bot('Dead')], bot_timeout=60)
    assert results == {'One': None, 'Dead': 'no response within 60 seconds'}
    assert elapsed == 60


async def test_wrong_response_is_reported_as_such(mocker: MockerFixture) -> None:
    results, _ = await check(mocker, {'One': (1, 'Error')}, [bot('One')])
    assert results == {'One': 'it answered, but without the expected response'}


async def test_username_case_is_ignored(mocker: MockerFixture) -> None:
    mocker.patch.object(tg, 'config_map', {'bots_to_check': [bot('MyBot')]})
    mocker.patch.dict(tg.waiting, {'MyBot': 'no response'}, clear=True)
    await tg.check_welcome(None, SimpleNamespace(from_user=SimpleNamespace(username='mybot'), text='Hello!'))
    assert tg.waiting == {}


async def test_errors_while_sending(mocker: MockerFixture) -> None:
    responses = {'Missing': UsernameNotOccupied(), 'Limited': FloodWait(60), 'Spam': PeerFlood(),
                 'Telegram': InternalServerError(), 'Offline': TimeoutError()}
    results, _ = await check(mocker, responses, [bot(name) for name in responses])
    assert results == {'Missing': 'the command could not be sent, UsernameNotOccupied'}


async def test_answer_received_before_a_sending_error(mocker: MockerFixture) -> None:
    async def send_message(chat_id: str, text: str) -> None:
        await tg.check_welcome(None, SimpleNamespace(from_user=SimpleNamespace(username=chat_id), text='Hello!'))
        raise TimeoutError()

    mocker.patch.object(tg, 'config_map', {'bots_to_check': [bot('One')]})
    assert await tg.main(SimpleNamespace(send_message=send_message)) == {'One': None}


async def test_same_bot_with_two_commands(mocker: MockerFixture) -> None:
    bots = [bot('One'), {'username': 'One', 'command': '/help', 'expected_response': 'Help'}]
    results, _ = await check(mocker, {'One': (1, 'Help!')}, bots)
    assert results == {'One': None}


async def test_same_bot_with_an_error_on_the_second_command(mocker: MockerFixture) -> None:
    mocker.patch.object(tg, 'config_map', {'bots_to_check': [bot('Dead'), bot('Dead')]})
    app = SimpleNamespace(send_message=mocker.AsyncMock(side_effect=[None, FloodWait(60)]))
    assert await tg.main(app) == {}


async def test_incomplete_bot_is_skipped(mocker: MockerFixture) -> None:
    results, _ = await check(mocker, {}, [{'command': '/start'}])
    assert results == {}


@pytest.mark.parametrize('config', [{}, {'bots_to_check': []}, {'bots_to_check': [bot('One')]}])
async def test_nothing_to_check_or_missing_credentials(mocker: MockerFixture, config: dict) -> None:
    mocker.patch.object(tg, 'exists', return_value=False)
    assert await tg.bot_checker(config) == {}
