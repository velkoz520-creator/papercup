import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import server


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_and_tts_overlap_without_reordering(self):
        call = server.Call()
        produced = []
        consumed = []

        async def gateway(_http, _turn, _metrics, on_segment):
            for line in ("one", "two", "three", "four", "five"):
                await on_segment(line)
                produced.append(line)
            return "".join(produced)

        async def tts(line):
            consumed.append(line)
            if line == "one":
                await asyncio.sleep(0.02)
                self.assertGreater(len(produced), 1)
                self.assertLessEqual(len(produced), 3)
            await asyncio.sleep(0.01)

        with patch.object(server, "request_reply", gateway):
            reply = await server._pipeline_gateway_segments(call, None, {}, {}, tts)
        self.assertEqual(reply, "onetwothreefourfive")
        self.assertEqual(consumed, ["one", "two", "three", "four", "five"])
        await asyncio.sleep(0)
        self.assertFalse(call.all_tasks)

    async def test_answer_turn_sends_ordered_audio_and_end(self):
        call = server.Call()
        call.writer = SimpleNamespace(submit=lambda *args: None)
        ws = SimpleNamespace(send=AsyncMock())

        async def gateway(_http, _turn, _metrics, on_segment):
            for line in ('"First."', '"Second."'):
                await on_segment(line)
            return '"First."\n"Second."'

        async def tts(*args, **kwargs):
            await asyncio.sleep(0.01)
            return b"audio"

        with patch.object(server, "GATEWAY_URL", "mock://gateway"), \
             patch.object(server, "STREAM_TTS", True), \
             patch.object(server, "PIPELINED_TTS", True), \
             patch.object(server, "request_reply", gateway), \
             patch.object(server, "synthesize", tts), \
             patch.object(server, "log_metrics", new_callable=AsyncMock):
            await server.answer_turn(ws, call, None, b"", supplied_text="hello")

        messages = [json.loads(args[0][0]) for args in ws.send.call_args_list]
        types = [message["type"] for message in messages]
        self.assertEqual(types.count("audio"), 2)
        self.assertEqual(types.count("audio_sentence_end"), 2)
        self.assertLess(types.index("audio"), types.index("generation_end"))
        self.assertEqual(types[-1], "state")
        self.assertEqual(call.state, server.CallState.LISTENING)

    async def test_gateway_failure_does_not_hang_without_segments(self):
        async def gateway(*args, **kwargs):
            raise RuntimeError("gateway failed")

        call = server.Call()
        with patch.object(server, "request_reply", gateway):
            with self.assertRaisesRegex(RuntimeError, "gateway failed"):
                await asyncio.wait_for(server._pipeline_gateway_segments(call, None, {}, {},
                                                                           lambda line: None), 1)
        await asyncio.sleep(0)
        self.assertFalse(call.all_tasks)

    async def test_tts_failure_cancels_gateway_waiting_on_full_queue(self):
        call = server.Call()
        cancelled = asyncio.Event()

        async def gateway(_http, _turn, _metrics, on_segment):
            try:
                for i in range(100):
                    await on_segment(str(i))
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async def tts(_line):
            await asyncio.sleep(0.01)
            raise ValueError("tts failed")

        with patch.object(server, "request_reply", gateway):
            with self.assertRaisesRegex(ValueError, "tts failed"):
                await asyncio.wait_for(server._pipeline_gateway_segments(call, None, {}, {}, tts), 1)
        self.assertTrue(cancelled.is_set())
        await asyncio.sleep(0)
        self.assertFalse(call.all_tasks)

    async def test_cancellation_stops_gateway(self):
        call = server.Call()
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def gateway(_http, _turn, _metrics, on_segment):
            await on_segment("one")
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async def tts(_line):
            await asyncio.Future()

        with patch.object(server, "request_reply", gateway):
            task = asyncio.create_task(server._pipeline_gateway_segments(call, None, {}, {}, tts))
            await started.wait()
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(cancelled.is_set())
        await asyncio.sleep(0)
        self.assertFalse(call.all_tasks)


if __name__ == "__main__":
    unittest.main()
