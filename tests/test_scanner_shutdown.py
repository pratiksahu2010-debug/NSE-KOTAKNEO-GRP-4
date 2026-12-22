import asyncio
import threading

from main import _acquire_scanner_lease, _run_with_lease


def test_shutdown_cancels_scanner_body_before_lease_release():
    async def scenario():
        stop_event = threading.Event()
        cancelled = asyncio.Event()

        async def body():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        asyncio.get_running_loop().call_later(0.02, stop_event.set)
        result = await _run_with_lease(object(), "owner-a", body(), stop_event=stop_event)
        assert result == "process_shutdown"
        assert cancelled.is_set()

    asyncio.run(scenario())


def test_shutdown_while_waiting_for_lease_does_not_start_scanner():
    async def scenario():
        stop_event = threading.Event()

        class Store:
            def acquire_scanner_lease(self, owner):
                return False

        async def sleep_then_stop(_seconds):
            stop_event.set()

        acquired = await _acquire_scanner_lease(
            Store(), "owner-b", sleep_fn=sleep_then_stop, stop_event=stop_event
        )
        assert acquired is False

    asyncio.run(scenario())



def test_shutdown_handler_chains_gunicorn_handler_after_scanner_cleanup(monkeypatch):
    import app

    calls = []

    def scanner_cleanup(signum, frame):
        calls.append(("scanner", signum, frame))

    def gunicorn_handler(signum, frame):
        calls.append(("gunicorn", signum, frame))

    handler = app._chained_shutdown_handler(gunicorn_handler, shutdown=scanner_cleanup)
    frame = object()
    handler(15, frame)

    assert calls == [("scanner", 15, frame), ("gunicorn", 15, frame)]


def test_shutdown_handler_preserves_ignored_signal(monkeypatch):
    import app

    calls = []

    def scanner_cleanup(signum, frame):
        calls.append((signum, frame))

    handler = app._chained_shutdown_handler(__import__("signal").SIG_IGN,
                                            shutdown=scanner_cleanup)
    frame = object()
    handler(2, frame)

    assert calls == [(2, frame)]




def test_feed_stop_failure_does_not_skip_background_task_cleanup():
    from main import _stop_feed_and_tasks

    async def scenario():
        cancelled = asyncio.Event()

        async def background_work():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        class BrokenFeed:
            def stop(self):
                raise RuntimeError("simulated feed stop timeout")

        task = asyncio.create_task(background_work())
        await asyncio.sleep(0)
        try:
            await _stop_feed_and_tasks(BrokenFeed(), task)
        except RuntimeError as exc:
            assert "feed stop timeout" in str(exc)
        else:
            raise AssertionError("feed stop failure must remain visible")

        assert task.done()
        assert cancelled.is_set()

    asyncio.run(scenario())

def test_shutdown_racing_successful_lease_acquisition_releases_lease():
    async def scenario():
        stop_event = threading.Event()

        class Store:
            def __init__(self):
                self.released = []

            def acquire_scanner_lease(self, owner):
                stop_event.set()
                return True

            def release_scanner_lease(self, owner):
                self.released.append(owner)

        store = Store()
        acquired = await _acquire_scanner_lease(store, "owner-race", stop_event=stop_event)
        assert acquired is False
        assert store.released == ["owner-race"]

    asyncio.run(scenario())


def test_successful_lease_acquisition_keeps_lease_when_not_shutting_down():
    async def scenario():
        class Store:
            def __init__(self):
                self.released = []

            def acquire_scanner_lease(self, owner):
                return True

            def release_scanner_lease(self, owner):
                self.released.append(owner)

        store = Store()
        acquired = await _acquire_scanner_lease(store, "owner-ok")
        assert acquired is True
        assert store.released == []

    asyncio.run(scenario())
