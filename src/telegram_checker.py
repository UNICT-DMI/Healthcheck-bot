from asyncio import TimeoutError as AsyncTimeoutError, sleep
from os.path import exists
from time import monotonic
from typing import Optional

from pyrogram import Client, filters
from pyrogram.errors import FloodWait, InternalServerError, PeerFlood, RPCError, ServiceUnavailable
from pyrogram.handlers import MessageHandler
from pyrogram.types import Message

# A bot that handles one update at a time answers only after the work it is already doing,
# epub_to_pdf_bot for example needs up to 4 minutes for a conversion
DEFAULT_BOT_TIMEOUT = 300

config_map = {}
# Problems of our account, of Telegram or of the connection, they say nothing about the bot
NOT_BOT_ERRORS = (FloodWait, PeerFlood, InternalServerError, ServiceUnavailable, OSError, AsyncTimeoutError)

# Reason of the failure for every bot that has not given the expected response yet
waiting = {}

async def check_welcome(_: Client, message: Message) -> None:
    username = (message.from_user.username or '').lower()

    for name in [name for name in waiting if name.lower() == username]:
        expected_responses = [bot['expected_response'] for bot in config_map['bots_to_check']
                              if bot.get('username') == name and 'expected_response' in bot]
        if any(expected in message.text for expected in expected_responses):
            del waiting[name]
        else:
            waiting[name] = 'it answered, but without the expected response'


async def bot_checker(config: dict) -> dict[str, Optional[str]]:
    """Returns the reason of the failure for every checked bot, or None when the bot is up"""
    global config_map
    config_map = config

    # No bots to check
    if 'bots_to_check' not in config_map or not config_map['bots_to_check']:
        return {}

    app = Client('healthcheck_user_client')
    app.add_handler(MessageHandler(check_welcome, filters.text & filters.bot))

    # Checking if already exists a session
    if not exists('healthcheck_user_client.session'):
        # We need to check that all the needed parameters are available
        for key in ['api_id', 'api_hash']:
            if key not in config_map:
                print(f'Missing required parameter: {key}')
                return {}
        
        app.api_id=config_map['api_id']
        app.api_hash=config_map['api_hash']

        print('Starting login, after the client is connected you can exit with CTRL+C')
    
    async with app:
        return await main(app)


async def main(app: Client) -> dict[str, Optional[str]]:
    timeout = config_map.get('bot_timeout') or DEFAULT_BOT_TIMEOUT
    results = {}
    waiting.clear()

    for bot in config_map['bots_to_check']:
        if not all(key in bot for key in ['username', 'command', 'expected_response']):
            print(f'Skipping {bot.get("username", "a bot without a specified username c:")}')
            continue

        name = bot['username']
        # Set before sending, the response can arrive before send_message returns
        waiting[name] = f'no response within {timeout} seconds'
        try:
            await app.send_message(chat_id=name, text=bot['command'])
            results[name] = None
        except NOT_BOT_ERRORS as e:
            print(f'Could not check {name}: {type(e).__name__} {e}')
            # The command may have been delivered and answered despite the error
            if waiting.pop(name, None) is None:
                results[name] = None
            else:
                results.pop(name, None)
        except RPCError as e:
            print(f'There was a problem communicating with {name}:', e)
            waiting.pop(name, None)
            results[name] = f'the command could not be sent, {type(e).__name__}'

    deadline = monotonic() + timeout
    while waiting and monotonic() < deadline:
        await sleep(1)

    results.update(waiting)
    for name, reason in results.items():
        print(f'✅ @{name} answered' if reason is None else f'❌ @{name} failed: {reason}')

    return results
