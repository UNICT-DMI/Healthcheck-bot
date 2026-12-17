from asyncio import TimeoutError as AsyncTimeoutError, sleep
from os.path import exists
from time import monotonic
from typing import Optional

from pyrogram import Client, filters
from pyrogram.errors import FloodWait, RPCError
from pyrogram.handlers import MessageHandler
from pyrogram.types import Message

# A bot that handles one update at a time answers only after the work it is already doing,
# epub_to_pdf_bot for example needs up to 4 minutes for a conversion
DEFAULT_BOT_TIMEOUT = 300

config_map = {}
# Reason of the failure for every bot that has not given the expected response yet
waiting = {}

async def check_welcome(_: Client, message: Message) -> None:
    username = (message.from_user.username or '').lower()

    for bot in config_map['bots_to_check']:
        if bot.get('username', '').lower() == username and bot['username'] in waiting:
            if bot['expected_response'] in message.text:
                del waiting[bot['username']]
            else:
                waiting[bot['username']] = 'it answered, but without the expected response'
            return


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
        except RPCError as e:
            print(f'There was a problem communicating with {name}:', e)
            del waiting[name]
            # FloodWait is a limit on our own account, it says nothing about the bot
            if not isinstance(e, FloodWait):
                results[name] = f'the command could not be sent, {type(e).__name__}'
        except (OSError, AsyncTimeoutError) as e:
            print(f'Could not send the command to {name}: {type(e).__name__}')
            del waiting[name]

    deadline = monotonic() + timeout
    while waiting and monotonic() < deadline:
        await sleep(1)

    results.update(waiting)
    for name, reason in results.items():
        print(f'✅ @{name} answered' if reason is None else f'❌ @{name} failed: {reason}')

    return results
