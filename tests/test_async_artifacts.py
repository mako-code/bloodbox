import asyncio
import os
import unittest

from bloodbox import AsyncBox


class Artifacts(unittest.IsolatedAsyncioTestCase):
    async def test_forward_after_checkout(self):
        data = os.urandom(524289)
        async with AsyncBox("alpine") as source:
            async with await source.template() as seed:
                async with await seed.sessions(1) as pool:
                    async with pool.acquire() as held:
                        await held.put("out",data)
                        artifact = await held.open_artifact("out")
                    with artifact:
                        artifact.seek(120)
                        async with pool.acquire() as child, AsyncBox("ubuntu") as other:
                            await asyncio.gather(child.put_artifact("y",artifact),
                                                 other.put_artifact("x",artifact))
                            self.assertEqual(await child.get("y"),data)
                            self.assertEqual(await other.get("x"),data)
                            self.assertEqual(artifact.tell(),120)
                            self.assertFalse((await child.call("read",path="out"))["ok"])
                    self.assertTrue(artifact.closed)
