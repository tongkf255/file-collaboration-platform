import asyncio
import time
import pytest
from file_platform.m2 import ClosingStreamingResponse


def test_response_deadline_cancels_blocked_client_send_and_finalizes():
    finalized = []
    async def run():
        async def content():
            yield b'hello'
        async def send(message):
            if message['type'] == 'http.response.body':
                await asyncio.sleep(10)
        async def receive():
            await asyncio.sleep(10)
        response = ClosingStreamingResponse(content(), finalize=lambda: finalized.append(True),
                                            deadline=time.monotonic()+0.05)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(response({'type':'http','asgi':{'spec_version':'2.4'}}, receive, send), 1)
    asyncio.run(run())
    assert finalized == [True]
